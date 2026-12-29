# AI data completion report

- Queue: `46201c039ee34f7a83098c77c563c2e54e8436bbd6710647260ff3e598b5dae7`
- Season: `None`
- Queue items total: 20
- Investigated this run: 20
- Deferred to later runs: 0
- Queued incomplete: 20
- Proposed: 20
- Accepted: 4
- Rejected: 10
- Abstained: 6

Abstain reasons: `NO_PUBLISHED_KICKOFF_TIME` 3, `NO_SUPPLIED_EVIDENCE` 3
Reject reasons: `CONTRADICTION_REQUIRES_ADJUDICATION` 1, `QUOTE_DOES_NOT_CONTAIN_VALUE` 7, `invalid or missing proposed_value` 2

| Competition | Dataset | Field | Provider | Queued | Proposed | Accepted | Rejected | Abstained |
|---|---|---|---|---:|---:|---:|---:|---:|
| eng-championship | fixtures | kickoff_time_local | canonical,database,efl-official,football-data-org,goal-api,raw | 1 | 1 | 0 | 1 | 0 |
| eng-pl | fixtures | round | canonical,premierleague-official | 11 | 11 | 4 | 7 | 0 |
| fr-ligue-1 | fixtures | kickoff_time_local | canonical,football-data-org,lfp-official,raw | 3 | 3 | 0 | 2 | 1 |
| it-serie-a | fixtures | kickoff_time_local | canonical,football-data-org,lega-serie-a-official,raw | 2 | 2 | 0 | 0 | 2 |
| pt-primeira-liga | fixtures | round | canonical,liga-portugal-official | 3 | 3 | 0 | 0 | 3 |

> verified_completeness_after_if_promoted counts accepted candidates only. No candidate is promoted by this report; canonical fixtures and results are unchanged.
