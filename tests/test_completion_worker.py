import json
import tempfile
import unittest
from datetime import datetime, timezone

from openfooty_agents.execution.completion_worker import (
    _quoted_kickoff_utc,
    is_allowlisted_host,
    parse_json_object,
    run_completion_worker,
    write_worker_artifacts,
)
from openfooty_agents.providers.http_adapters import ProviderError
from openfooty_agents.providers.investigation_budget import InvestigationBudget
from openfooty_agents.providers.routing import FailureKind


def _item(**overrides):
    base = {
        "dataset": "fixtures",
        "entity_key": "f1",
        "field_name": "venue",
        "state": "MISSING",
        "current_value": "",
        "observed_values": [],
        "abstain_reason": "",
    }
    base.update(overrides)
    return base


def _envelope(**overrides):
    base = {
        "proposed_value": "Emirates Stadium",
        "source_url": "https://www.premierleague.com/match/1",
        "retrieved_at_utc": "2026-12-13T00:00:00Z",
        "quoted_evidence": "Venue: Emirates Stadium",
        "confidence": 0.9,
    }
    base.update(overrides)
    return base


def _responder(envelope):
    return lambda prompt: json.dumps(envelope)


class CompletionWorkerTests(unittest.TestCase):
    def test_accepts_a_well_formed_candidate(self):
        result = run_completion_worker([_item()], _responder(_envelope()))
        self.assertEqual(result["summary"]["accepted"], 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")
        self.assertEqual(len(candidate["prompt_sha256"]), 64)
        self.assertEqual(len(candidate["response_sha256"]), 64)

    def test_rejects_a_fabricated_url(self):
        result = run_completion_worker(
            [_item()], _responder(_envelope(source_url="https://evil.example/x")),
        )
        candidate = result["candidates"][0]
        self.assertEqual(candidate["validator_outcome"], "REJECT")
        self.assertIn("SOURCE_HOST_NOT_ALLOWLISTED", candidate["validator_reason"])

    def test_rejects_a_plausible_but_unsourced_value(self):
        result = run_completion_worker(
            [_item()], _responder(_envelope(quoted_evidence="Unrelated text")),
        )
        self.assertEqual(result["candidates"][0]["validator_outcome"], "REJECT")
        self.assertIn("QUOTE_DOES_NOT_CONTAIN_VALUE", result["candidates"][0]["validator_reason"])

    def test_hard_abstention_is_preserved(self):
        result = run_completion_worker(
            [_item(
                field_name="kickoff_timezone",
                abstain_reason="TIMEZONE_NOT_INFERABLE_FROM_LOCAL_TIME",
            )],
            _responder(_envelope(
                proposed_value="Europe/London",
                quoted_evidence="Kick-off 15:00 UTC+00:00",
            )),
        )
        self.assertEqual(result["candidates"][0]["validator_outcome"], "ABSTAIN")
        self.assertEqual(
            result["candidates"][0]["validator_reason"],
            "TIMEZONE_NOT_INFERABLE_FROM_LOCAL_TIME",
        )
        self.assertEqual(
            result["candidates"][0]["abstain_reason"],
            "TIMEZONE_NOT_INFERABLE_FROM_LOCAL_TIME",
        )

    def test_hard_abstention_does_not_call_the_model_or_spend_budget(self):
        calls = []
        result = run_completion_worker(
            [_item(abstain_reason="TIMEZONE_NOT_INFERABLE_FROM_LOCAL_TIME")],
            lambda prompt: calls.append(prompt) or json.dumps(_envelope()),
            budget=InvestigationBudget(max_requests=1, max_tokens=100000),
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["candidates"][0]["validator_outcome"], "ABSTAIN")
        self.assertEqual(result["budget"]["requests"], 0)
        self.assertEqual(result["budget"]["tokens"], 0)

    def test_candidate_records_the_model_that_answered(self):
        class Response:
            model = "gemini-3.6-flash"
            text = json.dumps(_envelope())

        result = run_completion_worker(
            [_item()], lambda prompt: Response(), model_id="gemini-3.8-flash",
        )
        self.assertEqual(result["candidates"][0]["model_id"], "gemini-3.6-flash")

    def test_budget_exhaustion_abstains_without_calling_the_model(self):
        calls = []
        result = run_completion_worker(
            [_item(), _item(entity_key="f2")],
            lambda prompt: calls.append(prompt) or json.dumps(_envelope()),
            budget=InvestigationBudget(max_requests=1, max_tokens=100000),
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["candidates"][1]["validator_outcome"], "ABSTAIN")
        self.assertEqual(
            result["candidates"][1]["validator_reason"],
            "ABSTAINED_REQUEST_BUDGET_EXHAUSTED",
        )

    def test_malformed_json_is_rejected_and_the_run_continues(self):
        def investigate(prompt):
            if "f1" in prompt:
                return "not json at all"
            return json.dumps(_envelope())

        result = run_completion_worker([_item(), _item(entity_key="f2")], investigate)
        self.assertEqual(result["candidates"][0]["validator_outcome"], "REJECT")
        self.assertEqual(result["candidates"][0]["validator_reason"], "MALFORMED_JSON")
        self.assertEqual(result["candidates"][1]["validator_outcome"], "ACCEPT")
        self.assertEqual(result["summary"]["errors"], 1)

    def test_provider_quota_exhaustion_defers_the_item(self):
        def investigate(prompt):
            raise ProviderError("gemini", FailureKind.QUOTA_EXHAUSTED)

        result = run_completion_worker([_item()], investigate)
        self.assertEqual(result["candidates"][0]["validator_outcome"], "ABSTAIN")
        self.assertEqual(
            result["candidates"][0]["validator_reason"], "DEFERRED_PROVIDER_COOLDOWN"
        )

    def test_provider_cooldown_stops_the_batch_and_defers_remaining_items(self):
        calls = []

        def investigate(prompt):
            calls.append(prompt)
            raise ProviderError("gemini", FailureKind.COOLDOWN)

        result = run_completion_worker(
            [_item(entity_key=f"f{index}") for index in range(4)], investigate
        )

        self.assertEqual(len(calls), 1)
        self.assertEqual(result["summary"]["errors"], 1)
        self.assertEqual(result["summary"]["abstain_reasons"], {
            "DEFERRED_PROVIDER_COOLDOWN": 4,
        })
        self.assertEqual(
            [candidate["validator_reason"] for candidate in result["candidates"]],
            ["DEFERRED_PROVIDER_COOLDOWN"] * 4,
        )

    def test_cooldown_circuit_breaker_can_be_disabled_for_compatibility(self):
        def investigate(prompt):
            raise ProviderError("gemini", FailureKind.COOLDOWN)

        result = run_completion_worker(
            [_item()], investigate, stop_on_provider_cooldown=False
        )
        self.assertEqual(result["candidates"][0]["validator_reason"], "ABSTAINED_NO_MODEL")

    def test_conflicting_observation_requires_adjudication(self):
        result = run_completion_worker(
            [_item(state="CONFLICTING", observed_values=["2", "3"])],
            _responder(_envelope()),
        )
        self.assertEqual(result["candidates"][0]["validator_outcome"], "REJECT")
        self.assertIn("CONTRADICTION_REQUIRES_ADJUDICATION", result["candidates"][0]["validator_reason"])

    def test_repeat_run_is_identical(self):
        first = run_completion_worker(
            [_item()], _responder(_envelope()), generated_at_utc="2026-12-13T00:00:00Z",
        )
        second = run_completion_worker(
            [_item()], _responder(_envelope()), generated_at_utc="2026-12-14T00:00:00Z",
        )
        self.assertEqual(first["candidates"], second["candidates"])

    def test_worker_writes_candidates_and_report_artifacts(self):
        result = run_completion_worker([_item()], _responder(_envelope()))
        with tempfile.TemporaryDirectory() as directory:
            candidates_path, report_path = write_worker_artifacts(result, directory)
            self.assertTrue(candidates_path.exists())
            self.assertTrue(report_path.exists())
            payload = json.loads(candidates_path.read_text(encoding="utf-8"))
            self.assertEqual(len(payload["candidates"]), 1)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertNotIn("candidates", report)
            self.assertEqual(report["summary"]["accepted"], 1)

    def test_parse_json_object_tolerates_a_code_fence(self):
        self.assertEqual(parse_json_object('```json\n{"a": 1}\n```'), {"a": 1})
        with self.assertRaises(ValueError):
            parse_json_object("no json here")


class TypedCompletionWorkerTests(unittest.TestCase):
    def test_typed_standings_value_is_accepted(self):
        result = run_completion_worker(
            [_item(dataset="standings", field_name="points")],
            _responder(_envelope(proposed_value="30", quoted_evidence="Points: 30")),
        )
        self.assertEqual(result["candidates"][0]["validator_outcome"], "ACCEPT")

    def test_availability_status_uses_the_availability_vocabulary(self):
        result = run_completion_worker(
            [_item(dataset="player_availability", field_name="status")],
            _responder(_envelope(proposed_value="out", quoted_evidence="Status: out")),
        )
        self.assertEqual(result["candidates"][0]["validator_outcome"], "ACCEPT")

    def test_typed_percentage_out_of_range_is_rejected(self):
        result = run_completion_worker(
            [_item(dataset="match_statistics", field_name="possession")],
            _responder(_envelope(proposed_value="150", quoted_evidence="Possession: 150%")),
        )
        self.assertIn("PERCENT_OUT_OF_RANGE", result["candidates"][0]["validator_reason"])

    def test_tactical_assessment_needs_formula_and_rules_versions(self):
        result = run_completion_worker(
            [_item(dataset="tactical_assessments", field_name="score")],
            _responder(_envelope(proposed_value="70", quoted_evidence="Score: 70")),
        )
        reason = result["candidates"][0]["validator_reason"]
        self.assertIn("FORMULA_VERSION_REQUIRED", reason)
        self.assertIn("RULES_VERSION_REQUIRED", reason)

    def test_negative_goal_difference_is_accepted(self):
        result = run_completion_worker(
            [_item(dataset="standings", field_name="goal_difference")],
            _responder(_envelope(proposed_value="-5", quoted_evidence="Goal difference: -5")),
        )
        self.assertEqual(result["candidates"][0]["validator_outcome"], "ACCEPT")

    def test_shots_on_target_must_be_a_non_negative_integer(self):
        result = run_completion_worker(
            [_item(dataset="match_statistics", field_name="shots_on_target")],
            _responder(_envelope(proposed_value="many", quoted_evidence="Shots on target: many")),
        )
        self.assertIn(
            "TYPED_VALUE_MUST_BE_NON_NEGATIVE_INTEGER",
            result["candidates"][0]["validator_reason"],
        )

    def test_unknown_typed_metric_is_not_proxied(self):
        result = run_completion_worker(
            [_item(dataset="match_statistics", field_name="xg")],
            _responder(_envelope(proposed_value="1.2", quoted_evidence="xG: 1.2")),
        )
        self.assertIn("UNSUPPORTED_TYPED_FIELD", result["candidates"][0]["validator_reason"])


if __name__ == "__main__":
    unittest.main()


class EvidenceFirstWorkerTests(unittest.TestCase):
    def _evidence(self):
        return [{
            "evidence_id": "ev_1",
            "source_id": "premierleague",
            "authority": 1.0,
            "url": "https://www.premierleague.com/match/1",
            "retrieved_at_utc": "2026-12-13T00:00:00Z",
            "content_sha256": "a" * 64,
            "quote": "Venue: Emirates Stadium",
        }]

    def test_model_selects_supplied_evidence_and_cannot_supply_its_own_url(self):
        item = _item(evidence=self._evidence())
        response = json.dumps({
            "proposed_value": "Emirates Stadium",
            "evidence_id": "ev_1",
            "confidence": 0.9,
        })
        result = run_completion_worker(
            [item], lambda prompt: response, require_supplied_evidence=True,
        )
        candidate = result["candidates"][0]
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")
        self.assertEqual(candidate["source_url"], "https://www.premierleague.com/match/1")
        self.assertEqual(candidate["quoted_evidence"], "Venue: Emirates Stadium")
        self.assertEqual(candidate["evidence_id"], "ev_1")

    def test_unknown_evidence_id_is_rejected(self):
        item = _item(evidence=self._evidence())
        response = json.dumps({
            "proposed_value": "Emirates Stadium",
            "evidence_id": "ev_invented",
            "confidence": 0.9,
        })
        result = run_completion_worker(
            [item], lambda prompt: response, require_supplied_evidence=True,
        )
        self.assertEqual(result["candidates"][0]["validator_outcome"], "REJECT")
        self.assertEqual(
            result["candidates"][0]["validator_reason"], "EVIDENCE_ID_NOT_SUPPLIED"
        )

    def test_model_supplied_url_is_rejected_even_with_a_valid_evidence_id(self):
        item = _item(evidence=self._evidence())
        response = json.dumps({
            "proposed_value": "Emirates Stadium",
            "evidence_id": "ev_1",
            "source_url": "https://evil.example/stadium",
            "confidence": 0.9,
        })
        result = run_completion_worker(
            [item], lambda prompt: response, require_supplied_evidence=True,
        )
        self.assertEqual(result["candidates"][0]["validator_outcome"], "REJECT")
        self.assertEqual(
            result["candidates"][0]["validator_reason"], "MODEL_SUPPLIED_SOURCE_URL"
        )

    def test_no_evidence_abstains_without_calling_a_model(self):
        calls = []
        result = run_completion_worker(
            [_item()],
            lambda prompt: calls.append(prompt) or "{}",
            require_supplied_evidence=True,
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["candidates"][0]["validator_outcome"], "ABSTAIN")
        self.assertEqual(
            result["candidates"][0]["validator_reason"], "NO_SUPPLIED_EVIDENCE"
        )

    def test_date_only_kickoff_evidence_abstains_without_calling_a_model(self):
        calls = []
        item = _item(
            field_name="kickoff_time_local",
            evidence=[{
                **self._evidence()[0],
                "quote": '{"date": "2027-05-09", "team1": "Valencia CF", '
                         '"team2": "Club Atletico de Madrid"}',
            }],
        )
        result = run_completion_worker(
            [item], lambda prompt: calls.append(prompt) or json.dumps(_envelope()),
            require_supplied_evidence=True,
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["candidates"][0]["validator_outcome"], "ABSTAIN")
        self.assertEqual(
            result["candidates"][0]["validator_reason"], "NO_PUBLISHED_KICKOFF_TIME"
        )
        self.assertEqual(result["budget"]["requests"], 0)

    def test_kickoff_evidence_with_a_clock_is_not_abstained(self):
        calls = []
        item = _item(
            field_name="kickoff_time_local",
            evidence=[{
                **self._evidence()[0],
                "source_name": "Premier League",
                "quote": '{"time": "20:30", "date": "2026-12-19"}',
            }],
        )
        response = json.dumps({
            "proposed_value": "20:30",
            "evidence_id": "ev_1",
            "confidence": 0.9,
        })
        result = run_completion_worker(
            [item], lambda prompt: calls.append(prompt) or response,
            require_supplied_evidence=True,
        )
        self.assertEqual(result["candidates"][0]["validator_outcome"], "ACCEPT")

    def test_conflict_adjudication_uses_supplied_evidence_ids(self):
        evidence = self._evidence() + [{
            **self._evidence()[0],
            "evidence_id": "ev_2",
            "url": "https://www.premierleague.com/match/2",
            "quote": "Venue: Emirates Stadium, London",
        }]
        item = _item(
            state="CONFLICTING", observed_values=["Emirates Stadium", "Highbury"],
            evidence=evidence,
        )
        response = json.dumps({
            "proposed_value": "Emirates Stadium",
            "evidence_id": "ev_1",
            "confidence": 0.9,
            "adjudication": {
                "evidence_ids": ["ev_1", "ev_2"],
                "reason": "Both current official pages name Emirates Stadium.",
            },
        })
        result = run_completion_worker(
            [item], lambda prompt: response, require_supplied_evidence=True,
        )
        self.assertEqual(result["candidates"][0]["validator_outcome"], "ACCEPT")


class LocalKickoffWorkerTests(unittest.TestCase):
    def test_normalises_local_datetime_and_records_timezone_source(self):
        item = _item(
            field_name="kickoff_time_local",
            evidence=[{
                "evidence_id": "ev_1",
                "source_id": "openligadb",
                "source_name": "OpenLigaDB",
                "source_category": "public_dataset",
                "authority": 0.8,
                "independence_group": "openligadb",
                "url": "https://api.openligadb.de/getmatchdata/bl1/2026/",
                "retrieved_at_utc": "2026-12-16T00:00:00Z",
                "content_sha256": "a" * 64,
                "quote": "kickoff_local 2027-03-20T15:30:00",
            }],
        )
        envelope = _envelope(
            proposed_value="2027-03-20T15:30:00",
            source_url="https://api.openligadb.de/getmatchdata/bl1/2026/",
            quoted_evidence="kickoff_local 2027-03-20T15:30:00",
            evidence_id="ev_1",
        )
        result = run_completion_worker(
            [item], _responder(envelope), require_supplied_evidence=True,
        )
        candidate = result["candidates"][0]
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")
        self.assertEqual(candidate["proposed_value"], "15:30")
        self.assertEqual(candidate["timezone_source"], "OpenLigaDB")


class AbstainPrecedenceTests(unittest.TestCase):
    def test_abstain_wins_over_supplied_evidence(self):
        item = _item(
            field_name="kickoff_time_local",
            abstain_reason="NO_SUPPLIED_EVIDENCE",
            evidence=[{
                "evidence_id": "ev_1", "source_id": "openligadb",
                "source_name": "OpenLigaDB", "authority": 0.8,
                "content_sha256": "a" * 64,
                "url": "https://api.openligadb.de/getmatchdata/bl1/2026/",
                "retrieved_at_utc": "2026-12-16T00:00:00Z",
                "quote": "kickoff_local 2027-03-20T15:30:00",
            }],
        )
        result = run_completion_worker(
            [item], _responder(_envelope()), require_supplied_evidence=True,
        )
        candidate = result["candidates"][0]
        self.assertEqual(candidate["validator_outcome"], "ABSTAIN")
        self.assertEqual(candidate["validator_reason"], "NO_SUPPLIED_EVIDENCE")
        self.assertEqual(candidate["proposed_value"], "")


class TimezoneSourceValidationTests(unittest.TestCase):
    def test_timezone_field_requires_a_source_name(self):
        item = _item(
            field_name="kickoff_time_local",
            evidence=[{
                "evidence_id": "ev_1", "source_id": "openligadb",
                "authority": 0.8, "content_sha256": "a" * 64,
                "url": "https://api.openligadb.de/getmatchdata/bl1/2026/",
                "retrieved_at_utc": "2026-12-16T00:00:00Z",
                "quote": "kickoff_local 2027-03-20T15:30:00",
            }],
        )
        result = run_completion_worker(
            [item],
            _responder(_envelope(
                proposed_value="15:30",
                source_url="https://api.openligadb.de/getmatchdata/bl1/2026/",
                quoted_evidence="kickoff_local 2027-03-20T15:30:00",
                evidence_id="ev_1",
            )),
            require_supplied_evidence=True,
        )
        self.assertEqual(
            result["candidates"][0]["validator_reason"],
            "EVIDENCE_SOURCE_NAME_REQUIRED",
        )


class OfficialLabelKickoffTests(unittest.TestCase):
    def test_accepts_a_utc_value_derived_from_an_official_label(self):
        quote = '{"kickoff":{"millis":1797775200000,"label":"Sun 20 Dec 2026, 14:00 GMT"}}'
        evidence = [
            {
                "evidence_id": "ev_official",
                "source_id": "premierleague-official",
                "source_name": "Premier League",
                "source_category": "official",
                "authority": 1.0,
                "independence_group": "premierleague",
                "url": "https://footballapi.pulselive.com/football/fixtures?compSeasons=841",
                "retrieved_at_utc": "2026-12-13T00:00:00Z",
                "content_sha256": "a" * 64,
                "quote": quote,
            },
            {
                "evidence_id": "ev_draft",
                "source_id": "openfootball",
                "source_name": "OpenFootball",
                "source_category": "public_dataset",
                "authority": 0.6,
                "independence_group": "openfootball",
                "url": "https://raw.githubusercontent.com/openfootball/football.json/master/2026-27/en.1.json",
                "retrieved_at_utc": "2026-12-13T00:00:00Z",
                "content_sha256": "b" * 64,
                "quote": '{"date":"2026-12-19","time":"15:00"}',
            },
        ]
        result = run_completion_worker(
            [_item(
                field_name="kickoff_utc", state="CONFLICTING",
                current_value="2026-12-19T15:00:00Z", evidence=evidence,
            )],
            lambda prompt: json.dumps({
                "proposed_value": "2026-12-20T14:00:00Z",
                "evidence_id": "ev_official",
                "confidence": 0.99,
                "adjudication": {
                    "evidence_ids": ["ev_official", "ev_draft"],
                    "reason": "Official Premier League fixture list supersedes the pre-season draft.",
                },
            }),
            require_supplied_evidence=True,
        )
        candidate = result["candidates"][0]
        self.assertEqual(candidate["validator_outcome"], "ACCEPT", candidate["validator_reason"])

    def test_rejects_a_utc_value_that_contradicts_the_official_label(self):
        quote = '{"kickoff":{"millis":1797775200000,"label":"Sun 20 Dec 2026, 14:00 GMT"}}'
        result = run_completion_worker(
            [_item(field_name="kickoff_utc")],
            _responder(_envelope(
                proposed_value="2026-12-20T15:00:00Z",
                source_url="https://footballapi.pulselive.com/football/fixtures?compSeasons=841",
                quoted_evidence=quote,
            )),
        )
        self.assertIn("QUOTE_DOES_NOT_CONTAIN_VALUE", result["candidates"][0]["validator_reason"])


class QuotedKickoffParsingTests(unittest.TestCase):
    def test_reads_millis_as_an_aware_utc_instant(self):
        self.assertEqual(
            _quoted_kickoff_utc('{"kickoff":{"millis":1797775200000}}'),
            datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc),
        )

    def test_reads_an_explicit_utc_timestamp_as_an_aware_instant(self):
        self.assertEqual(
            _quoted_kickoff_utc('{"matchDateTimeUTC":"2026-12-20T14:00:00Z"}'),
            datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc),
        )

    def test_reads_a_label_with_an_explicit_offset(self):
        self.assertEqual(
            _quoted_kickoff_utc('{"kickoff":{"label":"Sun 20 Dec 2026, 14:00 GMT"}}'),
            datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc),
        )

    def test_reads_a_raw_label_outside_json(self):
        self.assertEqual(
            _quoted_kickoff_utc("Kick-off Sun 20 Dec 2026, 14:00 GMT at home"),
            datetime(2026, 12, 20, 14, 0, tzinfo=timezone.utc),
        )

    def test_rejects_a_naive_explicit_timestamp(self):
        self.assertIsNone(_quoted_kickoff_utc('{"matchDateTimeUTC":"2026-12-20T14:00:00"}'))

    def test_rejects_a_fractional_millisecond_value(self):
        self.assertIsNone(_quoted_kickoff_utc('{"kickoff":{"millis":1797775200000.5}}'))

    def test_rejects_a_label_that_contradicts_millis(self):
        self.assertIsNone(_quoted_kickoff_utc(
            '{"kickoff":{"millis":1797775200000,"label":"Sun 20 Dec 2026, 15:00 GMT"}}'
        ))

    def test_converts_a_british_summer_time_label_to_utc(self):
        self.assertEqual(
            _quoted_kickoff_utc('{"kickoff":{"label":"Sun 20 Dec 2026, 14:00 BST"}}'),
            datetime(2026, 12, 20, 13, 0, tzinfo=timezone.utc),
        )

    def test_rejects_a_path_traversal_attempt(self):
        self.assertFalse(is_allowlisted_host(
            "https://footballapi.pulselive.com/football/../../admin/keys"
        ))


class OfficialHostPathTests(unittest.TestCase):
    def test_allows_the_official_fixture_path(self):
        self.assertTrue(is_allowlisted_host(
            "https://footballapi.pulselive.com/football/fixtures?compSeasons=841"
        ))

    def test_rejects_an_unapproved_path_on_the_official_host(self):
        self.assertFalse(is_allowlisted_host(
            "https://footballapi.pulselive.com/admin/keys"
        ))
