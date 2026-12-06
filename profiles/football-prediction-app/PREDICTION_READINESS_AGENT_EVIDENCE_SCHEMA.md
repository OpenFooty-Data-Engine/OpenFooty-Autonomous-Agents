# Prediction Readiness Agent evidence contract

The agent performs read-only evidence assessment. It writes only its timestamped GitHub Actions report/checkpoint artifacts and a summary comment on tracking issue #798. It never collects live data, predicts, trains, writes to a database, or changes model policy. Evidence aggregation is deterministic and deliberately makes no LLM/provider calls; therefore it cannot be stalled by model-provider quotas.

## Fixture evidence packet

Supply a repository-relative JSON file to the manual Prediction Readiness Agent workflow. The top-level shape is illustrated below:

```json
{
  "fixture": {
    "canonical_fixture_id": "canonical-id",
    "competition_id": "canonical-competition-id",
    "season_id": "canonical-season-id",
    "status": "scheduled",
    "kickoff_utc": "2027-01-01T15:00:00Z"
  },
  "teams": {
    "home": {
      "completed_matches": [
        {"fixture_id": "history-id", "kickoff_utc": "2026-12-01T15:00:00Z", "goals_for": 1, "goals_against": 0, "opponent_strength": {"rank": 8}}
      ],
      "tactical_evidence": {
        "playing_style": {},
        "defensive_structure": {},
        "attacking_approach": {},
        "tactical_compatibility": {}
      },
      "player_availability": {"status": "available"}
    },
    "away": {
      "completed_matches": [],
      "tactical_evidence": {},
      "player_availability": {"status": "unknown_with_reason", "reason": "No verified availability feed"}
    }
  },
  "engine_gate": {"prediction_ready": false, "blockers": ["replace_with_verified_gate_evidence"]},
  "app_contract": {"compatible": false, "read_only": true}
}
```

This is a schema illustration, not real match evidence. Each team needs at least five completed, score-valid matches; ten is the target. Each of the latest ten must retain opponent-strength evidence. Missing goals, opponent strength, tactical dimensions, availability state, Engine gate, or App contract evidence blocks READY. The agent never fills missing values. A real fixture must be future-dated, explicitly scheduled, and identified by canonical IDs.

## Six specialist workstreams

The coordination index is reports/prediction_readiness_agent/evidence_manifest.json. Each workstream entry should be populated only after its owner publishes a timestamped JSON report. owned_paths records the paths it owns; the coordinator compares these against open PR files and marks overlaps as conflicts. A missing manifest entry or report is not a pass.

The six roles remain independent. The coordinator consumes their evidence and reports conflicts; it does not replace, duplicate, or silently reassign their work.

## Readiness meanings

- READY: all required current reports, all six workstream reports, and fixture-level gates pass.
- PARTIALLY_READY: foundational project evidence is valid, but specialist evidence is incomplete.
- BLOCKED: required reports are missing/stale/invalid, identity/history/Layer 2 gates fail, or fixture-level evidence is absent or fails.

The current repository reports may therefore correctly produce BLOCKED until the upstream evidence is refreshed. That is not an agent failure; it is the safety gate working as intended.
