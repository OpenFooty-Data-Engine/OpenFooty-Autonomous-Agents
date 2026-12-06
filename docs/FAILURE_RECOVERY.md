# Bounded automatic failure recovery

## Recovery sequence

1. A transient provider/network failure or invalid model output may requeue the
   original task while its configured attempt budget remains.
2. A quota, authentication, permission, refusal or unknown failure blocks or
   terminates the task; it is not retried blindly and does not create repair work.
3. When an invalid-output/test failure exhausts the original task's retry budget,
   the dispatcher may enqueue one repair child from a structured
   `RepairRequest`.
4. The repair child is restricted to paths already present in the original task
   allowlist, carries the original acceptance criteria plus the failed-check
   requirement, and starts without reconnaissance evidence.
5. The repair child must be scanned against the current target commit before it
   can be claimed. It receives at most two attempts.
6. A repair child cannot create another repair child. If it fails, it is
   escalated for human diagnosis rather than looping.

## Idempotency and safety

- One repair child is allowed per original task.
- Repair task IDs are deterministic; repeated planner calls do not duplicate
  the child.
- Only the failing check name and affected path list are stored. Raw test logs,
  provider responses, tokens and exception text are not copied into the ledger.
- The affected paths must be a subset of the original task's allowlist.
- No model may expand its own path scope or alter the retry budget.
- Completion still requires the exact-head PR checks and independent auditor
  evidence gate.

The planner creates a durable queued task in the ledger. It does not claim that
an agent is already running, that a provider quota is available, or that a
repair has passed.
