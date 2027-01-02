"""The Discord bot reads and writes JSON with Python's own module.

discord.py picks orjson whenever it is installed, so ``create_discord_bot``
replaces two private functions of ``discord.utils``. These tests fail when a
discord.py release moves them, or reaches its JSON another way.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import discord.gateway
import discord.http
import orjson
import pytest

from openexecutive.config import get_settings
from openexecutive.integrations import discord_bot


@pytest.fixture
def orjson_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """discord.py as it is right after import with orjson installed; its own
    functions are put back afterwards."""
    monkeypatch.setattr(discord.utils, "_to_json", lambda obj: orjson.dumps(obj).decode())
    monkeypatch.setattr(discord.utils, "_from_json", orjson.loads)


@pytest.fixture
def bot_created(orjson_first: None, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings().model_copy(update={"discord_bot_token": "tok"})
    monkeypatch.setattr("openexecutive.config.get_settings", lambda: settings)
    discord_bot.create_discord_bot()


def _response(text: str) -> Any:
    async def read(encoding: str) -> str:
        return text

    return SimpleNamespace(text=read, headers={"content-type": "application/json"})


async def _sent(data: Any) -> str:
    """What discord.py's gateway puts on the wire for ``data``."""
    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)

    await discord.gateway.DiscordWebSocket.send_as_json(SimpleNamespace(send=send), data)  # type: ignore[arg-type]
    return sent[0]


# The two modules differ on both of these: orjson writes "\u00e9" as it is and
# refuses NaN, Python's json escapes the first and reads the second.
async def test_the_orjson_state_is_told_apart(orjson_first: None) -> None:
    assert await _sent({"a": "\u00e9"}) == '{"a":"\u00e9"}'
    with pytest.raises(orjson.JSONDecodeError):
        await discord.http.json_or_text(_response('{"a": NaN}'))


async def test_the_bot_writes_with_pythons_json(bot_created: None) -> None:
    assert await _sent({"a": "\u00e9", "b": [[1]]}) == '{"a":"\\u00e9","b":[[1]]}'


async def test_the_bot_reads_with_pythons_json(bot_created: None) -> None:
    read = await discord.http.json_or_text(_response('{"a": NaN}'))
    assert isinstance(read, dict) and read["a"] != read["a"]
    assert discord.utils._from_json is json.loads


def test_discord_py_reaches_its_json_only_through_utils() -> None:
    root = Path(discord.__file__).parent
    uses = 0
    for path in root.rglob("*.py"):
        if path == root / "utils.py":
            continue
        source = path.read_text(encoding="utf-8")
        name = path.relative_to(root).as_posix()
        assert "orjson" not in source, f"discord/{name} uses orjson itself"
        for match in re.finditer(r"(\S*)\b_(?:to|from)_json\b(\(?)", source):
            uses += 1
            # Called on utils there and then: a name kept for later would
            # still be the function from before the replacement.
            called = match.group(1).endswith("utils.") and match.group(2) == "("
            assert called, f"discord/{name} keeps {match.group()} instead of calling it on utils"
    assert uses > 0


def test_a_release_without_those_functions_is_logged(
    orjson_first: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Not caplog: once the app's logging is set up, its logger doesn't propagate.
    warnings: list[str] = []
    monkeypatch.setattr(discord_bot.logger, "warning", warnings.append)
    monkeypatch.delattr(discord.utils, "_to_json")
    discord_bot._use_standard_json()
    assert len(warnings) == 1 and "no JSON functions to replace" in warnings[0]
    assert not hasattr(discord.utils, "_to_json")
