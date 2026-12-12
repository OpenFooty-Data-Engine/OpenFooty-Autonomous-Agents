from pathlib import Path
import unittest


class PublisherIdentityWorkflowTests(unittest.TestCase):
    def test_both_publisher_accounts_are_identity_pinned_in_reconciliation(self):
        workflow = Path(".github/workflows/merge-reconciliation.yml").read_text()
        runtime = Path("openfooty_agents/coordinator/github_merge_runtime.py").read_text()
        coordinator = Path("openfooty_agents/coordinator/production_cycle.py").read_text()
        self.assertIn("OPENFOOTY_EXPECTED_PUBLISHER_LOGIN: jacksonader003-ship-it", workflow)
        self.assertIn("OPENFOOTY_EXPECTED_SECONDARY_PUBLISHER_LOGIN: Cyber-Ghorst", workflow)
        self.assertIn("TARGET_REPOSITORY_PUBLISHER_TOKEN: ${{ secrets.TARGET_REPOSITORY_PUBLISHER_TOKEN }}", workflow)
        self.assertIn("CYBER_GHORST_PUBLISHER_TOKEN: ${{ secrets.CYBER_GHORST_PUBLISHER_TOKEN }}", workflow)
        self.assertIn("expected_primary_login", runtime)
        self.assertIn("expected_secondary_login", runtime)
        self.assertIn("verified_login = review_api.active_login or review_api.verify_identity()", coordinator)
        self.assertNotIn("Verify primary publisher or rate-limit-only secondary failover", workflow)

    def test_permission_restrictions_are_classified_before_rate_limit_fallback(self):
        runtime = Path("openfooty_agents/coordinator/github_merge_runtime.py").read_text()
        permission_check = runtime.index('if "resource not accessible" in message:')
        rate_limit_check = runtime.index('elif (\n                exc.code == 429')
        self.assertLess(permission_check, rate_limit_check)
        self.assertIn("sso_authorization_required", runtime)
        self.assertIn("ip_allowlist_blocked", runtime)
        self.assertIn("publisher_fallback_identity_mismatch", runtime)

    def test_authentication_failure_keeps_safe_github_diagnostics(self):
        runtime = Path("openfooty_agents/coordinator/github_merge_runtime.py").read_text()
        self.assertIn("accepted_permissions=", runtime)
        self.assertIn("github_request_id=", runtime)
        self.assertIn("rate_limit_remaining=", runtime)
        self.assertIn("retry_after_seconds=", runtime)
        self.assertIn("github_sso_header_present", runtime)
        self.assertIn("raise RuntimeError(detail) from None", runtime)

    def test_only_explicit_rate_limit_failure_can_activate_secondary(self):
        runtime = Path("openfooty_agents/coordinator/github_merge_runtime.py").read_text()
        self.assertIn('return "_rate_limited" in message or message.startswith("github_api_http_429_")', runtime)
        # Failover stays rate-limit-only and happens at most once. The
        # already-used check moved under a lock so two audit threads cannot both
        # activate the secondary identity.
        self.assertIn("if not self._is_rate_limit_error(exc) or not self.secondary_token:", runtime)
        self.assertIn("with self._failover_lock:", runtime)
        self.assertIn("if not self.fallback_used:", runtime)
        self.assertIn("profile = backup.get(\"/user\", fresh=True)", runtime)
        self.assertIn("login.casefold() != self.expected_secondary_login.casefold()", runtime)
        self.assertIn("publisher_api_never_fails_over_for_permission_errors", Path("tests/test_github_merge_runtime.py").read_text())


if __name__ == "__main__":
    unittest.main()
