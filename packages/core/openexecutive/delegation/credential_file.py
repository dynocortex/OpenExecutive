"""Act as me's credential files, encrypted at rest.

Each person's file in ``DELEGATION_GOOGLE_CREDENTIALS_DIR`` holds a
long-lived refresh token for their own mailbox (and, for Gmail, the OAuth
client's secret). Anyone who could read the volume, a copy of it or a backup
would have standing access to that mailbox until the person revoked it. So,
with ``DELEGATION_CREDENTIALS_KEY`` set (a Fernet key, kept in the
environment and never on the volume), every file is stored as
``MARK`` followed by a Fernet token (AES-128-CBC with an HMAC-SHA256), and
only this module reads or writes one.

- **A plain file**, as ``scripts/connect-own-gmail.py`` and
  ``connect-own-outlook.py`` write it, is encrypted in place the first time
  the API reads it with the key set, or by ``openexecutive
  delegation-credentials --encrypt`` for the whole folder at once.
- **Without the key**, an encrypted file reads as no credential. A plain file
  is read as before on a local install, but refused on a public deployment
  (``OE_PUBLIC_DEPLOYMENT``), where the key is required: there a plain token
  is never used, so it is never relied on either.
- **A wrong key** or a damaged file reads as no credential, logged by file
  name only (a digest of the address, never the address or the token).

Every write is atomic and 0600 under an unpredictable temporary name, so
nothing planted in the folder can redirect it. ``api.setup_checks`` reports
what the folder holds (``folder_state``), counts only.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MARK = b"oe-delegation-credential-v1:"
# A credential file is small; anything larger isn't one.
MAX_FILE_BYTES = 64 * 1024
# Held around every read-then-write of a file in this process: the
# encrypt-in-place below, and Outlook's rotated token (outlook._store_rotated),
# so neither writes back over what the other just wrote.
LOCK = threading.RLock()


class CredentialKeyError(ValueError):
    """``DELEGATION_CREDENTIALS_KEY`` is set but isn't a Fernet key."""


def _fernet() -> Any | None:
    """The Fernet for ``DELEGATION_CREDENTIALS_KEY``, or None when it is unset.
    Raises CredentialKeyError for a key that isn't one."""
    from cryptography.fernet import Fernet

    from openexecutive.config import get_settings

    raw = (get_settings().delegation_credentials_key or "").strip()
    if not raw:
        return None
    try:
        return Fernet(raw.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        raise CredentialKeyError("DELEGATION_CREDENTIALS_KEY is not a Fernet key") from None


def key_set() -> bool:
    """Whether a usable key is set (an unusable one counts as unset)."""
    try:
        return _fernet() is not None
    except CredentialKeyError:
        return False


def _plain_allowed() -> bool:
    """Whether a plain file may be read: only on an install that isn't public."""
    from openexecutive.utils.deployment import is_public_deployment

    return not is_public_deployment()


def is_encrypted(blob: bytes) -> bool:
    return blob.startswith(MARK)


def _read_bytes(path: Path) -> bytes | None:
    try:
        if not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _write_bytes(path: Path, blob: bytes) -> None:
    """Replace ``path`` with ``blob`` atomically, created 0600 under a fresh,
    unpredictable name in the same folder."""
    # mkstemp creates the file 0600 and exclusively.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _seal(data: dict[str, Any], fernet: Any) -> bytes:
    token: bytes = fernet.encrypt(json.dumps(data, separators=(",", ":")).encode("utf-8"))
    return MARK + token


def read(path: Path) -> dict[str, Any] | None:
    """The credential in ``path`` as a dict, or None: no file, not JSON, an
    encrypted file with no key or the wrong one, or a plain file on a public
    deployment without the key. A plain file read with the key set is
    encrypted in place (a failure to do so is logged, and the file is still
    used this once)."""
    from cryptography.fernet import InvalidToken

    blob = _read_bytes(path)
    if blob is None:
        return None
    try:
        fernet = _fernet()
    except CredentialKeyError:
        logger.warning("delegation: DELEGATION_CREDENTIALS_KEY is not a usable key; credential %s unread", path.name)
        return None
    if is_encrypted(blob):
        if fernet is None:
            logger.warning("delegation: credential %s is encrypted and no key is set", path.name)
            return None
        try:
            data = json.loads(fernet.decrypt(blob[len(MARK):]).decode("utf-8"))
        except (InvalidToken, ValueError, UnicodeDecodeError):
            logger.warning("delegation: credential %s can't be opened with this key", path.name)
            return None
        return data if isinstance(data, dict) else None
    if fernet is None and not _plain_allowed():
        logger.warning("delegation: credential %s is unencrypted; set DELEGATION_CREDENTIALS_KEY", path.name)
        return None
    try:
        data = json.loads(blob.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if fernet is not None:
        _encrypt_if_unchanged(path, blob, data, fernet)
    return data


def _encrypt_if_unchanged(path: Path, blob: bytes, data: dict[str, Any], fernet: Any) -> None:
    """Encrypt ``path`` in place, but only while it still holds ``blob``:
    a file rewritten meanwhile (a rotated token, a reconnect, the CLI) is
    left for its next read."""
    with LOCK:
        try:
            if _read_bytes(path) != blob:
                return
            _write_bytes(path, _seal(data, fernet))
        except OSError:
            logger.warning("delegation: couldn't encrypt credential %s in place", path.name, exc_info=True)


def write(path: Path, data: dict[str, Any]) -> None:
    """Store ``data`` in ``path``: encrypted with the key set; plain only on
    an install that isn't public. Raises OSError when it may not be written."""
    fernet = _fernet()
    if fernet is None:
        if not _plain_allowed():
            raise OSError("DELEGATION_CREDENTIALS_KEY is required to store a credential")
        _write_bytes(path, json.dumps(data, indent=2).encode("utf-8"))
        return
    _write_bytes(path, _seal(data, fernet))


@dataclass(frozen=True)
class FolderState:
    """What the credential folder holds, counts only."""

    encrypted: int = 0
    plain: int = 0
    unreadable: int = 0  # encrypted, and this key (or no key) can't open it


def folder_state(directory: Path) -> FolderState:
    """Counts of the folder's credential files (``*.json``) by state."""
    from cryptography.fernet import InvalidToken

    try:
        fernet = _fernet()
    except CredentialKeyError:
        fernet = None
    encrypted = plain = unreadable = 0
    try:
        files = sorted(p for p in directory.glob("*.json") if p.is_file())
    except OSError:
        return FolderState()
    for path in files:
        blob = _read_bytes(path)
        if blob is None:
            continue
        if not is_encrypted(blob):
            plain += 1
            continue
        if fernet is None:
            unreadable += 1
            continue
        try:
            fernet.decrypt(blob[len(MARK):])
        except InvalidToken:
            unreadable += 1
            continue
        encrypted += 1
    return FolderState(encrypted=encrypted, plain=plain, unreadable=unreadable)


def encrypt_folder(directory: Path, *, dry_run: bool = False) -> dict[str, int]:
    """Encrypt every plain credential file in ``directory`` in place. Counts
    only: ``encrypted`` (done now, or would be on a dry run), ``already``,
    ``skipped`` (not JSON, too large or unreadable). Raises CredentialKeyError
    when no usable key is set."""
    fernet = _fernet()
    if fernet is None:
        raise CredentialKeyError("DELEGATION_CREDENTIALS_KEY is not set")
    counts = {"encrypted": 0, "already": 0, "skipped": 0}
    for path in sorted(p for p in directory.glob("*.json") if p.is_file()):
        blob = _read_bytes(path)
        if blob is None:
            counts["skipped"] += 1
            continue
        if is_encrypted(blob):
            counts["already"] += 1
            continue
        try:
            data = json.loads(blob.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            counts["skipped"] += 1
            continue
        if not isinstance(data, dict):
            counts["skipped"] += 1
            continue
        if not dry_run:
            with LOCK:
                if _read_bytes(path) != blob:
                    counts["skipped"] += 1
                    continue
                _write_bytes(path, _seal(data, fernet))
        counts["encrypted"] += 1
    return counts
