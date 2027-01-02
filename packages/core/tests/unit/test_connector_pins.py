"""The image installs the mail and calendar servers the code was checked against.

The gateway's gates, the Outlook backend and the Connected Systems text name the
exact version of each server they follow: a tool or argument renamed between
that version and the installed one would pass a gate unseen, or fail a call. So
docker/Dockerfile's pins must match every place that says which version it is.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
CORE = ROOT / "packages" / "core" / "openexecutive"
DOCKERFILE = ROOT / "docker" / "Dockerfile"

PINS = {
    "ms-365-mcp-server": r"@softeria/ms-365-mcp-server@(\d+\.\d+\.\d+)",
    "workspace-mcp": r"workspace-mcp==(\d+\.\d+\.\d+)",
}
# Where each server's followed version is written, and how it reads there.
NAMED = [
    ("ms-365-mcp-server", CORE / "orchestrator" / "mcp_gateway.py", r"Names track @softeria/ms-365-mcp-server (\d+\.\d+\.\d+)"),
    ("ms-365-mcp-server", CORE / "integrations" / "workspace" / "microsoft.py", r"track @softeria/ms-365-mcp-server (\d+\.\d+\.\d+)"),
    ("ms-365-mcp-server", ROOT / ".env.example", r"@softeria/ms-365-mcp-server@(\d+\.\d+\.\d+)"),
    ("workspace-mcp", CORE / "orchestrator" / "mcp_gateway.py", r"Names track workspace-mcp (\d+\.\d+\.\d+)"),
    ("workspace-mcp", CORE / "prompts" / "connected_systems.py", r"workspace-mcp (\d+\.\d+\.\d+) \(pinned in docker/Dockerfile\)"),
    ("workspace-mcp", CORE / "architecture" / "architecture-facts.yaml", r"workspace-mcp==(\d+\.\d+\.\d+)"),
    ("workspace-mcp", ROOT / "docker" / "check-gateway-env.py", r'WORKSPACE_EXACT = \{"workspace-mcp": "(\d+\.\d+\.\d+)"\}'),
]


def _versions(path: Path, pattern: str) -> set[str]:
    return set(re.findall(pattern, path.read_text(encoding="utf-8")))


@pytest.mark.parametrize(("server", "path", "pattern"), NAMED, ids=[f"{s}-{p.name}" for s, p, _ in NAMED])
def test_the_image_installs_the_version_the_code_follows(server: str, path: Path, pattern: str) -> None:
    installed = _versions(DOCKERFILE, PINS[server])
    assert len(installed) == 1, f"docker/Dockerfile should pin {server} once: {installed}"
    # An empty set means the wording moved: point NAMED at the new one.
    assert _versions(path, pattern) == installed
