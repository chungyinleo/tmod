"""Data models and JSON persistence for mod_manager."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any

ALWAYS_ON = "__always_on__"
CONFIG_VERSION = 1


def default_config_path() -> Path:
    """Return the default XDG config file path for mod_manager."""
    xdg_home = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg_home).expanduser() if xdg_home else Path.home() / ".config"
    return base / "mod_manager" / "config.json"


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
class AppState:
    """Persistent application configuration and mod assignment state."""

    mods_store: str = ""
    mods_dir: str = ""
    last_import_path: str = ""
    last_import_author: str = ""
    init_completed: bool = False
    characters: list[str] = field(default_factory=list)
    mods: dict[str, ModEntry] = field(default_factory=dict)
    extractors: dict[str, str] = field(default_factory=dict)
    extractors_checked: bool = False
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "mods_store": self.mods_store,
            "mods_dir": self.mods_dir,
            "last_import_path": self.last_import_path,
            "last_import_author": self.last_import_author,
            "init_completed": self.init_completed,
            "extractors_checked": self.extractors_checked,
            "extractors": dict(sorted(self.extractors.items())),
            "characters": self.known_characters(),
            "mods": {
                mod_id: mod.to_dict()
                for mod_id, mod in sorted(self.mods.items())
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AppState:
        raw_mods = data.get("mods", {})
        mods: dict[str, ModEntry] = {}
        for mod_id, mod_data in raw_mods.items():
            mods[mod_id] = ModEntry.from_dict(mod_data)
        raw_extractors = data.get("extractors", {})
        extractors = (
            {str(k): str(v) for k, v in raw_extractors.items() if v}
            if isinstance(raw_extractors, dict)
            else {}
        )
        return cls(
            version=int(data.get("version", CONFIG_VERSION)),
            mods_store=str(data.get("mods_store", "")),
            mods_dir=str(data.get("mods_dir", "")),
            last_import_path=str(data.get("last_import_path", "")),
            last_import_author=str(data.get("last_import_author", "")),
            init_completed=bool(data.get("init_completed", False)),
            extractors_checked=bool(data.get("extractors_checked", False)),
            extractors=extractors,
            characters=[str(c) for c in data.get("characters", []) if str(c).strip()],
            mods=mods,
        )


def load_state(config_path: Path | None = None) -> AppState | None:
    """Load AppState from JSON file, returning None if it does not exist."""
    path = config_path or default_config_path()
    if not path.exists():
        return None
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    return AppState.from_dict(data)


def save_state(state: AppState, config_path: Path | None = None) -> Path:
    """Atomically write AppState to disk as JSON."""
    path = config_path or default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as fh:
        json.dump(state.to_dict(), fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    tmp_path.replace(path)
    return path
