"""One random secret per install, kept outside ``output_root``, from which per-purpose values derive.

``output_root`` may be synced between machines, so nothing that identifies or salts for one machine
can live there. Each purpose gets its own labelled derivation (``derive``), so one value never
reveals another: ``host_id`` marks which machine wrote a run, and later work packages derive the
salt for hashed foreign link roots and other per-machine keys from the same secret.

``dry-run`` creates the secret (``ensure_install_secret``); read-only callers such as the MCP server
only read it (``read_install_secret``) and must cope with its absence.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sys
from pathlib import Path

from .zotero_local_api_write import APP_NAME

SECRET_FILE_ENV = "ZOTERO_FULLTEXT_INSTALL_SECRET_FILE"
HOST_ID_LABEL = "host_id"


def secret_path() -> Path:
    """Per user and per machine: the local (not roaming) app-data folder, so it never syncs."""
    override = os.environ.get(SECRET_FILE_ENV)
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / APP_NAME / "install-secret"


def read_install_secret() -> bytes | None:
    """The secret, or None when it does not exist yet or cannot be read."""
    try:
        text = secret_path().read_text(encoding="ascii").strip()
        return bytes.fromhex(text) if text else None
    except (OSError, ValueError):
        return None


def ensure_install_secret() -> bytes:
    """Read the secret, creating it first if absent. Raises OSError when it can be neither."""
    existing = read_install_secret()
    if existing is not None:
        return existing
    path = secret_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Written in full to a private temp file, then published under the final name, so no reader
    # ever sees a half-written secret.
    temp = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(secrets.token_bytes(32).hex() + "\n")
    try:
        try:
            # Fails if the name exists: of two first runs racing here, both end with one secret.
            os.link(temp, path)
        except FileExistsError:
            if read_install_secret() is None:
                # Present but empty or not hex (say, left by an older writer): replace it.
                os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    value = read_install_secret()
    if value is None:
        raise OSError(f"install secret at {path} cannot be read back")
    return value


def derive(secret: bytes, label: str) -> str:
    """The value for one purpose; different labels give unrelated values."""
    return hmac.new(secret, label.encode("utf-8"), hashlib.sha256).hexdigest()


def host_id(secret: bytes) -> str:
    """Names this machine in run markers without revealing its host or user name."""
    return derive(secret, HOST_ID_LABEL)[:16]
