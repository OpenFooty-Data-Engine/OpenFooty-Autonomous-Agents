"""Repository authorisation registry: grant, revoke, wildcard, absent, snapshot."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest

from openfooty_agents.contracts import role_contract
from openfooty_agents.contracts.role_contract import (
    ALLOWED_ORGANIZATIONS,
    ALLOWED_REPOSITORIES,
    REVIEW_ONLY_REPOSITORIES,
    is_allowed_repository,
    is_review_only_repository,
)
from openfooty_agents.coordinator import ledger
from openfooty_agents.coordinator.scheduler import Task, WorkItem, attach_reconnaissance
from openfooty_agents.policies import repository_registry
from openfooty_agents.policies.access_audit import main as audit_main
from openfooty_agents.policies.repository_registry import (
    ACCESS_DENIED,
    ACCESS_EXECUTE,
    ACCESS_INSPECT,
    ACCESS_REVIEW_ONLY,
    RepositoryRegistry,
    RepositoryRegistryError,
)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def registry_with(grants: list[dict[str, str]]) -> RepositoryRegistry:
    return RepositoryRegistry.from_payload(
        {"version": "test", "grants": grants}, path="config/repositories.json",
    )


class ShippedRegistryParityTests(unittest.TestCase):
    """The registry must reproduce the permissions the frozensets describe."""

    def setUp(self) -> None:
        repository_registry.clear_cache()
        self.registry = repository_registry.load_registry()

    def test_every_listed_repository_is_still_allowed(self) -> None:
        for repository in ALLOWED_REPOSITORIES:
            with self.subTest(repository=repository):
                self.assertTrue(self.registry.allows(repository))
                self.assertTrue(is_allowed_repository(repository))

    def test_the_review_only_set_is_unchanged(self) -> None:
        review_only = {
            repository for repository in ALLOWED_REPOSITORIES
            if self.registry.access_for(repository) == ACCESS_REVIEW_ONLY
        }
        self.assertEqual(review_only, set(REVIEW_ONLY_REPOSITORIES))
        for repository in REVIEW_ONLY_REPOSITORIES:
            self.assertTrue(is_review_only_repository(repository))

    def test_organization_wide_inspection_still_matches_the_seed(self) -> None:
        for organization in ALLOWED_ORGANIZATIONS:
            unlisted = f"{organization}/a-repository-nobody-listed"
            with self.subTest(repository=unlisted):
                self.assertEqual(self.registry.access_for(unlisted), ACCESS_INSPECT)
                self.assertTrue(is_allowed_repository(unlisted))
                self.assertFalse(is_review_only_repository(unlisted))

    def test_the_execute_grants_are_the_ones_with_a_runtime_profile(self) -> None:
        executable = {
            grant.pattern for grant in self.registry.grants
            if grant.access == ACCESS_EXECUTE
        }
        policies = json.loads(
            (Path(repository_registry.DEFAULT_REGISTRY_PATH).parent / "runtime_policy.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(executable, set(policies["execution_targets"]))

    def test_a_repository_outside_the_organization_is_denied(self) -> None:
        self.assertFalse(is_allowed_repository("somebody-else/their-repo"))
        self.assertEqual(self.registry.access_for("somebody-else/their-repo"), ACCESS_DENIED)


class RegistryMatchingTests(unittest.TestCase):
    def test_a_named_grant_wins_over_the_wildcard(self) -> None:
        registry = registry_with([
            {"pattern": "org/named", "access": ACCESS_EXECUTE},
            {"pattern": "org/*", "access": ACCESS_INSPECT},
        ])
        self.assertEqual(registry.access_for("org/named"), ACCESS_EXECUTE)
        self.assertEqual(registry.access_for("org/other"), ACCESS_INSPECT)

    def test_an_earlier_denial_revokes_a_later_wildcard(self) -> None:
        registry = registry_with([
            {"pattern": "org/compromised", "access": ACCESS_DENIED},
            {"pattern": "org/*", "access": ACCESS_EXECUTE},
        ])
        self.assertEqual(registry.access_for("org/compromised"), ACCESS_DENIED)
        self.assertEqual(registry.access_for("org/healthy"), ACCESS_EXECUTE)

    def test_absent_means_denied(self) -> None:
        registry = registry_with([{"pattern": "org/*", "access": ACCESS_EXECUTE}])
        self.assertFalse(registry.allows("other/repo"))
        self.assertEqual(registry.access_for("other/repo"), ACCESS_DENIED)

    def test_matching_ignores_case_without_widening_scope(self) -> None:
        registry = registry_with([{"pattern": "Org/Name", "access": ACCESS_REVIEW_ONLY}])
        self.assertEqual(registry.access_for("org/name"), ACCESS_REVIEW_ONLY)
        self.assertEqual(registry.access_for("org/other"), ACCESS_DENIED)

    def test_a_wildcard_does_not_cross_owners(self) -> None:
        registry = registry_with([{"pattern": "org/*", "access": ACCESS_EXECUTE}])
        self.assertEqual(registry.access_for("another-org/repo"), ACCESS_DENIED)

    def test_malformed_repository_names_are_denied_not_matched(self) -> None:
        registry = registry_with([{"pattern": "org/*", "access": ACCESS_EXECUTE}])
        for repository in ("org", "org/", "/name", "org/../etc", "org/a/b", "", None, 7):
            with self.subTest(repository=repository):
                self.assertEqual(registry.access_for(repository), ACCESS_DENIED)


class RegistryFileTests(unittest.TestCase):
    def test_a_missing_file_is_reported_rather_than_treated_as_empty(self) -> None:
        with self.assertRaisesRegex(RepositoryRegistryError, "unreadable"):
            RepositoryRegistry.from_file("/nonexistent/repositories.json")

    def test_invalid_json_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repositories.json"
            path.write_text("{", encoding="utf-8")
            with self.assertRaisesRegex(RepositoryRegistryError, "not valid JSON"):
                RepositoryRegistry.from_file(path)

    def test_an_empty_grant_list_is_refused(self) -> None:
        with self.assertRaisesRegex(RepositoryRegistryError, "non-empty grants"):
            RepositoryRegistry.from_payload({"version": "v1", "grants": []})

    def test_an_unknown_access_level_is_refused(self) -> None:
        with self.assertRaisesRegex(RepositoryRegistryError, "unknown access"):
            registry_with([{"pattern": "org/*", "access": "root"}])

    def test_an_invalid_pattern_is_refused(self) -> None:
        for pattern in ("org", "*/*", "org/..", "-bad/repo"):
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(RepositoryRegistryError, "invalid pattern"):
                    registry_with([{"pattern": pattern, "access": ACCESS_INSPECT}])

    def test_role_contract_fails_closed_when_the_registry_is_broken(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repositories.json"
            path.write_text("not json", encoding="utf-8")
            original = repository_registry.DEFAULT_REGISTRY_PATH
            try:
                repository_registry.DEFAULT_REGISTRY_PATH = path
                repository_registry.clear_cache()
                self.assertFalse(is_allowed_repository(sorted(ALLOWED_REPOSITORIES)[0]))
                self.assertEqual(
                    repository_registry.snapshot_for("OpenFooty-Data-Engine/anything")["access"],
                    ACCESS_DENIED,
                )
            finally:
                repository_registry.DEFAULT_REGISTRY_PATH = original
                repository_registry.clear_cache()

    def test_a_file_grant_can_be_added_or_removed_without_code(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repositories.json"
            path.write_text(json.dumps({
                "version": "v1",
                "grants": [{"pattern": "org/repo", "access": ACCESS_EXECUTE}],
            }), encoding="utf-8")
            self.assertEqual(RepositoryRegistry.from_file(path).access_for("org/repo"), ACCESS_EXECUTE)
            path.write_text(json.dumps({"version": "v2", "grants": [
                {"pattern": "org/other", "access": ACCESS_EXECUTE},
            ]}), encoding="utf-8")
            self.assertEqual(RepositoryRegistry.from_file(path).access_for("org/repo"), ACCESS_DENIED)


class ClaimSnapshotTests(unittest.TestCase):
    def _task(self, repository: str) -> Task:
        item = WorkItem("item-1", "Implement isolated change", ("src/example.py",), ("Focused tests pass",))
        queued = Task(repository=repository, task_id="task-1", title="Example", priority=1,
                      work_items=(item,), acceptance_criteria=("Acceptance criteria pass",))
        return attach_reconnaissance(queued, "a" * 64, "b" * 40)

    def test_a_claim_records_the_access_that_was_in_force(self) -> None:
        snapshot = ledger.LedgerSnapshot(tasks=(self._task("OpenFooty-Data-Engine/OpenFooty-Agent-Actions"),))
        claimed = ledger.claim_task(snapshot, "task-1", owner="worker", now=NOW)
        access = claimed.claims[0].access
        self.assertEqual(access["access"], ACCESS_EXECUTE)
        self.assertEqual(access["pattern"], "OpenFooty-Data-Engine/OpenFooty-Agent-Actions")
        self.assertEqual(access["registry_version"], "repository-registry-v1")

    def test_a_later_registry_edit_cannot_widen_a_running_claim(self) -> None:
        task = self._task("OpenFooty-Data-Engine/OpenFooty-Agent-Actions")
        snapshot = ledger.LedgerSnapshot(tasks=(task,))
        claimed = ledger.claim_task(snapshot, "task-1", owner="worker", now=NOW)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repositories.json"
            path.write_text(json.dumps({"version": "v2", "grants": [
                {"pattern": "OpenFooty-Data-Engine/OpenFooty-Agent-Actions", "access": ACCESS_DENIED},
            ]}), encoding="utf-8")
            narrowed = RepositoryRegistry.from_file(path)
        # The claim keeps the decision it was issued under ...
        self.assertEqual(claimed.claims[0].access["access"], ACCESS_EXECUTE)
        # ... while a fresh decision for the same repository is the narrowed one.
        self.assertEqual(narrowed.access_for("OpenFooty-Data-Engine/OpenFooty-Agent-Actions"), ACCESS_DENIED)

    def test_a_claim_survives_a_json_round_trip_without_the_snapshot(self) -> None:
        payload = {
            "claims": [{
                "task_id": "task-1", "owner": "worker",
                "claimed_at": "2026-01-01T00:00:00+00:00",
                "expires_at": "2026-01-01T00:15:00+00:00",
            }],
        }
        claim = ledger.TaskClaim(**payload["claims"][0])
        self.assertIsNone(claim.access)


class AccessAuditTests(unittest.TestCase):
    def test_the_audit_prints_every_grant_and_the_effective_decision(self) -> None:
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            status = audit_main([
                "--json",
                "--repository", "OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents",
                "--repository", "somebody-else/their-repo",
            ])
        self.assertEqual(status, 0)
        report = json.loads(buffer.getvalue())
        self.assertTrue(report["ok"])
        rows = {row["pattern"]: row for row in report["rows"]}
        self.assertEqual(rows["OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"]["access"], ACCESS_REVIEW_ONLY)
        self.assertEqual(rows["somebody-else/their-repo"]["access"], ACCESS_DENIED)
        self.assertTrue(rows["OpenFooty-Data-Engine/*"]["source"].endswith("repositories.json"))

    def test_an_unreadable_registry_is_a_diagnostic_not_a_traceback(self) -> None:
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            status = audit_main(["--registry", "/nonexistent/repositories.json", "--json"])
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(buffer.getvalue())["error"], "repository_registry_unreadable")


if __name__ == "__main__":
    unittest.main()
