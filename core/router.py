"""Provider selection and shared deadline enforcement."""

from __future__ import annotations

import os
from typing import Callable, Optional

from kit.router_policy import RouterPolicy
from core.quota import check_gpt, check_gemini


class ProviderRouter:
    def __init__(self) -> None:
        threshold = float(os.environ.get("QUOTA_THRESHOLD_PCT", "90"))
        self.policy = RouterPolicy(threshold)

    def next_provider(self, *, quota_probe: Optional[Callable[[str], dict]] = None) -> tuple[str, str, str]:
        for spec in self.policy.providers:
            quota = (quota_probe(spec.name) if quota_probe else (
                check_gpt() if spec.name == "openai" else check_gemini()
            ))
            eligible, reason = self.policy.is_quota_eligible(quota)
            if eligible:
                return spec.name, spec.model, reason
        return "", "", "all_providers_quota_unavailable_or_exceeded"
