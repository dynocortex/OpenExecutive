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

import importlib.util
import re
from pathlib import Path

import pytest

from openexecutive.orchestrator import mcp_gateway

DOCKERFILE = Path(__file__).resolve().parents[4] / "docker" / "Dockerfile"
CHECK_SCRIPT = DOCKERFILE.parent / "check-gateway-env.py"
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


def _check_script():
    spec = importlib.util.spec_from_file_location("check_gateway_env", CHECK_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_dockerfile_runs_the_gateway_env_check() -> None:
    """The whole RUN line, so a `|| true` or a commented-out check fails here."""
    runs = [line.split() for line in _dockerfile_joined().splitlines() if "check-gateway-env.py" in line]
    assert ["RUN", "python", "/tmp/check-gateway-env.py", "/root/.cache/uv", "/opt/gateway-prewarmed",
            "/opt/workspace-mcp", "&&", "rm", "/tmp/check-gateway-env.py"] in runs, runs


def test_dockerfile_pins_uv() -> None:
    """One uv for the pre-warm, the env check and the runtime launch."""
    installs = [line for line in _dockerfile_joined().splitlines() if line.startswith("RUN pip install uv")]
    assert len(installs) == 1 and re.fullmatch(r"RUN pip install uv==\d+\.\d+\.\d+", installs[0].strip()), installs


def test_gateway_env_check_pins_the_dockerfiles_workspace_mcp() -> None:
    pins = re.findall(r'"workspace-mcp==([^"]+)"', _dockerfile_joined())
    assert pins == [_check_script().WORKSPACE_EXACT["workspace-mcp"]]


def test_dockerfile_prewarm_leaves_its_marker_only_on_success() -> None:
    prewarm = [line for line in _dockerfile_joined().splitlines() if line.startswith("RUN (uvx ")]
    assert len(prewarm) == 1, prewarm
    assert prewarm[0].split()[-5:] == ["&&", "touch", "/opt/gateway-prewarmed)", "||", "true"], prewarm[0]


def test_dockerfile_resolves_workspace_mcp_under_the_gateway_cutoff() -> None:
    installs = [line for line in _dockerfile_joined().splitlines() if '"workspace-mcp==' in line]
    assert len(installs) == 1 and f"--exclude-newer {_cutoff()} " in installs[0], installs


def test_gateway_env_check_holds_fastembed_to_the_baked_version() -> None:
    bakes = FASTEMBED_BAKE.findall(_dockerfile_joined())
    assert bakes == [f"=={_check_script().EXACT['fastembed']}"], (
        f"the gateway env check must require exactly the baked fastembed{bakes}"
    )


# The first release of each package with the fix for an advisory against the
# version the gateway's env had at the 2026-09-23 cutoff (Dependabot triage and
# the in-repo review, Nov 29), and, for the packages that env was already past,
# their version at the 2026-11-10 cutoff (security_reviewer, Nov 29). filelock's
# is the first release with the fix for the advisories against 4.2.1-4.2.12
# (Dependabot, Dec 4), which the 2026-11-10 cutoff resolved inside. The cutoff
# must come after every one, and docker/check-gateway-env.py's floors must name
# each.
_SECURITY_FIXES = {
    "anyio": ("4.14.2", "2026-07-12T20:29:05Z"),
    "authlib": ("1.9.1", "2026-10-14T14:17:50Z"),
    "certifi": ("2026.10.18", "2026-10-18T16:21:06Z"),
    "cryptography": ("50.0.0", "2026-07-31T14:23:33Z"),
    "dnspython": ("2.9.2", "2026-11-03T23:56:52Z"),
    "fastmcp": ("4.1.2", "2026-10-20T14:01:33Z"),
    "filelock": ("4.3.0", "2026-11-22T02:15:01Z"),
    "fsspec": ("2026.6.0", "2026-06-16T01:57:26Z"),
    "idna": ("3.15", "2026-05-12T22:45:55Z"),
    "joserfc": ("1.7.6", "2026-10-18T23:12:17Z"),
    "opentelemetry-api": ("1.45.2", "2026-10-29T17:29:06Z"),
    "pillow": ("13.0.0", "2026-10-16T22:15:24Z"),
    "pyjwt": ("2.15.0", "2026-09-23T16:55:59Z"),
    "python-multipart": ("0.0.31", "2026-06-04T08:27:47Z"),
    "starlette": ("1.3.1", "2026-06-12T09:23:10Z"),
    "urllib3": ("2.8.0", "2026-09-15T19:29:34Z"),
}


def _cutoff() -> str:
    args = mcp_gateway._EXTENSIBLE_MCP_LAUNCH_ARGS
    return args[args.index("--exclude-newer") + 1]


def test_cutoff_admits_every_security_fix() -> None:
    cutoff = _cutoff()
    early = {name: fix for name, (fix, published) in _SECURITY_FIXES.items() if published >= cutoff}
    assert not early, f"cutoff {cutoff} resolves the gateway's env without these fixes: {early}"


def test_gateway_env_check_names_every_security_fix() -> None:
    floors = _check_script().FLOORS
    assert floors == {name: fix for name, (fix, _published) in _SECURITY_FIXES.items()}


def _env(cache: Path, versions: dict[str, str], *, gateway: bool = True) -> None:
    site = cache / "archive-v0" / ("gw" if gateway else "other") / "lib" / "python3.11" / "site-packages"
    site.mkdir(parents=True)
    names = {"extensible_mcp": "0.1.0"} if gateway else {}
    for name, version in {**names, **versions}.items():
        (site / f"{name.replace('-', '_')}-{version}.dist-info").mkdir()


def _good() -> dict[str, str]:
    script = _check_script()
    return {**script.FLOORS, **script.EXACT}


def test_gateway_env_check_passes_a_good_env(tmp_path: Path) -> None:
    _env(tmp_path, _good())
    _workspace(tmp_path / "ws", {"workspace-mcp": "2.1.0", "certifi": "2026.10.23", "oauthlib": "4.0.1"})
    assert _check_script().main(["x", str(tmp_path), str(tmp_path / "marker"), str(tmp_path / "ws")]) == 0


def _workspace(venv: Path, versions: dict[str, str]) -> None:
    site = venv / "lib" / "python3.11" / "site-packages"
    site.mkdir(parents=True)
    for name, version in versions.items():
        (site / f"{name.replace('-', '_')}-{version}.dist-info").mkdir()


@pytest.mark.parametrize(
    ("versions", "problem"),
    [
        ({"workspace-mcp": "2.1.0", "certifi": "2026.7.22"}, "workspace-mcp env: certifi 2026.7.22 < 2026.10.18"),
        ({"workspace-mcp": "2.1.0", "oauthlib": "3.3.1"}, "workspace-mcp env: oauthlib 3.3.1 < 4.0.1"),
        ({"workspace-mcp": "2.2.0"}, "workspace-mcp env: workspace-mcp 2.2.0 != 2.1.0"),
        ({"certifi": "2026.10.23"}, "workspace-mcp env: workspace-mcp missing != 2.1.0"),
    ],
)
def test_workspace_env_check(tmp_path: Path, versions: dict[str, str], problem: str) -> None:
    _workspace(tmp_path, versions)
    assert _check_script().workspace_problems(tmp_path)[1] == [problem]


def test_workspace_env_check_fails_without_the_venv(tmp_path: Path) -> None:
    assert _check_script().workspace_problems(tmp_path / "none")[1] == [f"no workspace-mcp venv at {tmp_path / 'none'}"]


def test_gateway_env_check_folds_the_case_of_dist_info_names(tmp_path: Path) -> None:
    versions = {k: v for k, v in _good().items() if k not in ("authlib", "pyjwt")}
    _env(tmp_path, {**versions, "Authlib": "1.6.9", "PyJWT": "2.15.1"})
    assert _check_script().problems(tmp_path)[1] == ["authlib 1.6.9 < 1.9.1"]


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"certifi": "2026.7.22"}, "certifi 2026.7.22 < 2026.10.18"),
        ({"fastmcp": "4.0.5"}, "fastmcp 4.0.5 < 4.1.2"),
        ({"fastembed": "0.9.2"}, "fastembed 0.9.2 != 0.9.1"),
        ({"Authlib": None}, "authlib missing"),
    ],
)
def test_gateway_env_check_fails_an_env_off_its_floors(tmp_path: Path, change, problem) -> None:
    versions = {k.lower(): v for k, v in _good().items()}
    for name, version in change.items():
        versions.pop(name.lower())
        if version is not None:
            versions[name] = version
    _env(tmp_path, versions)
    _lines, bad = _check_script().problems(tmp_path)
    assert bad == [problem]


def test_gateway_env_check_ignores_other_envs(tmp_path: Path) -> None:
    _env(tmp_path, _good())
    _env(tmp_path, {"certifi": "2020.1.1"}, gateway=False)
    assert _check_script().problems(tmp_path)[1] == []


def test_gateway_env_check_reports_a_missing_prewarm(tmp_path: Path) -> None:
    _env(tmp_path, {"certifi": "2020.1.1"}, gateway=False)
    lines, bad = _check_script().problems(tmp_path, tmp_path / "no-marker")
    assert bad == [] and lines == ["gateway env: not pre-warmed; nothing to check"]


def test_gateway_env_check_fails_a_completed_prewarm_it_cannot_find(tmp_path: Path) -> None:
    """uv moved its envs: the pre-warm ran, so finding none must not pass."""
    marker = tmp_path / "gateway-prewarmed"
    marker.touch()
    site = tmp_path / "environments-v2" / "gw" / "lib" / "python3.11" / "site-packages"
    site.mkdir(parents=True)
    (site / "extensible_mcp-0.1.0.dist-info").mkdir()
    (site / "certifi-2026.7.22.dist-info").mkdir()
    assert _check_script().main(["x", str(tmp_path), str(marker)]) == 1
