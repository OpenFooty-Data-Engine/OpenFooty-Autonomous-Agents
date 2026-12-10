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

    def test_one_identity_cannot_consume_requests_reserved_for_other_roles(self):
        governor = GitHubRequestGovernor(max_requests=180)
        for _ in range(81):
            governor.reserve("jacksonader003-ship-it")
        with self.assertRaisesRegex(RuntimeError, "reserved_for_other_identities"):
            governor.reserve("jacksonader003-ship-it")

        # The other identities retain their protected capacity, including the merger.
        for _ in range(18):
            governor.reserve("Cyber-Ghorst")
        for _ in range(36):
            governor.reserve("auditor")
        for _ in range(18):
            governor.reserve("ledger")
        for _ in range(27):
            governor.reserve("merge")
        snapshot = governor.snapshot()
        self.assertEqual(snapshot["requests"], 180)
        self.assertEqual(snapshot["identity_budget_deferrals"], 1)
        self.assertEqual(snapshot["identity_limits"]["jacksonader003-ship-it"], 90)
        self.assertEqual(snapshot["identity_reserves_remaining"]["merge"], 0)

    def test_secondary_publisher_has_its_own_budget_during_primary_cooldown(self):
        governor = GitHubRequestGovernor(max_requests=10)
        governor.record_rate_limit("jacksonader003-ship-it", {"Retry-After": "90"})
        for _ in range(3):
            governor.reserve("Cyber-Ghorst")
        with self.assertRaisesRegex(RuntimeError, "identity_request_budget_exhausted"):
            governor.reserve("Cyber-Ghorst")
        self.assertEqual(governor.snapshot()["identity_role_requests"]["publisher_secondary"], 3)

    def test_merge_identity_has_its_own_hard_cap(self):
        governor = GitHubRequestGovernor(max_requests=10)
        governor.reserve("merge")
        governor.reserve("merge")
        with self.assertRaisesRegex(RuntimeError, "identity_request_budget_exhausted"):
            governor.reserve("merge")
        governor.reserve("auditor")
        governor.reserve("ledger")
        self.assertEqual(governor.snapshot()["identity_requests"]["merge"], 2)
        self.assertEqual(governor.snapshot()["identity_budget_deferrals"], 1)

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


if __name__ == "__main__":
    unittest.main()
