import json
import unittest

from openfooty_agents.execution.completion_worker import (
    run_completion_worker,
    validate_candidate,
)
from openfooty_agents.execution.evidence_extraction import (
    DETERMINISTIC_MODEL_ID,
    extract_supplied_value,
)


def _evidence(quote, evidence_id="ev1", source_id="openligadb"):
    return {
        "evidence_id": evidence_id,
        "source_id": source_id,
        "source_name": "OpenLigaDB",
        "authority": 0.9,
        "content_sha256": "a" * 64,
        "url": "https://api.openligadb.de/getmatchdata/bl1/2026",
        "retrieved_at_utc": "2026-12-16T10:00:00Z",
        "quote": quote,
    }


def _item(field_name, quote, **overrides):
    base = {
        "dataset": "fixtures",
        "entity_key": "openfootball:fixture:1",
        "field_name": field_name,
        "state": "MISSING",
        "current_value": "",
        "observed_values": [],
        "evidence": [_evidence(quote)],
    }
    base.update(overrides)
    return base


class DeterministicEvidenceExtractionTests(unittest.TestCase):
    def test_extracts_local_kickoff_time_from_provider_json(self):
        quote = json.dumps({
            "matchID": 1,
            "matchDateTime": "2026-12-19T15:30:00",
            "matchDateTimeUTC": "2026-12-19T14:30:00Z",
            "timeZoneID": "Europe/Berlin",
        })
        envelope = extract_supplied_value(_item("kickoff_time_local", quote))
        self.assertEqual(envelope["proposed_value"], "15:30")
        self.assertEqual(envelope["evidence_id"], "ev1")

    def test_worker_uses_extraction_without_calling_a_model(self):
        quote = json.dumps({
            "matchDateTime": "2026-12-19T15:30:00",
            "timeZoneID": "Europe/Berlin",
        })
        calls = []

        def investigator(prompt):
            calls.append(prompt)
            raise AssertionError("the model must not be called")

        result = run_completion_worker(
            [_item("kickoff_time_local", quote)],
            investigator,
            require_supplied_evidence=True,
        )
        self.assertEqual(calls, [])
        self.assertEqual(result["summary"]["accepted"], 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["model_id"], DETERMINISTIC_MODEL_ID)
        self.assertEqual(candidate["proposed_value"], "15:30")
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")
        self.assertEqual(candidate["validator_reason"], "")
        self.assertEqual(candidate["evidence_id"], "ev1")
        self.assertEqual(candidate["source_url"], "https://api.openligadb.de/getmatchdata/bl1/2026")
        self.assertEqual(candidate["confidence"], 0.99)

    def test_validate_candidate_accepts_supplied_evidence(self):
        quote = json.dumps({"matchDateTime": "2026-12-19T15:30:00"})
        item = _item("kickoff_time_local", quote)
        envelope = extract_supplied_value(item)
        candidate = validate_candidate(
            item, envelope, model_id=DETERMINISTIC_MODEL_ID,
            prompt_sha256="a" * 64, response_sha256="b" * 64,
            evidence=item["evidence"],
        )
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")
        self.assertEqual(candidate["evidence_id"], "ev1")

    def test_extracts_venue_from_nested_location(self):
        quote = json.dumps({
            "matchID": 2,
            "location": {"locationStadium": "Signal Iduna Park"},
        })
        envelope = extract_supplied_value(_item("venue", quote))
        self.assertEqual(envelope["proposed_value"], "Signal Iduna Park")

    def test_conflicting_state_needs_two_agreeing_quotes(self):
        quote = json.dumps({"matchDateTime": "2026-12-19T15:30:00"})
        item = _item("kickoff_time_local", quote, state="CONFLICTING")
        self.assertIsNone(extract_supplied_value(item))

    def test_extracts_and_validates_an_iana_timezone(self):
        quote = json.dumps({
            "timeZoneID": "Europe/Berlin",
            "matchDateTimeUTC": "2026-12-19T14:30:00Z",
        })
        item = _item("kickoff_timezone", quote)
        envelope = extract_supplied_value(item)
        self.assertEqual(envelope["proposed_value"], "Europe/Berlin")
        result = run_completion_worker(
            [item], lambda prompt: (_ for _ in ()).throw(AssertionError("model called")),
            require_supplied_evidence=True,
        )
        candidate = result["candidates"][0]
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")
        self.assertEqual(candidate["proposed_value"], "Europe/Berlin")

    def test_top_level_venue_is_used_when_the_container_has_no_venue(self):
        quote = json.dumps({
            "location": {"city": "Dortmund"},
            "venue": "Emirates Stadium",
        })
        envelope = extract_supplied_value(_item("venue", quote))
        self.assertEqual(envelope["proposed_value"], "Emirates Stadium")

    def test_date_only_value_is_not_a_local_kickoff_time(self):
        quote = json.dumps({"matchDateTime": "2026-12-19"})
        self.assertIsNone(extract_supplied_value(_item("kickoff_time_local", quote)))

    def test_nested_stadium_wins_over_a_top_level_location_string(self):
        quote = json.dumps({
            "location": "Dortmund",
            "locationStadium": "Signal Iduna Park",
        })
        envelope = extract_supplied_value(_item("venue", quote))
        self.assertEqual(envelope["proposed_value"], "Signal Iduna Park")

    def test_normalizes_german_matchday_for_conflicting_item(self):
        quote = json.dumps({"group": {"groupName": "14. Spieltag"}})
        item = _item("round", quote, state="CONFLICTING", current_value="Matchday 14")
        envelope = extract_supplied_value(item)
        self.assertEqual(envelope["proposed_value"], "Matchday 14")
        self.assertNotIn("adjudication", envelope)
        candidate = validate_candidate(
            item, envelope, model_id=DETERMINISTIC_MODEL_ID,
            prompt_sha256="a" * 64, response_sha256="b" * 64,
            evidence=item["evidence"],
        )
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")
        self.assertEqual(candidate["validator_reason"], "")

    def test_single_quote_agreeing_with_current_value_resolves_conflict(self):
        quote = json.dumps({"round": "Matchday 16"})
        item = _item("round", quote, state="CONFLICTING", current_value="Matchday 16")
        envelope = extract_supplied_value(item)
        self.assertEqual(envelope["proposed_value"], "Matchday 16")
        candidate = validate_candidate(
            item, envelope, model_id=DETERMINISTIC_MODEL_ID,
            prompt_sha256="a" * 64, response_sha256="b" * 64,
            evidence=item["evidence"],
        )
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")

    def test_nested_gameweek_number_normalizes_to_matchday(self):
        quote = json.dumps({"gameweek": {"gameweek": 16.0}})
        item = _item("round", quote, state="CONFLICTING", current_value="Matchday 16")
        envelope = extract_supplied_value(item)
        self.assertEqual(envelope["proposed_value"], "Matchday 16")
        candidate = validate_candidate(
            item, envelope, model_id=DETERMINISTIC_MODEL_ID,
            prompt_sha256="a" * 64, response_sha256="b" * 64,
            evidence=item["evidence"],
        )
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")

    def test_conflicting_round_without_agreement_is_not_extracted(self):
        quote = json.dumps({"group": {"groupName": "15. Spieltag"}})
        item = _item("round", quote, state="CONFLICTING", current_value="Matchday 14")
        self.assertIsNone(extract_supplied_value(item))

    def test_conflict_agreement_rejects_an_unknown_evidence_id(self):
        quote = json.dumps({"round": "Matchday 14"})
        item = _item("round", quote, state="CONFLICTING", current_value="Matchday 14")
        envelope = {
            "proposed_value": "Matchday 14",
            "evidence_id": "missing-evidence",
            "confidence": 0.99,
        }
        candidate = validate_candidate(
            item, envelope, model_id=DETERMINISTIC_MODEL_ID,
            prompt_sha256="a" * 64, response_sha256="b" * 64,
            evidence=item["evidence"],
        )
        self.assertEqual(candidate["validator_outcome"], "REJECT")
        self.assertEqual(candidate["validator_reason"], "EVIDENCE_ID_NOT_SUPPLIED")

    def test_model_round_value_is_normalized_before_conflict_comparison(self):
        quote = json.dumps({"group": {"groupName": "14. Spieltag"}})
        item = _item("round", quote, state="CONFLICTING", current_value="Matchday 14")
        envelope = {
            "proposed_value": "14. Spieltag",
            "evidence_id": "ev1",
            "source_url": "https://api.openligadb.de/getmatchdata/bl1/2026",
            "quoted_evidence": quote,
            "confidence": 0.99,
        }
        candidate = validate_candidate(
            item, envelope, model_id="gemini-test",
            prompt_sha256="a" * 64, response_sha256="b" * 64,
            evidence=item["evidence"],
        )
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")
        self.assertEqual(candidate["proposed_value"], "Matchday 14")

    def test_conflict_agreement_requires_the_chosen_quote_to_support_the_value(self):
        item = _item(
            "round",
            json.dumps({"group": {"groupName": "15. Spieltag"}}),
            state="CONFLICTING",
            current_value="Matchday 14",
        )
        envelope = {
            "proposed_value": "Matchday 14",
            "evidence_id": "ev1",
            "confidence": 0.99,
        }
        candidate = validate_candidate(
            item, envelope, model_id=DETERMINISTIC_MODEL_ID,
            prompt_sha256="a" * 64, response_sha256="b" * 64,
            evidence=item["evidence"],
        )
        self.assertEqual(candidate["validator_outcome"], "REJECT")
        self.assertIn(
            "CONFLICT_AGREEMENT_EVIDENCE_DOES_NOT_SUPPORT_VALUE",
            candidate["validator_reason"],
        )

    def test_two_normalized_round_values_adjudicate(self):
        item = _item("round", "{}", state="CONFLICTING", current_value="Matchday 14")
        item["evidence"] = [
            _evidence(json.dumps({"round": "Matchday 14"}), "ev1", "openfootball"),
            _evidence(json.dumps({"group": {"groupName": "14. Spieltag"}}), "ev2", "openligadb"),
        ]
        envelope = extract_supplied_value(item)
        self.assertEqual(envelope["proposed_value"], "Matchday 14")
        self.assertEqual(envelope["adjudication"]["evidence_ids"], ["ev1", "ev2"])
        candidate = validate_candidate(
            item, envelope, model_id=DETERMINISTIC_MODEL_ID,
            prompt_sha256="a" * 64, response_sha256="b" * 64,
            evidence=item["evidence"],
        )
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")

    def test_nested_unrelated_key_is_not_used_for_the_field(self):
        quote = json.dumps({"location": {"matchDateTime": "2026-12-19T15:30:00"}})
        self.assertIsNone(extract_supplied_value(_item("venue", quote)))

    def test_value_must_come_from_the_requested_field_alias(self):
        quote = json.dumps({"note": "15:30", "attendance": 75000})
        item = _item("kickoff_time_local", quote)
        self.assertIsNone(extract_supplied_value(item))

    def test_non_json_quote_falls_back_to_the_model(self):
        item = _item("kickoff_time_local", "Kick-off: 15:30")
        self.assertIsNone(extract_supplied_value(item))

    def test_extracts_result_status_from_provider_json(self):
        quote = json.dumps({"status": "FT"})
        envelope = extract_supplied_value(
            _item("result_status", quote, dataset="results")
        )
        self.assertEqual(envelope["proposed_value"], "final")

    def test_extracts_score_from_nested_provider_json(self):
        quote = json.dumps({"score": {"home": 2, "away": 0}})
        envelope = extract_supplied_value(
            _item("home_score", quote, dataset="results")
        )
        self.assertEqual(envelope["proposed_value"], "2")

    def test_status_quote_without_status_word_abstains_without_a_model(self):
        calls = []
        item = _item(
            "result_status",
            json.dumps({"date": "2026-12-20"}),
            dataset="results",
        )
        result = run_completion_worker(
            [item],
            lambda prompt: calls.append(prompt) or "{}",
            require_supplied_evidence=True,
        )
        self.assertEqual(calls, [])
        candidate = result["candidates"][0]
        self.assertEqual(candidate["validator_outcome"], "ABSTAIN")
        self.assertEqual(candidate["validator_reason"], "NO_STATUS_EVIDENCE")
        self.assertEqual(result["budget"]["requests"], 0)

    def test_status_value_must_be_a_known_status_word(self):
        quote = json.dumps({"status": "2026-12-20"})
        self.assertIsNone(
            extract_supplied_value(_item("result_status", quote, dataset="results"))
        )

    def test_worker_accepts_status_when_quote_uses_a_known_alias(self):
        quote = json.dumps({"status": "FT"})
        calls = []
        result = run_completion_worker(
            [_item("result_status", quote, dataset="results")],
            lambda prompt: calls.append(prompt) or "{}",
            require_supplied_evidence=True,
        )
        self.assertEqual(calls, [])
        candidate = result["candidates"][0]
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")
        self.assertEqual(candidate["proposed_value"], "final")
        self.assertEqual(candidate["validator_reason"], "")

    def test_extracts_score_from_openfootball_array(self):
        quote = json.dumps({"score": [2, 0]})
        home = extract_supplied_value(_item("home_score", quote, dataset="results"))
        away = extract_supplied_value(_item("away_score", quote, dataset="results"))
        self.assertEqual(home["proposed_value"], "2")
        self.assertEqual(away["proposed_value"], "0")

    def test_extracts_half_time_score_from_openfootball_mapping(self):
        quote = json.dumps({"score": {"ht": [1, 0], "ft": [2, 0]}})
        home = extract_supplied_value(
            _item("half_time_home_score", quote, dataset="results")
        )
        away = extract_supplied_value(
            _item("half_time_away_score", quote, dataset="results")
        )
        self.assertEqual(home["proposed_value"], "1")
        self.assertEqual(away["proposed_value"], "0")

    def test_worker_accepts_openfootball_score_without_a_model(self):
        quote = json.dumps({"score": [0, 0]})
        calls = []
        result = run_completion_worker(
            [_item("away_score", quote, dataset="results")],
            lambda prompt: calls.append(prompt) or "{}",
            require_supplied_evidence=True,
        )
        self.assertEqual(calls, [])
        candidate = result["candidates"][0]
        self.assertEqual(candidate["validator_outcome"], "ACCEPT")
        self.assertEqual(candidate["proposed_value"], "0")
        self.assertEqual(candidate["model_id"], DETERMINISTIC_MODEL_ID)

    def test_object_form_half_time_score_uses_the_requested_side(self):
        quote = json.dumps({"halfTimeScore": {"home": 1, "away": 0}})
        home = extract_supplied_value(
            _item("half_time_home_score", quote, dataset="results")
        )
        away = extract_supplied_value(
            _item("half_time_away_score", quote, dataset="results")
        )
        self.assertEqual(home["proposed_value"], "1")
        self.assertEqual(away["proposed_value"], "0")
