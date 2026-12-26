import unittest

from openfooty_agents.coordinator.github_request_governor import GitHubRequestGovernor


class GitHubRequestGovernorTests(unittest.TestCase):
    def test_cache_is_identity_scoped_and_fresh_reads_bypass_it(self):
        governor = GitHubRequestGovernor()
        governor.store("publisher-a", "/pull/1", {"state": "open"}, {"ETag": "one"})
        self.assertEqual(governor.lookup("publisher-a", "/pull/1")[0], True)
        self.assertEqual(governor.lookup("publisher-b", "/pull/1"), (False, None))
        self.assertEqual(governor.lookup("publisher-a", "/pull/1", fresh=True), (False, None))
        self.assertEqual(governor.snapshot()["cached_reads"], 1)

    def test_mutation_invalidation_clears_all_cached_identities(self):
        governor = GitHubRequestGovernor()
        governor.store("publisher-a", "/pull/1", {}, {})
        governor.store("merge", "/pull/1", {}, {})
        governor.invalidate()
        self.assertEqual(governor.snapshot()["cache_entries"], 0)
        self.assertEqual(governor.snapshot()["cache_invalidations"], 1)

    def test_request_budget_is_shared_and_fails_closed(self):
        governor = GitHubRequestGovernor(max_requests=2)
        governor.reserve("publisher")
        governor.reserve("merge")
        with self.assertRaisesRegex(RuntimeError, "request_budget_exhausted"):
            governor.reserve("auditor")
        self.assertEqual(governor.snapshot()["requests"], 2)
        self.assertEqual(governor.snapshot()["budget_exhaustions"], 1)

    def test_rate_limit_cooldown_is_scoped_to_identity_and_reset_aware(self):
        now = [1000.0]
        governor = GitHubRequestGovernor(clock=lambda: now[0])
        delay = governor.record_rate_limit("primary", {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "1120",
        })
        self.assertEqual(delay, 120.0)
        with self.assertRaisesRegex(RuntimeError, "cooldown_active"):
            governor.reserve("primary")
        governor.reserve("secondary")
        now[0] = 1121.0
        governor.reserve("primary")
        self.assertEqual(governor.snapshot()["rate_limit_events"], 1)

    def test_snapshot_reports_per_identity_headers_and_fallback_without_secrets(self):
        governor = GitHubRequestGovernor()
        governor.reserve("jacksonader003-ship-it")
        governor.observe_headers("jacksonader003-ship-it", {
            "X-RateLimit-Remaining": "12",
            "X-RateLimit-Reset": "1800",
            "Retry-After": "30",
        })
        governor.record_fallback("jacksonader003-ship-it", "Cyber-Ghorst")
        snapshot = governor.snapshot()
        self.assertEqual(snapshot["identities"]["jacksonader003-ship-it"]["requests"], 1)
        self.assertEqual(snapshot["identities"]["jacksonader003-ship-it"]["rate_limit_remaining"], 12)
        self.assertEqual(snapshot["identities"]["jacksonader003-ship-it"]["rate_limit_reset"], 1800)
        self.assertEqual(snapshot["publisher_fallbacks"], 1)
        self.assertEqual(snapshot["publisher_failovers"], [{
            "primary": "jacksonader003-ship-it",
            "secondary": "Cyber-Ghorst",
        }])
        self.assertNotIn("token", str(snapshot).casefold())

    def test_http_date_retry_after_is_parsed(self):
        now = [1000.0]
        governor = GitHubRequestGovernor(clock=lambda: now[0])
        delay = governor.record_rate_limit("primary", {
            "Retry-After": "Thu, 01 Jan 1970 00:20:00 GMT",
        })
        self.assertEqual(delay, 200.0)
        with self.assertRaisesRegex(RuntimeError, "cooldown_active"):
            governor.reserve("primary")

    def test_cooldowns_restore_across_new_workflow_cycles(self):
        now = [1000.0]
        first_cycle = GitHubRequestGovernor(clock=lambda: now[0])
        first_cycle.record_rate_limit("jacksonader003-ship-it", {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "1300",
        })
        persisted = first_cycle.cooldown_snapshot()

        next_cycle = GitHubRequestGovernor(clock=lambda: now[0])
        next_cycle.load_cooldowns(persisted)
        with self.assertRaisesRegex(RuntimeError, "cooldown_active"):
            next_cycle.reserve("jacksonader003-ship-it")
        next_cycle.reserve("Cyber-Ghorst")

        now[0] = 1301.0
        recovered_cycle = GitHubRequestGovernor(clock=lambda: now[0])
        recovered_cycle.load_cooldowns(persisted)
        recovered_cycle.reserve("jacksonader003-ship-it")

    def test_expired_and_malformed_persisted_cooldowns_are_ignored(self):
        now = [1000.0]
        governor = GitHubRequestGovernor(clock=lambda: now[0])
        governor.load_cooldowns({
            "expired": 999.0,
            "valid": 1100.0,
            "far_future": 999999.0,
            "bad": "later",
            "": 1200.0,
            "bool": True,
        })
        self.assertEqual(governor.cooldown_snapshot(), {
            "valid": 1100.0,
            "far_future": 605800.0,
        })
        governor.reserve("expired")
        with self.assertRaisesRegex(RuntimeError, "cooldown_active"):
            governor.reserve("valid")

    def test_retry_after_is_honoured_and_bounded(self):
        now = [1000.0]
        governor = GitHubRequestGovernor(clock=lambda: now[0])
        self.assertEqual(governor.record_rate_limit("primary", {"Retry-After": "999999"}), 604800.0)
        with self.assertRaisesRegex(RuntimeError, "cooldown_active"):
            governor.reserve("primary")



    def test_one_identity_cannot_consume_capacity_reserved_for_other_roles(self):
        governor = GitHubRequestGovernor(max_requests=10)
        for _ in range(5):
            governor.reserve("jacksonader003-ship-it")
        with self.assertRaisesRegex(RuntimeError, "identity_request_budget_exhausted"):
            governor.reserve("jacksonader003-ship-it")

        # Once the primary role reaches its hard cap, its unused reserve is
        # released and the other roles can still use their protected capacity.
        governor.reserve("Cyber-Ghorst")
        governor.reserve("auditor")
        governor.reserve("merge")
        governor.reserve("ledger")
        snapshot = governor.snapshot()
        self.assertEqual(snapshot["requests"], 9)
        self.assertEqual(snapshot["identity_budget_deferrals"], 1)
        self.assertEqual(snapshot["identity_reserves_remaining"]["auditor"], 1)
        self.assertEqual(snapshot["identity_reserves_remaining"]["merge"], 0)
        self.assertEqual(snapshot["identity_reserves_remaining"]["ledger"], 0)

    def test_rate_limited_primary_releases_its_reserve_to_secondary(self):
        governor = GitHubRequestGovernor(max_requests=10)
        for _ in range(4):
            governor.reserve("jacksonader003-ship-it")
        governor.record_rate_limit("jacksonader003-ship-it", {"Retry-After": "90"})

        governor.reserve("Cyber-Ghorst")
        governor.reserve("Cyber-Ghorst")
        with self.assertRaisesRegex(RuntimeError, "reserved_for_other_identities"):
            governor.reserve("Cyber-Ghorst")
        self.assertEqual(governor.snapshot()["identity_role_requests"]["publisher_secondary"], 2)

    def test_merge_identity_has_its_own_hard_cap(self):
        governor = GitHubRequestGovernor(max_requests=10)
        governor.reserve("merge")
        governor.reserve("merge")
        with self.assertRaisesRegex(RuntimeError, "identity_request_budget_exhausted"):
            governor.reserve("merge")
        governor.reserve("auditor")
        governor.reserve("ledger")
        snapshot = governor.snapshot()
        self.assertEqual(snapshot["identity_requests"]["merge"], 2)
        self.assertEqual(snapshot["identity_budget_deferrals"], 1)

    def test_configured_auditor_login_gets_the_auditor_share(self):
        governor = GitHubRequestGovernor(
            max_requests=10, environ={"OPENFOOTY_EXPECTED_AUDITOR_LOGIN": "CyGhJa002"}
        )
        self.assertEqual(governor._budget_role("CyGhJa002"), "auditor")
        self.assertEqual(governor._budget_role("cyghja002"), "auditor")

    def test_auditor_share_allows_more_requests_than_the_other_share(self):
        environ = {"OPENFOOTY_EXPECTED_AUDITOR_LOGIN": "CyGhJa002"}
        governor = GitHubRequestGovernor(max_requests=10, environ=environ)
        for _ in range(3):
            governor.reserve("CyGhJa002")
        # "other" caps at 1 for ten requests; the auditor seat is not that small.
        self.assertEqual(governor.snapshot()["identity_requests"]["CyGhJa002"], 3)
        self.assertEqual(governor.snapshot()["identity_budget_deferrals"], 0)

    def test_an_unconfigured_login_still_falls_into_the_other_share(self):
        governor = GitHubRequestGovernor(max_requests=10, environ={})
        self.assertEqual(governor._budget_role("CyGhJa002"), "other")
        governor.reserve("CyGhJa002")
        with self.assertRaisesRegex(RuntimeError, "identity_request_budget_exhausted"):
            governor.reserve("CyGhJa002")

    def test_a_blank_or_absent_login_variable_is_ignored(self):
        governor = GitHubRequestGovernor(
            max_requests=10,
            environ={"OPENFOOTY_EXPECTED_AUDITOR_LOGIN": "   "},
        )
        self.assertEqual(governor._budget_role("auditor"), "auditor")
        self.assertEqual(governor._budget_role("merge"), "merge")
        self.assertEqual(governor._budget_role("someone"), "other")

    def test_the_publisher_rule_still_wins_for_a_publisher_login(self):
        governor = GitHubRequestGovernor(
            max_requests=10, environ={"OPENFOOTY_EXPECTED_AUDITOR_LOGIN": "Cyber-Ghorst"}
        )
        self.assertEqual(governor._budget_role("Cyber-Ghorst"), "publisher_secondary")

    def test_the_budget_ceiling_can_be_configured_for_the_review_lane(self):
        governor = GitHubRequestGovernor(max_requests=400)
        self.assertEqual(governor.max_requests, 400)
        self.assertEqual(governor.snapshot()["identity_role_limits"]["auditor"], 120)

    def test_the_budget_ceiling_is_read_from_the_environment_when_unset(self):
        governor = GitHubRequestGovernor(environ={"OPENFOOTY_GITHUB_REQUEST_BUDGET": "400"})
        self.assertEqual(governor.max_requests, 400)

    def test_a_missing_or_blank_budget_variable_keeps_the_default(self):
        self.assertEqual(GitHubRequestGovernor(environ={}).max_requests, 180)
        self.assertEqual(
            GitHubRequestGovernor(environ={"OPENFOOTY_GITHUB_REQUEST_BUDGET": "  "}).max_requests, 180
        )

    def test_a_malformed_budget_variable_is_refused_rather_than_ignored(self):
        for value in ("0", "-5", "many"):
            with self.assertRaisesRegex(ValueError, "positive integer"):
                GitHubRequestGovernor(environ={"OPENFOOTY_GITHUB_REQUEST_BUDGET": value})


if __name__ == "__main__":
    unittest.main()


class ConcurrentGovernorTests(unittest.TestCase):
    """Parallel audit threads share one governor; the budget must still hold."""

    def test_concurrent_reservations_never_exceed_the_budget(self):
        import threading

        # Eight threads race for 160 reservations. The exact stopping point is
        # policy arithmetic (role cap, protected reserves); what must hold is that
        # every granted reservation is counted exactly once.
        governor = GitHubRequestGovernor(max_requests=100)
        start = threading.Barrier(8)
        granted = []
        denied = []
        guard = threading.Lock()

        def worker():
            start.wait()
            for _ in range(20):
                try:
                    governor.reserve("publisher")
                except RuntimeError:
                    with guard:
                        denied.append(1)
                    return
                with guard:
                    granted.append(1)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        snapshot = governor.snapshot()
        self.assertEqual(len(granted), snapshot["requests"])
        self.assertEqual(len(granted), snapshot["identity_requests"]["publisher"])
        self.assertLessEqual(len(granted), 50, "the publisher role cap must hold")
        self.assertGreater(len(denied), 0, "the cap must eventually refuse work")

    def test_concurrent_cache_writes_keep_the_cache_bounded(self):
        import threading

        governor = GitHubRequestGovernor(max_cache_entries=4)
        start = threading.Barrier(8)
        errors = []

        def worker(worker_id):
            start.wait()
            try:
                for index in range(50):
                    governor.store("publisher", f"https://api.github.com/x/{worker_id}/{index}",
                                   {"value": index}, {"ETag": "x"})
                    governor.lookup("publisher", f"https://api.github.com/x/{worker_id}/{index}")
                    governor.snapshot()
            except Exception as exc:  # noqa: BLE001 - any race surfaces here
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertLessEqual(governor.snapshot()["cache_entries"], 4)
