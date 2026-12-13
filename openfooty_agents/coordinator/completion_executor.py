"""Role-gated workflow step for completion investigation.

This is deliberately separate from the patch-PR executor and the task ledger
settlement: a completion run produces candidate artifacts, not a pull request,
and must never claim a canonical data write.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from openfooty_agents.contracts.role_contract import Role
from openfooty_agents.coordinator.worker import ExecutionOutcome
from openfooty_agents.execution.completion_worker import (
    DEFAULT_ALLOWED_HOSTS,
    run_completion_worker,
    write_worker_artifacts,
)
from openfooty_agents.providers.completion_route import build_grounded_investigator
from openfooty_agents.providers.investigation_budget import InvestigationBudget
from openfooty_agents.providers.routing import FailureKind


class CompletionInvestigationError(ValueError):
    """The task or queue cannot be run by the completion investigator."""


class CompletionInvestigationExecutor:
    """Run the bounded completion worker for a `data_completion` task."""

    def __init__(
        self,
        *,
        output_dir: str | Path,
        investigate: Callable[[str], Any] | None = None,
        budget: InvestigationBudget | None = None,
        model_id: str = "gemini-3.8-flash",
        allowed_hosts: Iterable[str] = DEFAULT_ALLOWED_HOSTS,
    ):
        self.output_dir = Path(output_dir)
        self._investigate = investigate
        self.budget = budget or InvestigationBudget()
        self.model_id = model_id
        self.allowed_hosts = tuple(allowed_hosts)

    def _investigator(self) -> Callable[[str], Any]:
        if self._investigate is None:
            self._investigate = build_grounded_investigator()
        return self._investigate

    def run(
        self,
        task,
        items: Iterable[Mapping[str, Any]],
        *,
        output_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        if str(getattr(task, "role", "")) != Role.DATA_COMPLETION.value:
            raise CompletionInvestigationError(
                "Only the data_completion role may run completion investigation"
            )
        result = run_completion_worker(
            items,
            self._investigator(),
            budget=self.budget,
            model_id=self.model_id,
            allowed_hosts=self.allowed_hosts,
        )
        target = Path(output_dir) if output_dir is not None else self.output_dir
        candidates_path, report_path = write_worker_artifacts(result, target)
        return {
            "result": result,
            "candidates_path": str(candidates_path),
            "report_path": str(report_path),
        }

    def run_from_queue_file(
        self,
        task,
        queue_path: str | Path,
        *,
        output_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        payload = json.loads(Path(queue_path).read_text(encoding="utf-8"))
        items = payload.get("items") if isinstance(payload, Mapping) else payload
        if not isinstance(items, list):
            raise CompletionInvestigationError("Queue file must contain a list of items")
        return self.run(task, items, output_dir=output_dir)

    def __call__(self, task) -> ExecutionOutcome:
        """Ledger executor entry point: complete on an artifact, never a PR."""
        if str(getattr(task, "role", "")) != Role.DATA_COMPLETION.value:
            return ExecutionOutcome(
                False, FailureKind.PERMISSION,
                "Only the data_completion role may run completion investigation",
            )
        queue_path = os.environ.get("OPENFOOTY_COMPLETION_QUEUE", "").strip()
        if not queue_path:
            return ExecutionOutcome(
                False, FailureKind.CONFIGURATION,
                "Completion queue artifact path is not configured",
            )
        output_dir = os.environ.get("OPENFOOTY_COMPLETION_OUTPUT", "").strip()
        try:
            artifacts = self.run_from_queue_file(
                task, queue_path, output_dir=output_dir or self.output_dir
            )
            digest = hashlib.sha256(
                Path(artifacts["candidates_path"]).read_bytes()
            ).hexdigest()
        except (CompletionInvestigationError, OSError, ValueError):
            return ExecutionOutcome(
                False, FailureKind.INVALID_OUTPUT,
                "Completion investigation produced no content-addressed candidate artifact",
            )
        return ExecutionOutcome(
            True,
            message="Completion candidates written",
            artifact_kind="completion_candidates",
            artifact_sha256=digest,
        )


class RoleDispatchingExecutor:
    """Route `data_completion` tasks to the artifact executor; all others patch."""

    def __init__(self, default, completion):
        self.default = default
        self.completion = completion

    def __call__(self, task) -> ExecutionOutcome:
        if str(getattr(task, "role", "")) == Role.DATA_COMPLETION.value:
            return self.completion(task)
        return self.default(task)
