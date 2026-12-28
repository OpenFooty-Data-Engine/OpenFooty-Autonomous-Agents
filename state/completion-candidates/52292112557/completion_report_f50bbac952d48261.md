# AI data completion report

- Queue: `d20accc0afadd260e2767d7d7bf13ce7bd6871186b17e0924d5549a24327f94d`
- Season: `None`
- Queue items total: 20
- Investigated this run: 20
- Deferred to later runs: 0
- Queued incomplete: 20
- Proposed: 20
- Accepted: 4
- Rejected: 12
- Abstained: 4

Abstain reasons: `NO_PUBLISHED_KICKOFF_TIME` 1, `NO_SUPPLIED_EVIDENCE` 3
Reject reasons: `CONTRADICTION_REQUIRES_ADJUDICATION` 4, `QUOTE_DOES_NOT_CONTAIN_VALUE` 7, `invalid or missing proposed_value` 1

| Competition | Dataset | Field | Provider | Queued | Proposed | Accepted | Rejected | Abstained |
|---|---|---|---|---:|---:|---:|---:|---:|
| eng-championship | fixtures | kickoff_time_local | canonical,database,efl-official,football-data-org,goal-api,raw | 1 | 1 | 0 | 1 | 0 |
| eng-pl | fixtures | round | canonical,premierleague-official | 11 | 11 | 4 | 7 | 0 |
| fr-ligue-1 | fixtures | kickoff_time_local | canonical,football-data-org,lfp-official,raw | 1 | 1 | 0 | 1 | 0 |
| it-serie-a | fixtures | kickoff_time_local | canonical,football-data-org,lega-serie-a-official,raw | 1 | 1 | 0 | 0 | 1 |
| pt-primeira-liga | fixtures | round | canonical,liga-portugal-official | 6 | 6 | 0 | 3 | 3 |

> verified_completeness_after_if_promoted counts accepted candidates only. No candidate is promoted by this report; canonical fixtures and results are unchanged.
