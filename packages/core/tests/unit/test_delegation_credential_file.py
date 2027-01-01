"""Act as me's credential files at rest (delegation/credential_file.py):
encrypted with DELEGATION_CREDENTIALS_KEY, migrated from plain files, and no
token readable without the key."""
from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from cryptography.fernet import Fernet

from openexecutive.delegation import credential_file
from openexecutive.delegation import gmail as gm
from openexecutive.delegation import outlook as ol
from openexecutive.delegation.gmail import GmailCredential, credential_path, email_key

EMAIL = "olivia@co.example"
GMAIL_TOKEN = "1//gmail-refresh-token-secret"  # gitleaks:allow
CLIENT_SECRET = "gmail-client-secret-value"  # gitleaks:allow
MS_TOKEN = "M.R3_outlook-refresh-token-secret"  # gitleaks:allow
SECRETS = (GMAIL_TOKEN, CLIENT_SECRET, MS_TOKEN)


@pytest.fixture(autouse=True)
def _no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DELEGATION_CREDENTIALS_KEY", raising=False)
    monkeypatch.delenv("OE_PUBLIC_DEPLOYMENT", raising=False)
    gm._TOKENS.clear()


def _key(monkeypatch: pytest.MonkeyPatch) -> str:
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("DELEGATION_CREDENTIALS_KEY", key)
    return key


def _gmail_payload(email: str = EMAIL) -> dict[str, object]:
    return {
        "email": email,
        "authorized_user": {"refresh_token": GMAIL_TOKEN, "client_id": "cid", "client_secret": CLIENT_SECRET},
    }


def _outlook_payload(email: str = EMAIL) -> dict[str, object]:
    return {
        "provider": "microsoft",
        "email": email,
        "microsoft": {"refresh_token": MS_TOKEN, "client_id": "cid", "tenant": "organizations"},
        "scopes": ["mail.readwrite", "mail.send"],
    }


def _plain(directory: Path, payload: dict[str, object], email: str = EMAIL) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = credential_path(email, directory=directory)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _no_secret_in(path: Path) -> None:
    raw = path.read_bytes()
    for secret in SECRETS:
        assert secret.encode() not in raw
    assert raw.startswith(credential_file.MARK)


# --------------------------------------------------------------------------- #
# No token is readable without the key
# --------------------------------------------------------------------------- #


def test_no_token_is_readable_without_the_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "creds"
    _key(monkeypatch)
    gmail_path = credential_path(EMAIL, directory=directory)
    outlook_path = credential_path("max@co.example", directory=directory)
    directory.mkdir()
    credential_file.write(gmail_path, _gmail_payload())
    credential_file.write(outlook_path, _outlook_payload("max@co.example"))
    # On disk: no token, no client secret, no address, in any file of the folder.
    for path in directory.iterdir():
        raw = path.read_bytes()
        for secret in (*SECRETS, EMAIL, "max@co.example"):
            assert secret.encode() not in raw, path.name
    assert {p.name for p in directory.iterdir()} == {gmail_path.name, outlook_path.name}
    # With the key: both open.
    assert gm.load_credential(EMAIL, directory=directory) is not None
    assert ol.load_credential("max@co.example", directory=directory) is not None
    # Without it, or with another key: neither does, and nothing leaks.
    for env in (None, Fernet.generate_key().decode()):
        if env is None:
            monkeypatch.delenv("DELEGATION_CREDENTIALS_KEY")
        else:
            monkeypatch.setenv("DELEGATION_CREDENTIALS_KEY", env)
        assert credential_file.read(gmail_path) is None
        assert gm.load_credential(EMAIL, directory=directory) is None
        assert ol.load_credential("max@co.example", directory=directory) is None
        assert gm.credential_provider("max@co.example", directory=directory) == "google"


def test_a_failed_read_logs_the_file_name_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Recorded directly: another test may have changed how logging propagates.
    logged: list[str] = []

    def record(msg: str, *args: object, **_: object) -> None:
        logged.append(msg % args)

    monkeypatch.setattr(credential_file.logger, "warning", record)
    monkeypatch.setattr(gm.logger, "warning", record)
    directory = tmp_path / "creds"
    _key(monkeypatch)
    directory.mkdir()
    credential_file.write(credential_path(EMAIL, directory=directory), _gmail_payload())
    monkeypatch.setenv("DELEGATION_CREDENTIALS_KEY", Fernet.generate_key().decode())
    assert gm.load_credential(EMAIL, directory=directory) is None
    text = "\n".join(logged)
    assert email_key(EMAIL) in text
    for secret in (*SECRETS, EMAIL):
        assert secret not in text


def test_a_key_that_isnt_one_opens_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "creds"
    path = _plain(directory, _gmail_payload())
    monkeypatch.setenv("DELEGATION_CREDENTIALS_KEY", "not-a-fernet-key")
    assert credential_file.key_set() is False
    assert credential_file.read(path) is None
    # ...and leaves the file as it was.
    assert GMAIL_TOKEN.encode() in path.read_bytes()


# --------------------------------------------------------------------------- #
# Migration of plain files
# --------------------------------------------------------------------------- #


def test_a_plain_file_is_encrypted_the_first_time_it_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "creds"
    path = _plain(directory, _gmail_payload())
    _key(monkeypatch)
    assert gm.load_credential(EMAIL, directory=directory) == GmailCredential(
        email=EMAIL, refresh_token=GMAIL_TOKEN, client_id="cid", client_secret=CLIENT_SECRET,
        token_uri="https://oauth2.googleapis.com/token",
    )
    _no_secret_in(path)
    if sys.platform != "win32":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # No temporary file is left behind.
    assert [p.name for p in directory.iterdir()] == [path.name]
    # Read again, it opens the same.
    assert gm.load_credential(EMAIL, directory=directory) is not None


def test_the_folder_command_encrypts_every_plain_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.cli import cli

    directory = tmp_path / "creds"
    monkeypatch.setenv("DELEGATION_GOOGLE_CREDENTIALS_DIR", str(directory))
    gmail_path = _plain(directory, _gmail_payload())
    outlook_path = _plain(directory, _outlook_payload("max@co.example"), "max@co.example")
    (directory / "notes.txt").write_text("not a credential")
    runner = CliRunner()

    # No key: nothing changes, and it says so.
    result = runner.invoke(cli, ["delegation-credentials", "--encrypt"])
    assert result.exit_code == 1
    assert GMAIL_TOKEN.encode() in gmail_path.read_bytes()

    _key(monkeypatch)
    result = runner.invoke(cli, ["delegation-credentials"])
    assert result.exit_code == 1 and "0 encrypted, 2 plain" in result.output

    result = runner.invoke(cli, ["delegation-credentials", "--encrypt", "--dry-run"])
    assert result.exit_code == 0 and "would encrypt 2" in result.output
    assert GMAIL_TOKEN.encode() in gmail_path.read_bytes()

    result = runner.invoke(cli, ["delegation-credentials", "--encrypt"])
    assert result.exit_code == 0, result.output
    assert "encrypted 2, already encrypted 0" in result.output
    assert "2 encrypted, 0 plain, 0 can't be opened" in result.output
    _no_secret_in(gmail_path)
    _no_secret_in(outlook_path)
    for secret in (*SECRETS, EMAIL):
        assert secret not in result.output
    assert gm.load_credential(EMAIL, directory=directory) is not None
    assert ol.load_credential("max@co.example", directory=directory) is not None

    # Run again: nothing left to do.
    result = runner.invoke(cli, ["delegation-credentials", "--encrypt"])
    assert result.exit_code == 0 and "encrypted 0, already encrypted 2" in result.output


def test_a_plain_file_is_read_on_a_local_install_without_a_key(tmp_path: Path) -> None:
    directory = tmp_path / "creds"
    path = _plain(directory, _gmail_payload())
    assert gm.load_credential(EMAIL, directory=directory) is not None
    # Left as the connect script wrote it.
    assert GMAIL_TOKEN.encode() in path.read_bytes()


def test_a_public_deployment_refuses_a_plain_file_without_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "creds"
    path = _plain(directory, _gmail_payload())
    monkeypatch.setenv("OE_PUBLIC_DEPLOYMENT", "1")
    assert gm.load_credential(EMAIL, directory=directory) is None
    with pytest.raises(OSError):
        credential_file.write(path, _gmail_payload())
    # With the key it reads, and encrypts in place.
    _key(monkeypatch)
    assert gm.load_credential(EMAIL, directory=directory) is not None
    _no_secret_in(path)


# --------------------------------------------------------------------------- #
# Outlook's rotated token stays encrypted
# --------------------------------------------------------------------------- #


def test_a_rotated_outlook_token_is_written_encrypted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "creds"
    _key(monkeypatch)
    directory.mkdir()
    path = credential_path(EMAIL, directory=directory)
    credential_file.write(path, _outlook_payload())
    new = "M.R3_rotated-token-value"  # gitleaks:allow
    ol._store_rotated(EMAIL, MS_TOKEN, new, directory)
    assert new.encode() not in path.read_bytes()
    _no_secret_in(path)
    cred = ol.load_credential(EMAIL, directory=directory)
    assert cred is not None and cred.refresh_token == new
    # A rotation for a token the file no longer holds changes nothing.
    ol._store_rotated(EMAIL, MS_TOKEN, "M.R3_stale", directory)
    cred = ol.load_credential(EMAIL, directory=directory)
    assert cred is not None and cred.refresh_token == new


# --------------------------------------------------------------------------- #
# What the folder holds
# --------------------------------------------------------------------------- #


def test_folder_state_counts_by_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "creds"
    key = _key(monkeypatch)
    directory.mkdir()
    credential_file.write(credential_path(EMAIL, directory=directory), _gmail_payload())
    _plain(directory, _gmail_payload("max@co.example"), "max@co.example")
    monkeypatch.setenv("DELEGATION_CREDENTIALS_KEY", Fernet.generate_key().decode())
    credential_file.write(credential_path("eve@co.example", directory=directory), _gmail_payload("eve@co.example"))
    monkeypatch.setenv("DELEGATION_CREDENTIALS_KEY", key)
    assert credential_file.folder_state(directory) == credential_file.FolderState(encrypted=1, plain=1, unreadable=1)
    assert credential_file.folder_state(tmp_path / "missing") == credential_file.FolderState()


def test_the_setup_check_reports_the_folder_in_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openexecutive.api import setup_checks

    directory = tmp_path / "creds"
    monkeypatch.setenv("DELEGATION_GOOGLE_CREDENTIALS_DIR", str(directory))
    problem = setup_checks._credential_folder_problem
    assert problem() is None  # no folder
    _plain(directory, _gmail_payload())
    assert problem() is None  # a local install keeps it plain
    monkeypatch.setenv("OE_PUBLIC_DEPLOYMENT", "1")
    found = problem()
    assert found is not None and found.state == "error"
    assert "1 saved mailbox sign-in(s) are stored unencrypted" in found.summary
    _key(monkeypatch)
    found = problem()
    assert found is not None and found.state == "warn" and "--encrypt" in (found.fix or "")
    credential_file.encrypt_folder(directory)
    assert problem() is None
    monkeypatch.setenv("DELEGATION_CREDENTIALS_KEY", Fernet.generate_key().decode())
    found = problem()
    assert found is not None and found.state == "error" and "can't be opened" in found.summary
    for text in (found.summary, found.fix or ""):
        assert EMAIL not in text and GMAIL_TOKEN not in text


def test_encrypt_in_place_leaves_a_file_rewritten_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A rotation lands between the read and the encrypt: the rotated token
    # must not be overwritten with the one just read.
    directory = tmp_path / "creds"
    path = _plain(directory, _outlook_payload())
    _key(monkeypatch)
    rotated = json.dumps(_outlook_payload()).replace(MS_TOKEN, "M.R3_rotated")
    real = credential_file._read_bytes
    calls = {"n": 0}

    def racing(p: Path) -> bytes | None:
        calls["n"] += 1
        if calls["n"] == 2:  # the re-check before writing
            p.write_text(rotated, encoding="utf-8")
        return real(p)

    monkeypatch.setattr(credential_file, "_read_bytes", racing)
    data = credential_file.read(path)
    assert data is not None and data["microsoft"]["refresh_token"] == MS_TOKEN  # type: ignore[index]
    assert path.read_text(encoding="utf-8") == rotated
    monkeypatch.setattr(credential_file, "_read_bytes", real)
    # Its next read encrypts the rotated one.
    cred = ol.load_credential(EMAIL, directory=directory)
    assert cred is not None and cred.refresh_token == "M.R3_rotated"
    assert path.read_bytes().startswith(credential_file.MARK)
