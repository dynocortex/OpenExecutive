"""Check the MCP gateway's pre-warmed uvx env at image build time.

uvx resolves extensible-mcp's dependencies under the gateway's
--exclude-newer cutoff, not from uv.lock, so Dependabot never sees that env.
This prints what the Dockerfile's pre-warm installed and exits non-zero when a
package is below the release that fixed an advisory against it, when fastembed
is not exactly the version the model bake uses, or when a checked package is
missing from the env.

An env is the gateway's when it holds extensible-mcp's own dist-info, so other
envs in uv's cache never count. With no such env the pre-warm fell through to
its `|| true` (GitHub unreachable); that is printed and checks nothing, and the
release run sheets stop on it.

Usage: python check-gateway-env.py [uv cache dir]   (default /root/.cache/uv)
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    from packaging.version import Version
except ImportError:  # the image's system Python always has pip's copy
    from pip._vendor.packaging.version import Version

# The first release with the fix for each advisory against the versions the
# gateway's env had at the 2026-09-23 cutoff (Dependabot triage, Nov 29).
FLOORS = {
    "authlib": "1.9.1",
    "certifi": "2026.10.18",
    "dnspython": "2.9.2",
    "fastmcp": "4.1.2",
    "filelock": "4.2.1",
    "joserfc": "1.7.6",
    "opentelemetry-api": "1.45.2",
    "pillow": "13.0.0",
    "pyjwt": "2.15.0",
}
# Exactly the fastembed docker/Dockerfile bakes the model with: another one may
# not load the baked cache offline.
EXACT = {"fastembed": "0.9.1"}


def _dists(site_packages: Path) -> dict[str, str]:
    found = {}
    for dist in site_packages.glob("*.dist-info"):
        name, _, version = dist.name[: -len(".dist-info")].partition("-")
        found[name.lower().replace("_", "-")] = version
    return found


def problems(cache: Path) -> tuple[list[str], list[str]]:
    """(report lines, problems) for every gateway env under ``cache``."""
    lines: list[str] = []
    bad: list[str] = []
    envs = [
        dists
        for site in sorted(cache.glob("archive-v0/*/lib/python3*/site-packages"))
        if "extensible-mcp" in (dists := _dists(site))
    ]
    if not envs:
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


def main(argv: list[str]) -> int:
    cache = Path(argv[1]) if len(argv) > 1 else Path("/root/.cache/uv")
    lines, bad = problems(cache)
    print("\n".join(lines))
    if bad:
        print("gateway env off its floors or pins: " + ", ".join(bad), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
