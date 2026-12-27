# AI data completion report

- Queue: `ce989f8807fd587625c5316771229f447445a316d773b97b85ab9835ae660d22`
- Season: `None`
- Queue items total: 20
- Investigated this run: 20
- Deferred to later runs: 0
- Queued incomplete: 20
- Proposed: 20
- Accepted: 1
- Rejected: 16
- Abstained: 3

Abstain reasons: `NO_SUPPLIED_EVIDENCE` 3
Reject reasons: `CONTRADICTION_REQUIRES_ADJUDICATION` 5, `QUOTE_DOES_NOT_CONTAIN_VALUE` 11

| Competition | Dataset | Field | Provider | Queued | Proposed | Accepted | Rejected | Abstained |
|---|---|---|---|---:|---:|---:|---:|---:|
| eng-championship | fixtures | kickoff_time_local | canonical,database,efl-official,football-data-org,goal-api,raw | 1 | 1 | 0 | 1 | 0 |
| eng-pl | fixtures | round | canonical,premierleague-official | 12 | 12 | 1 | 11 | 0 |
| pt-primeira-liga | fixtures | round | canonical,liga-portugal-official | 7 | 7 | 0 | 4 | 3 |

> verified_completeness_after_if_promoted counts accepted candidates only. No candidate is promoted by this report; canonical fixtures and results are unchanged.
