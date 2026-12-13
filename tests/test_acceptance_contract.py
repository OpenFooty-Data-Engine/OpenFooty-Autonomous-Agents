"""A declared contract must catch the patches it names and nothing else."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

from openfooty_agents.coordinator.acceptance import (
    AcceptanceContractError,
    acceptance_repair_feedback,
    load_acceptance_contracts,
    parse_acceptance_contract,
    select_acceptance_contract,
    validate_acceptance,
)
from openfooty_agents.coordinator.runtime_policy import (
    RuntimeConfigurationError, load_runtime_policy,
)

TARGET = "tests/test_agent_sandbox.py"
BEFORE = """import unittest


class AgentSandboxAcceptanceTests(unittest.TestCase):
    def test_sandbox_is_ready_for_controlled_agent_work(self):
        self.assertEqual("openfooty-agent-sandbox", "openfooty-agent-sandbox")
"""
ADDED = (
    "\n    def test_json_round_trip_preserves_nested_data(self):\n"
    '        data = {"match": {"home": "A"}, "goals": [1, 2], "metadata": {"round": 1}}\n'
    "        encoded = json.dumps(data, sort_keys=True)\n"
    "        decoded = json.loads(encoded)\n"
    "        self.assertEqual(decoded, data)\n"
)
CONTRACT = {
    "target_paths": [TARGET],
    "require_added_tests": ["test_json_round_trip_preserves_nested_data"],
    "preserve_tests": ["test_sandbox_is_ready_for_controlled_agent_work"],
    "require_fragments": {
        "test_json_round_trip_preserves_nested_data": [
            "json.dumps(data, sort_keys=True)",
            "json.loads(encoded)",
            "self.assertEqual(decoded, data)",
        ],
    },
    "require_module_imports": ["json"],
}


def build(patch_import: bool = True, added: str = ADDED) -> str:
    source = BEFORE
    if patch_import:
        source = source.replace("import unittest\n", "import json\nimport unittest\n")
    return source.replace(
        '        self.assertEqual("openfooty-agent-sandbox", "openfooty-agent-sandbox")\n',
        '        self.assertEqual("openfooty-agent-sandbox", "openfooty-agent-sandbox")\n' + added,
    )


class ContractParsingTests(unittest.TestCase):
    def test_a_declared_contract_round_trips(self):
        contract = parse_acceptance_contract("item-1", CONTRACT)
        self.assertEqual(contract.target_paths, (TARGET,))
        self.assertEqual(contract.fragments_for("test_json_round_trip_preserves_nested_data"), (
            "json.dumps(data, sort_keys=True)", "json.loads(encoded)",
            "self.assertEqual(decoded, data)",
        ))
        self.assertEqual(contract.fragments_for("unlisted"), ())

    def test_a_contract_that_declares_nothing_to_check_is_rejected(self):
        with self.assertRaises(AcceptanceContractError):
            parse_acceptance_contract("item-1", {"target_paths": [TARGET]})

    def test_unknown_fields_are_rejected(self):
        with self.assertRaises(AcceptanceContractError):
            parse_acceptance_contract("item-1", {**CONTRACT, "allow_anything": True})

    def test_fragments_must_describe_a_required_test(self):
        with self.assertRaises(AcceptanceContractError):
            parse_acceptance_contract("item-1", {
                **CONTRACT, "require_fragments": {"other_test": ["x = 1"]},
            })

    def test_an_empty_target_list_is_rejected(self):
        with self.assertRaises(AcceptanceContractError):
            parse_acceptance_contract("item-1", {**CONTRACT, "target_paths": []})


class ContractSelectionTests(unittest.TestCase):
    def test_a_task_without_a_contract_gets_none_rather_than_a_pass(self):
        contracts = load_acceptance_contracts({"acceptance_contracts": {"item-1": CONTRACT}})
        self.assertIsNone(select_acceptance_contract(
            contracts, [type("Item", (), {"item_id": "other"})()],
        ))

    def test_the_matching_item_selects_its_contract(self):
        contracts = load_acceptance_contracts({"acceptance_contracts": {"item-1": CONTRACT}})
        selected = select_acceptance_contract(
            contracts, [type("Item", (), {"item_id": "item-1"})()],
        )
        self.assertEqual(selected.item_id, "item-1")

    def test_two_contracts_in_one_task_is_ambiguous_and_rejected(self):
        contracts = load_acceptance_contracts({
            "acceptance_contracts": {"item-1": CONTRACT, "item-2": CONTRACT},
        })
        items = [type("Item", (), {"item_id": "item-1"})(),
                 type("Item", (), {"item_id": "item-2"})()]
        with self.assertRaises(AcceptanceContractError):
            select_acceptance_contract(contracts, items)


class ContractValidationTests(unittest.TestCase):
    def setUp(self):
        self.contract = parse_acceptance_contract("item-1", CONTRACT)

    def validate(self, changed: dict[str, str]):
        return validate_acceptance(self.contract, {TARGET: BEFORE}, changed)

    def test_a_conforming_patch_satisfies_the_contract(self):
        self.assertEqual(self.validate({TARGET: build()}), (True, "acceptance_contract_satisfied"))

    def test_a_trivial_assertion_does_not_count_as_a_test(self):
        ok, reason = self.validate({TARGET: build(added=(
            "\n    def test_json_round_trip_preserves_nested_data(self):\n"
            "        self.assertTrue(True)\n"
        ))})
        self.assertFalse(ok)
        self.assertIn("acceptance_test_has_no_real_assertion", reason)

    def test_a_missing_test_is_reported_by_name(self):
        ok, reason = self.validate({TARGET: BEFORE})
        self.assertFalse(ok)
        self.assertIn("acceptance_test_not_added", reason)

    def test_a_missing_fragment_is_reported(self):
        ok, reason = self.validate({TARGET: build(added=(
            "\n    def test_json_round_trip_preserves_nested_data(self):\n"
            '        data = {"match": {}, "goals": [1], "metadata": {}}\n'
            "        self.assertNotEqual(data, None)\n"
        ))})
        self.assertFalse(ok)
        self.assertIn("acceptance_test_missing_fragment", reason)

    def test_a_missing_import_is_reported(self):
        ok, reason = self.validate({TARGET: build(patch_import=False)})
        self.assertFalse(ok)
        self.assertIn("acceptance_import_missing", reason)

    def test_an_out_of_scope_path_is_rejected(self):
        ok, reason = self.validate({TARGET: build(), "openfooty_agents/other.py": "x = 1\n"})
        self.assertFalse(ok)
        self.assertIn("acceptance_path_out_of_scope", reason)

    def test_a_changed_preserved_test_is_rejected(self):
        weakened = build().replace(
            '        self.assertEqual("openfooty-agent-sandbox", "openfooty-agent-sandbox")\n',
            '        self.assertTrue(True)\n',
        )
        ok, reason = self.validate({TARGET: weakened})
        self.assertFalse(ok)
        self.assertIn("acceptance_preserved_test_changed", reason)

    def test_an_empty_change_set_is_rejected(self):
        self.assertEqual(self.validate({})[0], False)

    def test_the_repair_feedback_is_generated_from_the_contract(self):
        feedback = acceptance_repair_feedback(self.contract)
        self.assertIn("test_json_round_trip_preserves_nested_data", feedback)
        self.assertIn("json.dumps(data, sort_keys=True)", feedback)
        self.assertIn("byte-for-byte", feedback)


class PolicyWiringTests(unittest.TestCase):
    def policy(self, contract):
        payload = json.loads(Path("config/runtime_policy.json").read_text())
        payload["repositories"]["OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"][
            "acceptance_contracts"
        ] = {"item-1": contract}
        return json.dumps(payload)

    def test_the_deployed_policy_declares_the_sandbox_contract(self):
        policy = json.loads(Path("config/runtime_policy.json").read_text())
        contracts = load_acceptance_contracts(
            policy["repositories"]["OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox"],
        )
        self.assertIn("sandbox-acceptance-tests-retry-18", contracts)

    def test_a_malformed_contract_stops_the_policy_loading(self):
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(self.policy({"target_paths": [TARGET]}))

    def test_a_contract_outside_allowed_paths_stops_the_policy_loading(self):
        with self.assertRaises(RuntimeConfigurationError):
            load_runtime_policy(self.policy({
                "target_paths": ["openfooty_agents/elsewhere.py"],
                "require_module_imports": ["json"],
            }))


if __name__ == "__main__":
    unittest.main()
