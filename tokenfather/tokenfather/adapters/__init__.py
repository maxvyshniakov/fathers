"""Provider adapters that normalize each harness's transcript format into RequestRecord rows."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from ..pricing import load_provider_cache_policies, policy_for_provider
from ..schema import RequestRecord
from .antigravity import AntigravityAdapter
from .claude_code import ClaudeCodeAdapter
from .codex import CodexAdapter


class ProviderAdapter(Protocol):
    name: str

    def discover(self, home: Path) -> list[Path]: ...

    def parse_lines(
        self,
        path: Path,
        lines: list[str],
        cursor: dict[str, Any],
        host: str,
    ) -> list[RequestRecord]: ...


def default_adapters(*, models_path: Path | None = None) -> list[ProviderAdapter]:
    policies = load_provider_cache_policies(models_path)
    return [
        ClaudeCodeAdapter(cache_policy=policy_for_provider("claude-code", policies)),
        CodexAdapter(cache_policy=policy_for_provider("codex", policies)),
        AntigravityAdapter(cache_policy=policy_for_provider("antigravity", policies)),
    ]
