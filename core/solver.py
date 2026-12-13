"""Iterative provider orchestration for one task."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Optional

from kit.router_policy import remaining_task_deadline
from core.router import ProviderRouter
from core.verifier import verify_answer
from providers.gpt import GPTProvider, GPTProviderError
from providers.gemini import GeminiProvider, GeminiProviderError


class Solver:
    def __init__(self, *, workspace: Path, store=None) -> None:
        self.workspace = workspace
        self.router = ProviderRouter()
        self.store = store

    async def solve(
        self,
        task: dict[str, Any],
        *,
        feedback: Optional[str] = None,
        quota_probe=None,
    ) -> tuple[str, str, str]:
        created_epoch = time.time()
        if task.get("created_at"):
            try:
                from datetime import datetime
                created_epoch = datetime.fromisoformat(str(task["created_at"]).replace("Z", "+00:00")).timestamp()
            except Exception:
                pass

        official = task.get("official_deadline_seconds")
        deadline = remaining_task_deadline(
            created_epoch=created_epoch,
            official_deadline_seconds=float(official) if official else None,
            max_task_seconds=float(os.environ.get("MAX_TASK_DEADLINE_SECONDS", "360")),
        )
        if deadline <= 0:
            raise TimeoutError("Task deadline exhausted before provider attempt")

        provider_name, model, reason = self.router.next_provider(quota_probe=quota_probe)
        if not provider_name:
            raise RuntimeError(reason)

        prompt = str(task.get("question") or "")
        if feedback:
            prompt += "\n\nOfficial rejection feedback (authoritative): " + feedback
        prefix = None
        task_dir = self.workspace / f"task-{task['id']}"
        task_dir.mkdir(parents=True, exist_ok=True)

        last_error: Exception | None = None
        initial = next(spec for spec in self.router.policy.providers if spec.name == provider_name)
        candidates = [initial]
        if provider_name == "openai":
            candidates.extend(spec for spec in self.router.policy.providers if spec.name == "google")

        for spec in candidates:
            for attempt, effort in enumerate(spec.efforts[:3], start=1):
                remaining = remaining_task_deadline(
                    created_epoch=created_epoch,
                    official_deadline_seconds=float(official) if official else None,
                    max_task_seconds=float(os.environ.get("MAX_TASK_DEADLINE_SECONDS", "360")),
                )
                if remaining <= 0:
                    last_error = TimeoutError("Shared task deadline exhausted")
                    break

                quota = quota_probe(spec.name) if quota_probe else None
                if quota is None:
                    from core.quota import check_gpt, check_gemini
                    quota = check_gpt() if spec.name == "openai" else check_gemini()
                eligible, quota_reason = self.router.policy.is_quota_eligible(quota)
                if not eligible:
                    last_error = RuntimeError(f"{spec.name} quota unavailable: {quota_reason}")
                    break

                started = time.monotonic()
                try:
                    timeout = min(
                        remaining,
                        float(os.environ.get("TDS_PROVIDER_TIMEOUT_SECONDS", "120")),
                    )
                    if spec.name == "openai":
                        raw = await GPTProvider(spec.model).solve(
                            prompt, effort=effort, deadline_seconds=timeout
                        )
                    else:
                        raw = await GeminiProvider(spec.model).solve(
                            prompt,
                            effort=effort,
                            deadline_seconds=timeout,
                            task_dir=task_dir,
                        )
                    formatted = verify_answer(raw)
                    if self.store:
                        self.store.record_attempt(
                            int(task["id"]),
                            provider=spec.name,
                            model=spec.model,
                            attempt=attempt,
                            effort=effort,
                            duration=time.monotonic() - started,
                            accepted=True,
                            reason="candidate_generated; independent_verification_pending",
                        )
                    return formatted, spec.name, spec.model
                except (GPTProviderError, GeminiProviderError, PermissionError, ValueError, TimeoutError, OSError) as exc:
                    last_error = exc
                    if self.store:
                        self.store.record_attempt(
                            int(task["id"]),
                            provider=spec.name,
                            model=spec.model,
                            attempt=attempt,
                            effort=effort,
                            duration=time.monotonic() - started,
                            accepted=False,
                            reason=str(exc),
                        )

        raise RuntimeError(f"All eligible providers failed: {last_error}")
