"""Guards the extensible-mcp pin shared by the MCP gateway and the API image.

The gateway launches extensible-mcp with ``uvx --exclude-newer <cutoff> --from
git+...@<commit>`` and the Dockerfile pre-warms uv's cache with the same
invocation. The commit pins extensible-mcp's code; the cutoff pins the
resolution of its dependencies, which uvx otherwise redoes against PyPI on
every networked start. Both invocations must match exactly: a mismatch means
the image caches one set of packages and the runtime resolves another, which is
the floating-code problem the pin exists to remove, plus a startup that needs
the network.
"""

from __future__ import annotations

import re
from pathlib import Path

from openexecutive.orchestrator import mcp_gateway

DOCKERFILE = Path(__file__).resolve().parents[4] / "docker" / "Dockerfile"
PREWARM = re.compile(r"\buvx\s+((?:\S+\s+)*?extensible-mcp)\b")
# Upstream, or the project's fork while a fix waits upstream; nothing else.
COMMIT_PIN = re.compile(
    r"^git\+https://github\.com/(SenteLabsAI|dynocortex)/extensible-mcp@[0-9a-f]{40}"
)


def _dockerfile_prewarm_args() -> list[tuple[str, ...]]:
    """Arguments between ``uvx`` and ``extensible-mcp`` in every RUN that pre-warms it."""
    lines = [
        line
        for line in DOCKERFILE.read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("#")
    ]
    joined = "\n".join(lines).replace("\\\n", " ")
    return [
        tuple(match.split())
        for instruction in joined.splitlines()
        if instruction.strip().startswith("RUN ")
        for match in PREWARM.findall(instruction)
    ]


def test_gateway_pins_extensible_mcp_to_a_full_commit() -> None:
    assert COMMIT_PIN.fullmatch(mcp_gateway._EXTENSIBLE_MCP_GIT), (
        f"{mcp_gateway._EXTENSIBLE_MCP_GIT!r} is not pinned to a 40-character commit; a branch, "
        "tag or short hash lets the gateway's code change without a new image"
    )
    assert mcp_gateway._EXTENSIBLE_MCP_GIT.endswith(mcp_gateway._EXTENSIBLE_MCP_REV)


def test_gateway_freezes_dependency_resolution_with_a_cutoff() -> None:
    args = mcp_gateway._EXTENSIBLE_MCP_LAUNCH_ARGS
    assert "--exclude-newer" in args, (
        "without --exclude-newer uvx re-resolves extensible-mcp's dependencies against PyPI on "
        "every networked start, so a pinned commit still runs new third-party code"
    )
    cutoff = args[args.index("--exclude-newer") + 1]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", cutoff), cutoff
    assert args[-3:] == ("--from", mcp_gateway._EXTENSIBLE_MCP_GIT, mcp_gateway._EXTENSIBLE_MCP_CMD)


# fastembed 0.8.1's PyPI upload time. Any earlier cutoff resolves 0.8.0, which
# pads to a fixed 128 tokens but truncates at 256, so embedding the Google
# Workspace tool descriptions raises and the gateway never starts.
_FASTEMBED_0_8_1_PUBLISHED = "2026-09-22T20:01:22Z"


def test_cutoff_admits_the_fastembed_padding_fix() -> None:
    args = mcp_gateway._EXTENSIBLE_MCP_LAUNCH_ARGS
    cutoff = args[args.index("--exclude-newer") + 1]
    # Same fixed-width UTC format (checked above), so string order is time order.
    assert cutoff > _FASTEMBED_0_8_1_PUBLISHED, (
        f"cutoff {cutoff} resolves fastembed 0.8.0, whose batch padding breaks the gateway's "
        "tool index; keep it after fastembed 0.8.1's release"
    )


def test_dockerfile_prewarm_matches_the_gateway_launch() -> None:
    prewarms = _dockerfile_prewarm_args()
    assert prewarms, "docker/Dockerfile no longer pre-warms extensible-mcp with uvx"
    assert set(prewarms) == {mcp_gateway._EXTENSIBLE_MCP_LAUNCH_ARGS}, (
        f"docker/Dockerfile pre-warms with {prewarms} but the gateway launches with "
        f"{mcp_gateway._EXTENSIBLE_MCP_LAUNCH_ARGS}; the image would cache one set of packages "
        "and resolve another at every start"
    )


# fastembed releases and their PyPI upload times. The gateway's uvx env runs
# the newest one published before the cutoff; add a release here when you
# move the cutoff past it.
_FASTEMBED_RELEASES = {
    "0.8.1": _FASTEMBED_0_8_1_PUBLISHED,
    "0.9.0": "2026-10-07T16:38:49Z",
    "0.9.1": "2026-10-24T18:23:45Z",
}
FASTEMBED_BAKE = re.compile(r'uv pip install [^"\n]*"fastembed([^"]*)"')
BAKE_CUTOFF = re.compile(r'uv pip install [^"\n]*--exclude-newer (\S+) "fastembed')


def test_dockerfile_bakes_the_model_with_the_runtime_fastembed() -> None:
    args = mcp_gateway._EXTENSIBLE_MCP_LAUNCH_ARGS
    cutoff = args[args.index("--exclude-newer") + 1]
    runtime = max(
        (v for v, published in _FASTEMBED_RELEASES.items() if published < cutoff),
        key=lambda v: _FASTEMBED_RELEASES[v],
    )
    bakes = FASTEMBED_BAKE.findall(_dockerfile_joined())
    assert bakes == [f"=={runtime}"], (
        f"docker/Dockerfile bakes the tool-search model with fastembed{bakes} but the gateway "
        f"runs fastembed {runtime}; a cache baked by another version may not load offline, and "
        "then the gateway times out at startup with no MCP tools"
    )


def _dockerfile_joined() -> str:
    return DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ")


def test_dockerfile_bakes_with_the_gateway_cutoff() -> None:
    """The bake's other packages (huggingface_hub sets the cache layout) match the gateway's."""
    args = mcp_gateway._EXTENSIBLE_MCP_LAUNCH_ARGS
    cutoff = args[args.index("--exclude-newer") + 1]
    assert BAKE_CUTOFF.findall(_dockerfile_joined()) == [cutoff]


def test_dockerfile_bakes_fastembed_outside_the_system_env() -> None:
    """Installed into /usr/local, fastembed 0.8.1's pillow<13 downgraded uv.lock's pillow."""
    bakes = [
        line
        for line in _dockerfile_joined().splitlines()
        if FASTEMBED_BAKE.search(line)
    ]
    assert bakes and all("--system" not in line for line in bakes), bakes
    assert all("--python /tmp/fastembed-bake/bin/python" in line for line in bakes), bakes


def test_dockerfile_fails_the_build_on_an_old_system_pillow() -> None:
    checks = [
        line
        for line in _dockerfile_joined().splitlines()
        if line.startswith("RUN python -c ") and "PIL.__version__" in line
    ]
    assert len(checks) == 1, checks
    assert "sys.exit(0 if int(v.split('.')[0]) >= 13 else" in checks[0], checks[0]


def test_dockerfile_holds_the_gateway_env_to_the_baked_fastembed() -> None:
    bakes = FASTEMBED_BAKE.findall(_dockerfile_joined())
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert len(bakes) == 1 and f'exact = {{"fastembed": "{bakes[0][2:]}"}}' in text, (
        f"the gateway env check must require exactly the baked fastembed{bakes}"
    )


# The first release of each package with the fix for an advisory against the
# version the gateway's env had (Dependabot triage, Nov 29). The cutoff must
# come after every one, and docker/Dockerfile's floors must name each.
_SECURITY_FIXES = {
    "authlib": ("1.9.1", "2026-10-14T14:17:50Z"),
    "certifi": ("2026.10.18", "2026-10-18T16:21:06Z"),
    "pyjwt": ("2.15.0", "2026-09-23T16:55:59Z"),
    "pillow": ("13.0.0", "2026-10-16T22:15:24Z"),
    "dnspython": ("2.9.2", "2026-11-03T23:56:52Z"),
}


def test_cutoff_admits_every_security_fix() -> None:
    args = mcp_gateway._EXTENSIBLE_MCP_LAUNCH_ARGS
    cutoff = args[args.index("--exclude-newer") + 1]
    early = {name: fix for name, (fix, published) in _SECURITY_FIXES.items() if published >= cutoff}
    assert not early, f"cutoff {cutoff} resolves the gateway's env without these fixes: {early}"


def test_dockerfile_checks_the_gateway_env_floors() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    for name, (fix, _published) in _SECURITY_FIXES.items():
        assert f'"{name}": "{fix}"' in text, f"docker/Dockerfile's gateway env check lacks {name} {fix}"
