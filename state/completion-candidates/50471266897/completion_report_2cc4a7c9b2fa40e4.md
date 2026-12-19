# AI data completion report

- Queue: `0f47d92409a71414fd81ba775c872e48eced8cff67c5876d3dc7d55030f66b0e`
- Season: `None`
- Queue items total: 20
- Investigated this run: 20
- Deferred to later runs: 0
- Queued incomplete: 20
- Proposed: 20
- Accepted: 2
- Rejected: 11
- Abstained: 7

Abstain reasons: `NO_PUBLISHED_KICKOFF_TIME` 7
Reject reasons: `CONTRADICTION_REQUIRES_ADJUDICATION` 9, `QUOTE_DOES_NOT_CONTAIN_VALUE` 2

| Competition | Dataset | Field | Provider | Queued | Proposed | Accepted | Rejected | Abstained |
|---|---|---|---|---:|---:|---:|---:|---:|
| de-bundesliga | fixtures | kickoff_time_local | bundesliga-official,canonical,database,football-data-org,goal-api,raw | 5 | 5 | 0 | 5 | 0 |
| de-bundesliga | fixtures | round | bundesliga-official,canonical | 1 | 1 | 1 | 0 | 0 |
| eng-pl | fixtures | round | canonical,premierleague-official | 3 | 3 | 1 | 2 | 0 |
| es-laliga | fixtures | kickoff_time_local | cache,canonical,football-data-org,goal-api,laliga-official,raw | 4 | 4 | 0 | 0 | 4 |
| it-serie-a | fixtures | kickoff_time_local | canonical,database,football-data-org,goal-api,lega-serie-a-official,raw | 3 | 3 | 0 | 0 | 3 |
| it-serie-a | fixtures | round | canonical,lega-serie-a-official | 1 | 1 | 0 | 1 | 0 |
| nl-eredivisie | fixtures | kickoff_time_local | canonical,database,football-data-org,goal-api,raw | 3 | 3 | 0 | 3 | 0 |

> verified_completeness_after_if_promoted counts accepted candidates only. No candidate is promoted by this report; canonical fixtures and results are unchanged.
