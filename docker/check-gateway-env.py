"""Check the MCP gateway's pre-warmed uvx env at image build time.

uvx resolves extensible-mcp's dependencies under the gateway's
--exclude-newer cutoff, not from uv.lock, so Dependabot never sees that env.
This prints what the Dockerfile's pre-warm installed and exits non-zero when a
package is below the release that fixed an advisory against it, when fastembed
is not exactly the version the model bake uses, or when a checked package is
missing from the env.

An env is the gateway's when it holds extensible-mcp's own dist-info, so other
envs in uv's cache never count. The pre-warm leaves a marker file when it
completes: with the marker and no such env, uv's cache layout has changed
under this script, which fails rather than check nothing. With neither, the
pre-warm fell through to its `|| true` (GitHub unreachable); that is printed
and checks nothing, and the release run sheets stop on it.

The co-located workspace-mcp venv (Google's tools and OAuth) is held to the
same floors for every checked package it has, plus its own (oauthlib), and to
exactly the workspace-mcp the Dockerfile pins. It must exist.

Usage: python check-gateway-env.py [uv cache dir] [pre-warm marker] [workspace-mcp venv]
       (defaults /root/.cache/uv, /opt/gateway-prewarmed and /opt/workspace-mcp)
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    from packaging.version import Version
except ImportError:  # the image's system Python always has pip's copy
    from pip._vendor.packaging.version import Version

# The first release with the fix for each advisory against the versions the
# gateway's env had at the 2026-09-23 cutoff (Dependabot triage, Nov 29), and,
# for packages the env was already past, the version it resolves at the
# 2026-11-10 cutoff, so a later cutoff or commit move can't take them back.
# filelock's is the fix for GHSA-jcf5-mpj4-xfg8, GHSA-gvhc-qmqx-22pq and
# GHSA-69rv-9gxw-r2jh (4.3.0, Nov 22), which the 2026-11-23 cutoff admits.
FLOORS = {
    "anyio": "4.14.2",
    "authlib": "1.9.1",
    "certifi": "2026.10.18",
    "cryptography": "50.0.0",
    "dnspython": "2.9.2",
    "fastmcp": "4.1.2",
    "filelock": "4.3.0",
    "fsspec": "2026.6.0",
    "idna": "3.15",
    "joserfc": "1.7.6",
    "opentelemetry-api": "1.45.2",
    "pillow": "13.0.0",
    "pyjwt": "2.15.0",
    "python-multipart": "0.0.31",
    "starlette": "1.3.1",
    "urllib3": "2.8.0",
}
# Exactly the fastembed docker/Dockerfile bakes the model with: another one may
# not load the baked cache offline.
EXACT = {"fastembed": "0.9.1"}
# The workspace-mcp venv: the floors above for whichever of those packages it
# has, these too, and exactly the pinned workspace-mcp.
WORKSPACE_FLOORS = {"oauthlib": "4.0.1"}
WORKSPACE_EXACT = {"workspace-mcp": "2.1.0"}


def _dists(site_packages: Path) -> dict[str, str]:
    found = {}
    for dist in site_packages.glob("*.dist-info"):
        name, _, version = dist.name[: -len(".dist-info")].partition("-")
        found[name.lower().replace("_", "-")] = version
    return found


def problems(cache: Path, marker: Path | None = None) -> tuple[list[str], list[str]]:
    """(report lines, problems) for every gateway env under ``cache``."""
    lines: list[str] = []
    bad: list[str] = []
    envs = [
        dists
        for site in sorted(cache.glob("archive-v0/*/lib/python3*/site-packages"))
        if "extensible-mcp" in (dists := _dists(site))
    ]
    if not envs:
        if marker is not None and marker.exists():
            bad.append(f"the pre-warm completed ({marker}) but no gateway env was found under {cache}")
        else:
            lines.append("gateway env: not pre-warmed; nothing to check")
        return lines, bad
    for dists in envs:
        for name, want in sorted({**FLOORS, **EXACT}.items()):
            have = dists.get(name)
            lines.append(f"gateway env: {name} {have or 'missing'}")
            if have is None:
                bad.append(f"{name} missing")
            elif name in EXACT and Version(have) != Version(want):
                bad.append(f"{name} {have} != {want}")
            elif name in FLOORS and Version(have) < Version(want):
                bad.append(f"{name} {have} < {want}")
    return lines, bad


def workspace_problems(venv: Path) -> tuple[list[str], list[str]]:
    """(report lines, problems) for the workspace-mcp venv at ``venv``."""
    lines: list[str] = []
    bad: list[str] = []
    sites = sorted(venv.glob("lib/python3*/site-packages"))
    if not sites:
        return lines, [f"no workspace-mcp venv at {venv}"]
    dists = _dists(sites[0])
    for name, want in sorted(WORKSPACE_EXACT.items()):
        have = dists.get(name)
        lines.append(f"workspace-mcp env: {name} {have or 'missing'}")
        if have is None or Version(have) != Version(want):
            bad.append(f"workspace-mcp env: {name} {have or 'missing'} != {want}")
    for name, want in sorted({**FLOORS, **WORKSPACE_FLOORS}.items()):
        have = dists.get(name)
        if have is None:
            continue
        lines.append(f"workspace-mcp env: {name} {have}")
        if Version(have) < Version(want):
            bad.append(f"workspace-mcp env: {name} {have} < {want}")
    return lines, bad


def main(argv: list[str]) -> int:
    cache = Path(argv[1]) if len(argv) > 1 else Path("/root/.cache/uv")
    marker = Path(argv[2]) if len(argv) > 2 else Path("/opt/gateway-prewarmed")
    workspace = Path(argv[3]) if len(argv) > 3 else Path("/opt/workspace-mcp")
    lines, bad = problems(cache, marker)
    ws_lines, ws_bad = workspace_problems(workspace)
    lines += ws_lines
    bad += ws_bad
    print("\n".join(lines))
    if bad:
        print("gateway env off its floors or pins: " + ", ".join(bad), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
