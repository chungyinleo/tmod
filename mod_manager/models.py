"""Data models and JSON persistence for mod_manager."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any

ALWAYS_ON = "__always_on__"
CONFIG_VERSION = 1
GAME_DATA_FILENAME = "mods_data.json"


def default_config_dir() -> Path:
    """Return the base XDG config directory for mod_manager."""
    xdg_home = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_home).expanduser() if xdg_home else Path.home() / ".config"
    return base / "mod_manager"


def default_config_path() -> Path:
    """Return the common config.json path for mod_manager."""
    return default_config_dir() / "config.json"


def common_config_path(config_dir: Path | None = None) -> Path:
    """Return path to config.json storing shared settings and managed games."""
    return (config_dir or default_config_dir()) / "config.json"


def game_data_path(mods_store: str | Path) -> Path:
    """Return path to mods_data.json inside a game's mods_store directory."""
    return Path(mods_store).expanduser().resolve() / GAME_DATA_FILENAME


def game_backups_dir(config_dir: Path | None = None) -> Path:
    """Return directory storing backups of existing game mods_data.json files."""
    return (config_dir or default_config_dir()) / "game_backups"


def validate_game_name(name: str) -> str:
    """Validate and return a clean game name suitable for <game>.json."""
    cleaned = name.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or cleaned.startswith(".")
        or re.search(r'[\\/:*?"<>|\x00]', cleaned)
    ):
        raise ValueError(
            "Game name cannot be empty, start with '.', or contain path/special characters."
        )
    return cleaned


def make_mod_id(author: str, name: str) -> str:
    """Return canonical mod identifier from author and mod directory name."""
    return f"{author}/{name}"


def symlink_name_for_mod(author: str, name: str) -> str:
    """Return the flat symlink name used in the mod loader's Mods directory."""
    return f"{author}__{name}"


@dataclass
class ModSource:
    """Remote origin metadata for mods downloaded from a supported site."""

    provider: str
    url: str
    mod_id: int
    file_id: int
    file_name: str
    file_ts: int
    mod_ts: int
    md5: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "url": self.url,
            "mod_id": self.mod_id,
            "file_id": self.file_id,
            "file_name": self.file_name,
            "file_ts": self.file_ts,
            "mod_ts": self.mod_ts,
            "md5": self.md5,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ModSource:
        return cls(
            provider=str(data.get("provider", "gamebanana")),
            url=str(data["url"]),
            mod_id=int(data["mod_id"]),
            file_id=int(data["file_id"]),
            file_name=str(data.get("file_name", "")),
            file_ts=int(data.get("file_ts", 0)),
            mod_ts=int(data.get("mod_ts", 0)),
            md5=str(data.get("md5", "")),
        )


@dataclass
class ModEntry:
    """Represents a single mod stored under mods_store/<author>/<name>."""

    author: str
    name: str
    category: str | None = None  # None = unassigned, ALWAYS_ON, or character name
    enabled: bool = False
    source: ModSource | None = None

    @property
    def mod_id(self) -> str:
        return make_mod_id(self.author, self.name)

    @property
    def symlink_name(self) -> str:
        return symlink_name_for_mod(self.author, self.name)

    @property
    def is_always_on(self) -> bool:
        return self.category == ALWAYS_ON

    @property
    def is_unassigned(self) -> bool:
        return self.category is None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "author": self.author,
            "name": self.name,
            "category": self.category,
            "enabled": self.enabled,
        }
        if self.source is not None:
            data["source"] = self.source.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ModEntry:
        raw_source = data.get("source")
        return cls(
            author=str(data["author"]),
            name=str(data["name"]),
            category=data.get("category"),
            enabled=bool(data.get("enabled", False)),
            source=ModSource.from_dict(raw_source) if isinstance(raw_source, dict) else None,
        )


@dataclass
class CommonConfig:
    """Shared application settings and managed game store paths (stored in config.json)."""

    games: dict[str, str] = field(default_factory=dict)
    last_game: str = ""
    last_import_path: str = ""
    last_import_author: str = ""
    extractors: dict[str, str] = field(default_factory=dict)
    extractors_checked: bool = False
    version: int = CONFIG_VERSION

    def managed_games(self) -> list[str]:
        return list(self.games.keys())

    def has_managed_game(self, name: str) -> bool:
        needle = name.strip().casefold()
        return any(g.casefold() == needle for g in self.games)

    def canonical_game_name(self, name: str) -> str | None:
        needle = name.strip().casefold()
        for g in self.games:
            if g.casefold() == needle:
                return g
        return None

    def store_for_game(self, name: str) -> str | None:
        canon = self.canonical_game_name(name)
        return self.games.get(canon) if canon else None

    def game_for_store(self, store_path: str | Path, exclude_game: str = "") -> str | None:
        resolved = Path(store_path).expanduser().resolve()
        for gname, raw_store in self.games.items():
            if exclude_game and gname.casefold() == exclude_game.casefold():
                continue
            if not raw_store:
                continue
            try:
                if Path(raw_store).expanduser().resolve() == resolved:
                    return gname
            except OSError:
                continue
        return None

    def register_game(self, name: str, mods_store: str) -> str:
        cleaned = validate_game_name(name)
        canon = self.canonical_game_name(cleaned) or cleaned
        resolved_store = str(Path(mods_store).expanduser().resolve()) if mods_store else ""
        self.games[canon] = resolved_store
        self.last_game = canon
        return canon

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "games": dict(self.games),
            "last_game": self.last_game,
            "last_import_path": self.last_import_path,
            "last_import_author": self.last_import_author,
            "extractors_checked": self.extractors_checked,
            "extractors": dict(sorted(self.extractors.items())),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CommonConfig:
        raw_extractors = data.get("extractors", {})
        extractors = (
            {str(k): str(v) for k, v in raw_extractors.items() if v}
            if isinstance(raw_extractors, dict)
            else {}
        )
        raw_games = data.get("games", {})
        games: dict[str, str] = {}
        if isinstance(raw_games, dict):
            for gname, spath in raw_games.items():
                key = str(gname).strip()
                if key:
                    games[key] = str(spath)
        return cls(
            version=int(data.get("version", CONFIG_VERSION)),
            games=games,
            last_game=str(data.get("last_game", "")),
            last_import_path=str(data.get("last_import_path", "")),
            last_import_author=str(data.get("last_import_author", "")),
            extractors_checked=bool(data.get("extractors_checked", False)),
            extractors=extractors,
        )


@dataclass
class AppState:
    """Per-game mod configuration and assignment state (stored in <mods_store>/mods_data.json)."""

    mods_store: str = ""
    mods_dir: str = ""
    init_completed: bool = False
    characters: list[str] = field(default_factory=list)
    mods: dict[str, ModEntry] = field(default_factory=dict)
    version: int = CONFIG_VERSION

    @property
    def has_valid_paths(self) -> bool:
        if not self.mods_store or not self.mods_dir:
            return False
        store_path = Path(self.mods_store).expanduser()
        mods_path = Path(self.mods_dir).expanduser()
        return store_path.is_dir() and mods_path.is_dir()

    @property
    def store_path(self) -> Path:
        return Path(self.mods_store).expanduser().resolve()

    @property
    def loader_mods_path(self) -> Path:
        return Path(self.mods_dir).expanduser().resolve()

    def known_characters(self) -> list[str]:
        """Return sorted unique list of all known character names."""
        chars = set(self.characters)
        for mod in self.mods.values():
            if mod.category and mod.category != ALWAYS_ON:
                chars.add(mod.category)
        return sorted(chars, key=str.casefold)

    def add_character(self, name: str) -> str:
        """Register a character name (reusing existing case-insensitive match if any)."""
        cleaned = name.strip()
        if not cleaned:
            raise ValueError("Character name cannot be empty.")
        for existing in self.known_characters():
            if existing.casefold() == cleaned.casefold():
                if existing not in self.characters:
                    self.characters.append(existing)
                return existing
        self.characters.append(cleaned)
        return cleaned

    def to_dict(self, include_store: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": self.version,
            "mods_dir": self.mods_dir,
            "init_completed": self.init_completed,
            "characters": self.known_characters(),
            "mods": {
                mod_id: mod.to_dict()
                for mod_id, mod in sorted(self.mods.items())
            },
        }
        if include_store:
            payload["mods_store"] = self.mods_store
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any], mods_store: str = "") -> AppState:
        raw_mods = data.get("mods", {})
        if not isinstance(raw_mods, dict):
            raise ValueError("Invalid 'mods' mapping in game config.")
        mods: dict[str, ModEntry] = {}
        for mod_id, mod_data in raw_mods.items():
            mods[str(mod_id)] = ModEntry.from_dict(mod_data)
        resolved_store = mods_store or str(data.get("mods_store", ""))
        return cls(
            version=int(data.get("version", CONFIG_VERSION)),
            mods_store=resolved_store,
            mods_dir=str(data.get("mods_dir", "")),
            init_completed=bool(data.get("init_completed", False)),
            characters=[str(c) for c in data.get("characters", []) if str(c).strip()],
            mods=mods,
        )


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    tmp_path.replace(path)
    return path


def is_legacy_config_file(path: Path) -> bool:
    """Return True if path is a legacy single-game config.json without a 'games' dict."""
    if not path.is_file():
        return False
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return False
        return "games" not in data and (
            "mods_store" in data or "mods" in data or "mods_dir" in data
        )
    except (OSError, json.JSONDecodeError):
        return False


def load_common_config(config_dir: Path | None = None) -> CommonConfig | None:
    """Load CommonConfig from config.json, returning None if missing or legacy single-game."""
    path = common_config_path(config_dir)
    if not path.exists() or is_legacy_config_file(path):
        return None
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Invalid common config format in {path}")
    return CommonConfig.from_dict(data)


def save_common_config(common: CommonConfig, config_dir: Path | None = None) -> Path:
    """Atomically write CommonConfig to config.json."""
    return _atomic_write_json(common_config_path(config_dir), common.to_dict())


def load_state(config_path: Path | None = None, mods_store: str = "") -> AppState | None:
    """Load AppState from JSON file, returning None if it does not exist."""
    path = config_path or default_config_path()
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Invalid game config format in {path}")
    return AppState.from_dict(data, mods_store=mods_store)


def save_state(
    state: AppState,
    config_path: Path | None = None,
    include_store: bool = False,
) -> Path:
    """Atomically write AppState to disk as JSON."""
    path = config_path or default_config_path()
    return _atomic_write_json(path, state.to_dict(include_store=include_store))


def is_valid_game_json(path: Path) -> bool:
    """Return True if path exists and parses as a valid game mods_data.json."""
    if not path.is_file():
        return False
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return False
        if "mods" not in data and "mods_dir" not in data:
            return False
        AppState.from_dict(data)
        return True
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return False


def backup_game_json(
    game_name: str,
    src_path: Path,
    config_dir: Path | None = None,
) -> Path:
    """Create a timestamped backup copy of <mods_store>/mods_data.json in game_backups/<game>/."""
    if not src_path.is_file():
        raise FileNotFoundError(f"Game config does not exist: {src_path}")
    bdir = game_backups_dir(config_dir) / game_name
    bdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = bdir / f"{GAME_DATA_FILENAME}.{stamp}"
    counter = 1
    while dest.exists():
        dest = bdir / f"{GAME_DATA_FILENAME}.{stamp}_{counter}"
        counter += 1
    shutil.copy2(src_path, dest)
    return dest


def migrate_legacy_config(
    legacy_path: Path,
    game_name: str,
    config_dir: Path | None = None,
) -> tuple[CommonConfig, AppState, Path | None]:
    """Split legacy config.json into common config.json + <mods_store>/mods_data.json.

    Backs up legacy config.json to config.json.migrated before rewriting config.json.
    """
    clean_name = validate_game_name(game_name)
    with legacy_path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid legacy config in {legacy_path}")

    raw_store = str(raw.get("mods_store", "")).strip()
    store_expanded = Path(raw_store).expanduser() if raw_store else None
    resolved_store = str(store_expanded.resolve()) if (store_expanded and store_expanded.is_dir()) else raw_store

    backup_legacy = legacy_path.with_name(f"{legacy_path.name}.migrated")
    counter = 1
    while backup_legacy.exists():
        backup_legacy = legacy_path.with_name(f"{legacy_path.name}.migrated.{counter}")
        counter += 1
    shutil.copy2(legacy_path, backup_legacy)

    common = CommonConfig.from_dict(raw)
    common.register_game(clean_name, resolved_store)
    state = AppState.from_dict(raw, mods_store=resolved_store)

    save_common_config(common, config_dir)
    game_path: Path | None = None
    if store_expanded and store_expanded.is_dir():
        game_path = save_state(state, game_data_path(resolved_store), include_store=False)
    return common, state, game_path
