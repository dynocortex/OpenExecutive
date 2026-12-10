"""`make dev`'s binds and flags, from the recipe itself.

The recipe runs in a copy of the Makefile with stand-ins for `node` (which
answers scripts/devMode.mjs with the mode under test), `uv` and `npm` (which
record how they were started). Nothing real starts.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[4]

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("make") is None or shutil.which("sh") is None,
    reason="needs make and a POSIX shell",
)

_NODE = """#!/bin/sh
case "$*" in
  *devMode.mjs*) printf '%s' "$FAKE_MODE" ;;
  *randomBytes*) printf 'throwaway' ;;
esac
"""

# The API starts in the background, so the web app's stand-in waits for its
# line before it records its own and returns.
_RECORD = """#!/bin/sh
echo "{name} $* | local=$OE_LOCAL_LOGIN fixtures=$OE_FIXTURES_ENABLED" >> "$FAKE_LOG"
if [ {name} = npm ]; then
  i=0
  while ! grep -q '^uv ' "$FAKE_LOG" && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
fi
"""


def _run(tmp_path: Path, mode: str, *, env: dict[str, str] | None = None,
         dotenv: str = "", args: tuple[str, ...] = ()) -> tuple[str, str, str]:
    """Runs `make dev` with devMode answering ``mode``; returns the API's
    start line, the web app's, and what the recipe printed."""
    work = tmp_path / "repo"
    (work / "packages" / "core").mkdir(parents=True)
    (work / "packages" / "ui" / "node_modules").mkdir(parents=True)
    shutil.copy(_REPO / "Makefile", work / "Makefile")
    if dotenv:
        (work / ".env").write_text(dotenv, encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("node", _NODE), ("uv", _RECORD.format(name="uv")),
                       ("npm", _RECORD.format(name="npm"))):
        script = bin_dir / name
        script.write_text(body, encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "started.log"
    clean = {k: v for k, v in os.environ.items()
             if k not in {"OE_DEV_HOST", "OE_FIXTURES_ENABLED", "OE_LOCAL_LOGIN",
                          "MAKEFLAGS", "MFLAGS", "MAKELEVEL"}}
    run_env = {**clean, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
               "FAKE_MODE": mode, "FAKE_LOG": str(log), **(env or {})}
    out = subprocess.run(["make", "-s", "dev", *args], cwd=work, env=run_env,
                         capture_output=True, text=True, timeout=60, check=True)
    lines = log.read_text(encoding="utf-8").splitlines()
    api = next(line for line in lines if line.startswith("uv "))
    ui = next(line for line in lines if line.startswith("npm "))
    return api, ui, out.stdout


def test_sign_in_listens_on_loopback_without_fixtures(tmp_path: Path) -> None:
    api, ui, _ = _run(tmp_path, "sign-in")
    assert "--host 127.0.0.1 --port 8000" in api
    assert "run dev -- -H 127.0.0.1 |" in ui
    assert "local= fixtures=" in api and "local= fixtures=" in ui


def test_oe_dev_host_widens_the_web_app_alone(tmp_path: Path) -> None:
    api, ui, printed = _run(tmp_path, "sign-in", env={"OE_DEV_HOST": "0.0.0.0"})
    assert "run dev -- -H 0.0.0.0 |" in ui
    assert "--host 127.0.0.1" in api
    assert "other machines on your network can reach it" in printed


def test_oe_dev_host_from_dotenv(tmp_path: Path) -> None:
    _, ui, _ = _run(tmp_path, "sign-in", dotenv="OE_DEV_HOST=0.0.0.0\n")
    assert "run dev -- -H 0.0.0.0 |" in ui


@pytest.mark.parametrize("mode", ["local-login", "local-login-no-secret"])
def test_local_login_stays_on_loopback_whatever_oe_dev_host_says(
    tmp_path: Path, mode: str
) -> None:
    api, ui, printed = _run(tmp_path, mode, env={"OE_DEV_HOST": "0.0.0.0"})
    assert "run dev -- -H 127.0.0.1 |" in ui
    assert "--host 127.0.0.1" in api
    assert "local=1" in api and "local=1" in ui
    assert "OE_DEV_HOST=0.0.0.0 is ignored" in printed


def test_local_login_flag_is_never_inherited(tmp_path: Path) -> None:
    api, ui, _ = _run(tmp_path, "sign-in", env={"OE_LOCAL_LOGIN": "1"})
    assert "local= " in api and "local= " in ui


@pytest.mark.parametrize(
    "how",
    [
        {"args": ("OE_FIXTURES_ENABLED=1",)},
        {"dotenv": "OE_FIXTURES_ENABLED=1\n"},
        {"env": {"OE_FIXTURES_ENABLED": "1"}},
    ],
    ids=["make-variable", "dotenv", "shell"],
)
def test_fixtures_only_when_asked(tmp_path: Path, how: dict) -> None:
    api, _, _ = _run(tmp_path, "sign-in", **how)
    assert "fixtures=1" in api


# A .env copied from an older .env.example holds a blank line for it; what the
# command line or the shell gives still wins.
@pytest.mark.parametrize(
    "how",
    [{"args": ("OE_FIXTURES_ENABLED=1",)}, {"env": {"OE_FIXTURES_ENABLED": "1"}}],
    ids=["make-variable", "shell"],
)
def test_fixtures_asked_for_win_over_a_blank_dotenv_line(tmp_path: Path, how: dict) -> None:
    api, _, _ = _run(tmp_path, "sign-in", dotenv="OE_FIXTURES_ENABLED=\n", **how)
    assert "fixtures=1" in api


def test_oe_dev_host_from_the_shell_wins_over_dotenv(tmp_path: Path) -> None:
    _, ui, _ = _run(tmp_path, "sign-in", dotenv="OE_DEV_HOST=127.0.0.1\n",
                    env={"OE_DEV_HOST": "0.0.0.0"})
    assert "run dev -- -H 0.0.0.0 |" in ui


def test_the_shipped_env_example(tmp_path: Path) -> None:
    """`cp .env.example .env` then `make dev`: loopback, no fixtures, and the
    documented `make dev OE_FIXTURES_ENABLED=1` turns them on."""
    example = (_REPO / ".env.example").read_text(encoding="utf-8")
    api, ui, _ = _run(tmp_path / "plain", "sign-in", dotenv=example)
    assert "--host 127.0.0.1" in api and "run dev -- -H 127.0.0.1 |" in ui
    assert api.endswith("fixtures=")
    api, _, _ = _run(tmp_path / "asked", "sign-in", dotenv=example,
                     args=("OE_FIXTURES_ENABLED=1",))
    assert "fixtures=1" in api
