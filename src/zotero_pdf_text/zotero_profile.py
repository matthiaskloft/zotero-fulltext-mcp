"""Find Zotero's data directory from its profile files and build a project config from it.

Zotero's profile folder is only ever read.
"""

from __future__ import annotations

import configparser
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

_PREF_LINE = re.compile(
    r'^[ \t]*user_pref\([ \t]*"(extensions\.zotero\.(?:useDataDir|dataDir|baseAttachmentPath))"[ \t]*,(.*)$',
    re.MULTILINE,
)
_PREF_VALUE = re.compile(r'[ \t]*(?:"((?:[^"\\]|\\.)*)"|(true|false))[ \t]*\)[ \t]*;')
_ESCAPE = re.compile(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)")


@dataclass(frozen=True)
class Folder:
    """A folder that was considered as Zotero's data directory."""

    path: Path
    has_database: bool


@dataclass(frozen=True)
class Profile:
    """What one Zotero profile says: its data directory and linked attachment base directory."""

    data_directory: Path | None
    base_attachment_path: Path | None


@dataclass(frozen=True)
class Detection:
    looked_at: tuple[Folder, ...]
    data_directories: tuple[Path, ...]  # the usable folders, each once however it is written
    profiles: tuple[Profile, ...]
    problems: tuple[str, ...]  # profile files that could not be read or understood


def detect_zotero() -> Detection:
    """Find the data directories that hold ``zotero.sqlite``, as Zotero's profiles name them.

    A profile with a custom data directory counts only that folder; any other profile, and a
    machine without a profile, means ``~/Zotero``. Unreadable profile files are reported in
    ``problems`` and never raise.
    """
    default = Path.home() / "Zotero"
    problems: list[str] = []
    profiles: list[Profile] = []
    looked_at: dict[str, Folder] = {}
    found_profile = False

    def look_at(path: Path) -> None:
        looked_at.setdefault(os.path.normcase(os.path.abspath(path)), Folder(path, _has_database(path)))

    for folder in _profile_roots():
        for profile_dir in _profile_directories(folder, problems):
            found_profile = True
            prefs = _read_prefs(profile_dir / "prefs.js", problems)
            if prefs is None:
                continue
            if prefs.get("extensions.zotero.useDataDir") == "true":
                custom = prefs.get("extensions.zotero.dataDir", "")
                data_directory = Path(custom) if os.path.isabs(custom) else None
                if data_directory is None:
                    problems.append(f"{profile_dir}: uses a custom data directory but names no absolute folder")
            else:
                data_directory = default
            base = prefs.get("extensions.zotero.baseAttachmentPath", "")
            profiles.append(Profile(data_directory, Path(base) if os.path.isabs(base) else None))
            if data_directory is not None:
                look_at(data_directory)
    # A profile that could not be read may name another folder, so ~/Zotero is not assumed then.
    if not found_profile and not problems:
        look_at(default)

    usable: list[Path] = []
    for candidate in looked_at.values():
        if candidate.has_database and not any(_same_folder(candidate.path, other) for other in usable):
            usable.append(candidate.path)
    return Detection(tuple(looked_at.values()), tuple(usable), tuple(profiles), tuple(problems))


def linked_folder(detection: Detection, data_directory: Path) -> tuple[Path | None, str | None]:
    """The linked attachment base directory for ``data_directory``, or why none is configured."""
    users = [
        profile for profile in detection.profiles
        if profile.data_directory is not None and _same_folder(profile.data_directory, data_directory)
    ]
    if not users:
        return None, "no Zotero profile uses this data directory"
    folders: list[Path] = []
    for profile in users:
        base = profile.base_attachment_path
        if base is not None and os.path.isdir(base) and not any(_same_folder(base, other) for other in folders):
            folders.append(base)
    if len(folders) > 1:
        return None, "the Zotero profiles name different linked attachment folders"
    if not folders:
        return None, "Zotero names no existing linked attachment base directory"
    return folders[0], None


def build_config(workspace: Path, data_directory: Path, linked_attachments: Path | None) -> dict[str, str]:
    """The config for a workspace; all arguments are absolute paths."""
    config = {"zotero_root": str(workspace), "zotero_data_directory": str(data_directory)}
    if linked_attachments is not None:
        config["linked_attachments"] = str(linked_attachments)
    config["output_root"] = str(workspace / "converted_text")
    return config


def write_new_config(path: Path, config: dict[str, str]) -> None:
    """Write ``config`` to ``path``, creating its folder, without ever replacing a file.

    Raises FileExistsError if ``path`` exists, and OSError or ValueError if it cannot be written.
    The file appears complete or not at all.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".config-", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
        try:
            os.link(temporary, path)
        except FileExistsError:
            raise
        except OSError:  # a filesystem without hard links
            if path.exists():
                raise FileExistsError(str(path)) from None
            os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _profile_roots() -> list[Path]:
    # All three systems' folders are looked at: only the running system's one exists.
    home = Path.home()
    roots = [home / "Library" / "Application Support" / "Zotero", home / ".zotero" / "zotero"]
    appdata = os.environ.get("APPDATA")
    if appdata:
        roots.insert(0, Path(appdata) / "Zotero" / "Zotero")
    return roots


def _profile_directories(root: Path, problems: list[str]) -> list[Path]:
    ini = root / "profiles.ini"
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        if not ini.is_file():
            return []
        parser.read_string(ini.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, configparser.Error) as exc:
        problems.append(f"{ini}: could not be read ({type(exc).__name__})")
        return []
    directories = []
    for name in parser.sections():
        if not re.fullmatch(r"Profile[0-9]+", name):
            continue
        section = parser[name]
        path = section.get("Path")
        if not path:
            problems.append(f"{ini}: [{name}] has no Path")
            continue
        directories.append(root / path if section.get("IsRelative", "1") == "1" else Path(path))
    return directories


def _read_prefs(path: Path, problems: list[str]) -> dict[str, str] | None:
    """The three preferences this module needs; None if the file cannot be understood."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}  # a profile that has never been started uses Zotero's defaults
    except (OSError, UnicodeError) as exc:
        problems.append(f"{path}: could not be read ({type(exc).__name__})")
        return None
    prefs: dict[str, str] = {}
    for key, rest in _PREF_LINE.findall(text):
        value = _PREF_VALUE.match(rest)
        if value is None:
            problems.append(f"{path}: the value of {key} could not be understood")
            return None
        prefs[key] = value[2] if value[1] is None else _unescape(value[1])
    return prefs


def _unescape(value: str) -> str:
    def character(match: re.Match[str]) -> str:
        code = match[1]
        if len(code) > 1:
            return chr(int(code[1:], 16))
        return {"n": "\n", "r": "\r", "t": "\t"}.get(code, code)

    # The round trip joins a surrogate pair written as two \\u escapes.
    return _ESCAPE.sub(character, value).encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _has_database(folder: Path) -> bool:
    try:
        return (folder / "zotero.sqlite").is_file()
    except (OSError, ValueError):
        return False


def _same_folder(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(first)) == os.path.normcase(os.path.abspath(second))
