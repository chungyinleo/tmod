"""Core mod discovery, assignment, exclusivity, and symlink management."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Literal

from .archive import (
    ArchiveError,
    detect_extractors,
    extract_archive_to_dir,
    is_supported_archive,
    stage_folder_to_dir,
)
from .models import ALWAYS_ON, AppState, CommonConfig, ModEntry, ModSource, make_mod_id

BACKUP_DIR_NAME = ".backups"


@dataclass
class SyncResult:
    """Summary of symlink synchronization against the loader Mods directory."""

    created: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class ToggleResult:
    """Outcome of toggling a single mod."""

    mod_id: str
    enabled: bool
    disabled_others: list[str] = field(default_factory=list)
    needs_assignment: bool = False
    warnings: list[str] = field(default_factory=list)


def scan_store(store_path: Path) -> list[tuple[str, str]]:
    """Scan mods_store/<author>/<mod_name> and return sorted (author, mod_name) pairs."""
    if not store_path.is_dir():
        return []

    found: list[tuple[str, str]] = []
    for author_entry in sorted(store_path.iterdir(), key=lambda p: p.name.casefold()):
        if author_entry.name.startswith(".") or not author_entry.is_dir():
            continue
        for mod_entry in sorted(author_entry.iterdir(), key=lambda p: p.name.casefold()):
            if mod_entry.name.startswith(".") or not mod_entry.is_dir():
                continue
            found.append((author_entry.name, mod_entry.name))
    return found


def _symlink_target_in_store(link_path: Path, store_path: Path) -> bool:
    """Return True if link_path is a symlink pointing inside store_path."""
    if not link_path.is_symlink():
        return False
    resolved_store = store_path.resolve()
    try:
        raw_target = Path(os.readlink(link_path))
    except OSError:
        return False
    if not raw_target.is_absolute():
        raw_target = link_path.parent / raw_target
    try:
        candidate = raw_target.resolve()
    except (OSError, RuntimeError):
        candidate = Path(os.path.abspath(str(raw_target)))
    return candidate == resolved_store or resolved_store in candidate.parents


def discover_and_merge(state: AppState) -> tuple[list[str], list[str]]:
    """Discover new mods in mods_store and prune mods removed from disk.

    Returns (added_mod_ids, removed_mod_ids).
    """
    store_path = state.store_path
    mods_dir = state.loader_mods_path
    disk_pairs = scan_store(store_path)
    disk_ids = {make_mod_id(author, name) for author, name in disk_pairs}

    added: list[str] = []
    for author, name in disk_pairs:
        mod_id = make_mod_id(author, name)
        if mod_id not in state.mods:
            entry = ModEntry(author=author, name=name, category=None, enabled=False)
            # If the loader directory already has a symlink to this exact mod, reflect that state.
            existing_link = mods_dir / entry.symlink_name
            if existing_link.is_symlink():
                try:
                    if existing_link.resolve() == (store_path / author / name).resolve():
                        entry.enabled = True
                except OSError:
                    pass
            state.mods[mod_id] = entry
            added.append(mod_id)

    removed: list[str] = [mod_id for mod_id in list(state.mods) if mod_id not in disk_ids]
    for mod_id in removed:
        del state.mods[mod_id]

    if not unassigned_mods(state) and state.mods:
        state.init_completed = True

    return added, removed


def unassigned_mods(state: AppState) -> list[ModEntry]:
    """Return all unassigned mods sorted by author then mod name."""
    return sorted(
        (mod for mod in state.mods.values() if mod.is_unassigned),
        key=lambda m: (m.author.casefold(), m.name.casefold()),
    )


def enforce_character_exclusivity(state: AppState) -> list[str]:
    """Ensure at most one mod is enabled per character; returns any auto-disabled mod IDs."""
    seen_active_char: set[str] = set()
    auto_disabled: list[str] = []
    for mod_id in sorted(state.mods):
        mod = state.mods[mod_id]
        if not mod.enabled or mod.is_always_on or mod.is_unassigned:
            continue
        assert mod.category is not None
        if mod.category in seen_active_char:
            mod.enabled = False
            auto_disabled.append(mod_id)
        else:
            seen_active_char.add(mod.category)
    return auto_disabled


def sync_symlinks(state: AppState) -> SyncResult:
    """Reconcile symlinks in mods_dir with state without touching unmanaged files."""
    result = SyncResult()
    store_path = state.store_path
    mods_dir = state.loader_mods_path

    if not mods_dir.is_dir():
        result.warnings.append(f"Loader Mods directory does not exist: {mods_dir}")
        return result

    enforce_character_exclusivity(state)

    desired: dict[str, tuple[ModEntry, Path]] = {}
    for mod in state.mods.values():
        if not mod.enabled:
            continue
        target = store_path / mod.author / mod.name
        if not target.is_dir():
            mod.enabled = False
            result.warnings.append(f"Missing mod directory on disk: {mod.mod_id}")
            continue
        desired[mod.symlink_name] = (mod, target.resolve())

    # Remove stale or disabled managed symlinks.
    for entry in sorted(mods_dir.iterdir(), key=lambda p: p.name):
        if not _symlink_target_in_store(entry, store_path):
            continue
        desired_item = desired.get(entry.name)
        if desired_item is None:
            entry.unlink()
            result.removed.append(entry.name)
        else:
            _, expected_target = desired_item
            try:
                current_target = entry.resolve()
            except OSError:
                current_target = None
            if current_target != expected_target:
                entry.unlink()
                result.removed.append(entry.name)

    # Create missing symlinks for enabled mods.
    for link_name, (mod, target) in sorted(desired.items()):
        dest = mods_dir / link_name
        if dest.is_symlink():
            try:
                if dest.resolve() == target:
                    continue
            except OSError:
                pass
            if _symlink_target_in_store(dest, store_path):
                dest.unlink()
            else:
                mod.enabled = False
                result.warnings.append(
                    f"Skipped {mod.mod_id}: unmanaged symlink exists at {dest.name}"
                )
                continue
        elif dest.exists():
            mod.enabled = False
            result.warnings.append(
                f"Skipped {mod.mod_id}: unmanaged file/folder exists at {dest.name}"
            )
            continue

        dest.symlink_to(target, target_is_directory=True)
        result.created.append(link_name)

    return result


def assign_mod(
    state: AppState,
    mod_id: str,
    category: str,
    *,
    auto_enable_always_on: bool = True,
    sync: bool = True,
) -> SyncResult:
    """Assign a mod to a character or ALWAYS_ON and optionally sync symlinks."""
    mod = state.mods[mod_id]
    if category == ALWAYS_ON:
        mod.category = ALWAYS_ON
        if auto_enable_always_on:
            mod.enabled = True
    else:
        char_name = state.add_character(category)
        mod.category = char_name
        if mod.enabled:
            has_other_active = any(
                other.mod_id != mod_id and other.category == char_name and other.enabled
                for other in state.mods.values()
            )
            if has_other_active:
                mod.enabled = False

    if not unassigned_mods(state):
        state.init_completed = True

    return sync_symlinks(state) if sync else SyncResult()


def default_staged_enable_set(state: AppState, new_mod_ids: list[str]) -> set[str]:
    """Compute default staged enabled set: all Always On + first new mod per character."""
    staged: set[str] = set()
    seen_chars: set[str] = set()
    ordered = sorted(
        (state.mods[mid] for mid in new_mod_ids if mid in state.mods),
        key=lambda m: (
            "" if m.is_always_on else (m.category or "").casefold(),
            m.name.casefold(),
            m.author.casefold(),
        ),
    )
    for mod in ordered:
        if mod.is_unassigned:
            continue
        if mod.is_always_on:
            staged.add(mod.mod_id)
        elif mod.category not in seen_chars:
            assert mod.category is not None
            seen_chars.add(mod.category)
            staged.add(mod.mod_id)
    return staged


def toggle_staged_mod(state: AppState, staged: set[str], mod_id: str) -> None:
    """Toggle mod_id in staged set without mutating state.mods; enforces 1 per character."""
    if mod_id in staged:
        staged.remove(mod_id)
        return
    mod = state.mods.get(mod_id)
    if mod is None or mod.is_unassigned:
        return
    if not mod.is_always_on:
        for oid in list(staged):
            other = state.mods.get(oid)
            if other is not None and other.category == mod.category:
                staged.remove(oid)
    staged.add(mod_id)


def toggle_all_staged_mods(
    state: AppState,
    new_mod_ids: list[str],
    staged: set[str],
) -> set[str]:
    """If any staged mod is enabled, disable all; otherwise enable max 1 per character."""
    if staged:
        return set()
    return default_staged_enable_set(state, new_mod_ids)


def apply_new_mod_selections(
    state: AppState,
    staged_enabled: set[str],
) -> tuple[list[str], list[str], SyncResult]:
    """Enable staged_enabled mods, disabling conflicting active mods, and sync symlinks."""
    enabled_ids: list[str] = []
    disabled_others: list[str] = []
    seen_chars: set[str] = set()

    for mid in sorted(staged_enabled):
        mod = state.mods.get(mid)
        if mod is None or mod.is_unassigned:
            continue
        if not mod.is_always_on:
            assert mod.category is not None
            if mod.category in seen_chars:
                continue
            seen_chars.add(mod.category)
            for other in state.mods.values():
                if (
                    other.mod_id != mid
                    and other.category == mod.category
                    and other.enabled
                ):
                    other.enabled = False
                    disabled_others.append(other.mod_id)
        mod.enabled = True
        enabled_ids.append(mid)

    sync = sync_symlinks(state)
    return enabled_ids, disabled_others, sync


def toggle_mod(state: AppState, mod_id: str) -> ToggleResult:
    """Toggle a mod on or off, enforcing single-active-mod per character."""
    mod = state.mods[mod_id]
    if mod.is_unassigned:
        return ToggleResult(mod_id=mod_id, enabled=mod.enabled, needs_assignment=True)

    disabled_others: list[str] = []
    if mod.enabled:
        mod.enabled = False
    else:
        if not mod.is_always_on:
            for other in state.mods.values():
                if (
                    other.mod_id != mod_id
                    and other.category == mod.category
                    and other.enabled
                ):
                    other.enabled = False
                    disabled_others.append(other.mod_id)
        mod.enabled = True

    sync = sync_symlinks(state)
    return ToggleResult(
        mod_id=mod_id,
        enabled=mod.enabled,
        disabled_others=disabled_others,
        warnings=sync.warnings,
    )


@dataclass
class BackupEntry:
    """Represents a backed-up mod folder inside mods_store/.backups."""

    author: str
    name: str
    path: Path
    size_bytes: int
    mtime: float


def ensure_extractors(common: CommonConfig) -> dict[str, str]:
    """Detect and cache archive extractors on first launch (or if unset)."""
    if not common.extractors_checked or not common.extractors:
        common.extractors = detect_extractors()
        common.extractors_checked = True
    return common.extractors


def find_missing_mods(state: AppState) -> list[ModEntry]:
    """Return sorted ModEntry items in state.mods whose folders do not exist in mods_store."""
    store = state.store_path
    return sorted(
        (m for m in state.mods.values() if not (store / m.author / m.name).is_dir()),
        key=lambda m: m.mod_id.casefold(),
    )


def backup_root(state: AppState) -> Path:
    """Return the hidden backup folder inside mods_store."""
    return state.store_path / BACKUP_DIR_NAME


def backup_mod_folder(state: AppState, author: str, mod_name: str) -> Path:
    """Move mods_store/<author>/<mod_name> into mods_store/.backups/<author>/<mod_name>__<ts>."""
    src = state.store_path / author / mod_name
    if not src.exists():
        raise FileNotFoundError(f"Mod folder does not exist: {src}")

    dest_parent = backup_root(state) / author
    dest_parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = dest_parent / f"{mod_name}__{stamp}"
    counter = 1
    while candidate.exists():
        candidate = dest_parent / f"{mod_name}__{stamp}_{counter}"
        counter += 1

    shutil.move(str(src), str(candidate))
    return candidate


_BACKUP_SUFFIX_RE = re.compile(r"__\d{8}_\d{6}(?:_\d+)?$")


def original_name_from_backup(backup_name: str) -> str:
    """Strip the backup timestamp suffix added by backup_mod_folder."""
    stripped = _BACKUP_SUFFIX_RE.sub("", backup_name).strip()
    return stripped or backup_name


def restore_backup(
    state: AppState,
    backup: BackupEntry,
    target_name: str | None = None,
    *,
    replace_existing: bool = False,
) -> tuple[ModEntry, Path | None, SyncResult]:
    """Restore a backed-up mod folder from .backups back into mods_store.

    If the destination already exists and replace_existing is False, raises
    FileExistsError. If replace_existing is True, moves the existing mod to
    .backups before restoring. Returns (entry, replaced_backup_path, sync_result).
    """
    root = backup_root(state).resolve()
    src = backup.path.resolve()
    if root not in src.parents or not src.is_dir():
        raise FileNotFoundError(f"Backup folder not found inside .backups: {backup.path}")

    mod_name = (target_name if target_name is not None else original_name_from_backup(backup.name)).strip()
    if not mod_name or mod_name in (".", "..") or mod_name.startswith(".") or any(
        sep in mod_name for sep in ("/", "\\", "\x00")
    ):
        raise ValueError(f"Invalid target mod folder name: {mod_name!r}")

    author = backup.author
    dest_dir = state.store_path / author / mod_name

    replaced_backup: Path | None = None
    if dest_dir.exists():
        if not replace_existing:
            raise FileExistsError(f"Mod folder already exists: {dest_dir}")
        replaced_backup = backup_mod_folder(state, author, mod_name)

    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dest_dir))

    # Clean up empty backup author directory and .backups root if now empty.
    src_parent = src.parent
    if src_parent != root and src_parent.is_dir() and not any(src_parent.iterdir()):
        src_parent.rmdir()
    if root.is_dir() and not any(root.iterdir()):
        root.rmdir()

    mod_id = make_mod_id(author, mod_name)
    entry = ModEntry(
        author=author,
        name=mod_name,
        category=None,
        enabled=False,
        source=None,
    )
    state.mods[mod_id] = entry
    sync = sync_symlinks(state)
    return entry, replaced_backup, sync


def remove_mod_to_backup(state: AppState, mod_id: str) -> tuple[Path | None, SyncResult]:
    """Move a mod from mods_store to .backups, remove it from state, and sync symlinks.

    Removes the author directory if it becomes empty. Keeps state.characters intact.
    Returns (backup_path, sync_result).
    """
    mod = state.mods[mod_id]
    mod_dir = state.store_path / mod.author / mod.name
    backup_path: Path | None = None
    if mod_dir.exists():
        backup_path = backup_mod_folder(state, mod.author, mod.name)

    author_dir = state.store_path / mod.author
    if author_dir.is_dir() and not any(author_dir.iterdir()):
        author_dir.rmdir()

    del state.mods[mod_id]
    sync = sync_symlinks(state)
    return backup_path, sync


def _dir_size(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        root_path = Path(root)
        for fname in files:
            try:
                total += (root_path / fname).lstat().st_size
            except OSError:
                pass
    return total


def list_backups(state: AppState) -> list[BackupEntry]:
    """List all backed-up mod folders under mods_store/.backups, newest first."""
    root = backup_root(state)
    if not root.is_dir():
        return []

    entries: list[BackupEntry] = []
    for author_dir in sorted(root.iterdir(), key=lambda p: p.name.casefold()):
        if not author_dir.is_dir():
            continue
        for item in author_dir.iterdir():
            if not item.is_dir():
                continue
            try:
                mtime = item.stat().st_mtime
            except OSError:
                mtime = 0.0
            entries.append(
                BackupEntry(
                    author=author_dir.name,
                    name=item.name,
                    path=item,
                    size_bytes=_dir_size(item),
                    mtime=mtime,
                )
            )
    entries.sort(key=lambda b: (-b.mtime, b.author.casefold(), b.name.casefold()))
    return entries


def clean_backups(
    state: AppState,
    targets: list[Path] | None = None,
) -> tuple[int, int]:
    """Delete specified backups (or all backups if targets is None).

    Returns (removed_count, freed_bytes).
    """
    root = backup_root(state).resolve()
    if not root.is_dir():
        return 0, 0

    if targets is None:
        items = [b.path for b in list_backups(state)]
    else:
        items = targets

    removed = 0
    freed = 0
    for path in items:
        resolved = path.resolve()
        if root not in resolved.parents or not resolved.exists():
            continue
        freed += _dir_size(resolved)
        shutil.rmtree(resolved)
        removed += 1
        parent = resolved.parent
        if parent != root and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()

    if root.is_dir() and not any(root.iterdir()):
        root.rmdir()

    return removed, freed


def install_staged_mod(
    state: AppState,
    staged_mod: Path,
    author: str,
    mod_name: str,
    source: ModSource | None = None,
    *,
    replace_existing: bool = False,
    preserve_assignment: bool = False,
) -> tuple[ModEntry, Path | None, SyncResult]:
    """Install an already-extracted staging directory into mods_store/<author>/<mod_name>.

    Backs up any existing mod to .backups before moving staged_mod into place.
    """
    dest_dir = state.store_path / author / mod_name

    backup_path: Path | None = None
    if dest_dir.exists():
        if not replace_existing:
            raise FileExistsError(f"Mod folder already exists: {dest_dir}")
        backup_path = backup_mod_folder(state, author, mod_name)

    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(staged_mod), str(dest_dir))

    # Verify author folder itself contains no .ini files.
    stray_inis = [
        p for p in dest_dir.parent.iterdir() if p.is_file() and p.suffix.lower() == ".ini"
    ]
    if stray_inis:
        raise ArchiveError(
            f"Safety check failed: unexpected .ini file in {dest_dir.parent}"
        )

    mod_id = make_mod_id(author, mod_name)
    existing = state.mods.get(mod_id)
    if preserve_assignment and existing is not None:
        existing.source = source
        entry = existing
    else:
        entry = ModEntry(
            author=author,
            name=mod_name,
            category=None,
            enabled=False,
            source=source,
        )
        state.mods[mod_id] = entry

    sync = sync_symlinks(state)
    return entry, backup_path, sync


def install_mod_from_archive(
    state: AppState,
    archive_path: Path,
    author: str,
    mod_name: str,
    source: ModSource | None = None,
    *,
    extractors: dict[str, str] | None = None,
    replace_existing: bool = False,
    preserve_assignment: bool = False,
) -> tuple[ModEntry, Path | None, SyncResult]:
    """Extract archive_path safely into mods_store/<author>/<mod_name>.

    Extracts into staging before moving any existing mod to .backups, so a failed
    extraction never alters existing store contents. Returns (entry, backup_path, sync_result).
    """
    resolved_extractors = extractors if extractors is not None else detect_extractors()
    with tempfile.TemporaryDirectory(prefix="tmod_install_") as tmp:
        staged_mod = Path(tmp) / mod_name
        extract_archive_to_dir(archive_path, staged_mod, resolved_extractors)
        return install_staged_mod(
            state,
            staged_mod,
            author,
            mod_name,
            source,
            replace_existing=replace_existing,
            preserve_assignment=preserve_assignment,
        )


def install_mod_from_folder(
    state: AppState,
    src_dir: Path,
    author: str,
    mod_name: str,
    *,
    replace_existing: bool = False,
    preserve_assignment: bool = False,
) -> tuple[ModEntry, Path | None, SyncResult]:
    """Copy an existing mod folder safely into mods_store/<author>/<mod_name>."""
    with tempfile.TemporaryDirectory(prefix="tmod_install_") as tmp:
        staged_mod = Path(tmp) / mod_name
        stage_folder_to_dir(src_dir, staged_mod)
        return install_staged_mod(
            state,
            staged_mod,
            author,
            mod_name,
            source=None,
            replace_existing=replace_existing,
            preserve_assignment=preserve_assignment,
        )


def known_authors(state: AppState) -> list[str]:
    """Return sorted unique list of all known author folder names."""
    authors = {m.author for m in state.mods.values()}
    store = state.store_path
    if store.is_dir():
        for entry in store.iterdir():
            if not entry.name.startswith(".") and entry.is_dir():
                authors.add(entry.name)
    return sorted(authors, key=str.casefold)


def discover_import_items(path: Path) -> tuple[bool, list[Path]]:
    """Inspect a local file or directory and return (is_single_mod_folder, items).

    - If path is a supported archive file, returns (False, [path]).
    - If path is a directory containing root .ini files and no archives, returns (True, [path]).
    - Otherwise returns (False, [subdirs and supported archives inside path]).
    """
    if not path.exists():
        raise FileNotFoundError(f"Path does not exist: {path}")
    if path.is_file():
        if not is_supported_archive(path):
            raise ArchiveError(f"Unsupported archive format: {path.name}")
        return False, [path]
    if not path.is_dir():
        raise ArchiveError(f"Unsupported path type: {path}")

    visible = sorted(
        (p for p in path.iterdir() if not p.name.startswith(".")),
        key=lambda p: (not p.is_dir(), p.name.casefold()),
    )
    has_root_ini = any(p.is_file() and p.suffix.lower() == ".ini" for p in visible)
    archives = [p for p in visible if is_supported_archive(p)]
    if has_root_ini and not archives:
        return True, [path]

    items = [p for p in visible if p.is_dir() or is_supported_archive(p)]
    return False, items


@dataclass
class CharacterRenameResult:
    """Outcome of renaming or merging a character group."""

    old_name: str
    new_name: str
    merged: bool
    moved_count: int
    disabled_mods: list[str]
    sync: SyncResult


@dataclass
class AuthorConflictResolution:
    """Resolution choice for a single mod-name collision while merging authors."""

    action: Literal[
        "rename_incoming",
        "keep_incoming_backup_existing",
        "keep_existing_backup_incoming",
    ]
    new_name: str = ""


@dataclass
class AuthorRenameResult:
    """Outcome of renaming or merging an author group."""

    old_author: str
    new_author: str
    merged: bool
    moved_count: int
    backed_up: list[Path]
    renamed_mods: list[tuple[str, str]]
    sync: SyncResult


def find_character_collision(state: AppState, old_name: str, new_name: str) -> str | None:
    """Return existing character name if new_name collides with a different character."""
    cleaned = new_name.strip()
    if not cleaned:
        raise ValueError("Character name cannot be empty.")
    for existing in state.known_characters():
        if existing.casefold() == old_name.casefold():
            continue
        if existing.casefold() == cleaned.casefold():
            return existing
    return None


def rename_character(
    state: AppState,
    old_name: str,
    new_name: str,
) -> CharacterRenameResult:
    """Rename character old_name to new_name (or merge into existing new_name)."""
    cleaned = new_name.strip()
    if not cleaned:
        raise ValueError("Character name cannot be empty.")

    collision = find_character_collision(state, old_name, cleaned)
    merged = collision is not None
    target_name = collision if collision is not None else cleaned

    target_has_active = merged and any(
        m.category == target_name and m.enabled for m in state.mods.values()
    )

    moved_count = 0
    disabled_mods: list[str] = []
    for mod in state.mods.values():
        if mod.category == old_name:
            mod.category = target_name
            moved_count += 1
            if mod.enabled:
                if target_has_active:
                    mod.enabled = False
                    disabled_mods.append(mod.mod_id)
                else:
                    target_has_active = True

    state.characters = [c for c in state.characters if c != old_name]
    if target_name not in state.characters:
        state.characters.append(target_name)

    extra_disabled = enforce_character_exclusivity(state)
    for mid in extra_disabled:
        if mid not in disabled_mods:
            disabled_mods.append(mid)

    sync = sync_symlinks(state)
    return CharacterRenameResult(
        old_name=old_name,
        new_name=target_name,
        merged=merged,
        moved_count=moved_count,
        disabled_mods=disabled_mods,
        sync=sync,
    )


def _validate_author_folder_name(name: str) -> str:
    cleaned = name.strip()
    if (
        not cleaned
        or cleaned in (".", "..", BACKUP_DIR_NAME)
        or cleaned.startswith(".")
        or any(sep in cleaned for sep in ("/", "\\", "\x00"))
    ):
        raise ValueError(f"Invalid author folder name: {name!r}")
    return cleaned


def author_exists(state: AppState, author: str) -> bool:
    """Return True if author folder exists on disk or in state.mods."""
    if (state.store_path / author).exists():
        return True
    return any(m.author == author for m in state.mods.values())


def _author_mod_names(state: AppState, author: str) -> list[str]:
    names = {m.name for m in state.mods.values() if m.author == author}
    author_dir = state.store_path / author
    if author_dir.is_dir():
        for entry in author_dir.iterdir():
            if not entry.name.startswith(".") and entry.is_dir():
                names.add(entry.name)
    return sorted(names, key=str.casefold)


def find_author_merge_conflicts(
    state: AppState,
    old_author: str,
    new_author: str,
) -> list[str]:
    """Return sorted mod names under old_author that already exist under new_author."""
    target_names = set(_author_mod_names(state, new_author))
    return [name for name in _author_mod_names(state, old_author) if name in target_names]


def rename_or_merge_author(
    state: AppState,
    old_author: str,
    new_author: str,
    resolutions: dict[str, AuthorConflictResolution] | None = None,
) -> AuthorRenameResult:
    """Rename author folder old_author -> new_author, or merge into existing new_author.

    Updates ModEntry keys and syncs symlinks (<old_author>__<mod> -> <new_author>__<mod>).
    """
    target_author = _validate_author_folder_name(new_author)
    if target_author == old_author:
        return AuthorRenameResult(
            old_author=old_author,
            new_author=target_author,
            merged=False,
            moved_count=0,
            backed_up=[],
            renamed_mods=[],
            sync=SyncResult(),
        )

    store_path = state.store_path
    old_dir = store_path / old_author
    target_dir = store_path / target_author
    merging = author_exists(state, target_author)

    if not merging:
        if old_dir.exists():
            shutil.move(str(old_dir), str(target_dir))
        moved_count = 0
        for old_id in [mid for mid, m in state.mods.items() if m.author == old_author]:
            entry = state.mods.pop(old_id)
            entry.author = target_author
            state.mods[entry.mod_id] = entry
            moved_count += 1
        sync = sync_symlinks(state)
        return AuthorRenameResult(
            old_author=old_author,
            new_author=target_author,
            merged=False,
            moved_count=moved_count,
            backed_up=[],
            renamed_mods=[],
            sync=sync,
        )

    # Merging old_author into existing target_author.
    res_map = resolutions or {}
    conflicts = find_author_merge_conflicts(state, old_author, target_author)
    incoming_names = _author_mod_names(state, old_author)
    existing_target_names = set(_author_mod_names(state, target_author))

    for cname in conflicts:
        if cname not in res_map:
            raise ValueError(f"Missing conflict resolution for {old_author}/{cname}")

    # Validate any rename_incoming targets before touching disk.
    reserved = set(existing_target_names) | (set(incoming_names) - set(conflicts))
    for cname in conflicts:
        res = res_map[cname]
        if res.action == "rename_incoming":
            new_mod_name = _validate_author_folder_name(res.new_name)
            if new_mod_name in reserved:
                raise ValueError(
                    f"Target mod name already exists under {target_author}: {new_mod_name}"
                )
            reserved.add(new_mod_name)

    target_dir.mkdir(parents=True, exist_ok=True)
    backed_up: list[Path] = []
    renamed_mods: list[tuple[str, str]] = []
    moved_count = 0

    for mod_name in incoming_names:
        old_id = make_mod_id(old_author, mod_name)
        src_mod_dir = old_dir / mod_name

        if mod_name not in conflicts:
            if src_mod_dir.exists():
                shutil.move(str(src_mod_dir), str(target_dir / mod_name))
            if old_id in state.mods:
                entry = state.mods.pop(old_id)
                entry.author = target_author
                state.mods[entry.mod_id] = entry
            moved_count += 1
            continue

        res = res_map[mod_name]
        if res.action == "rename_incoming":
            new_mod_name = _validate_author_folder_name(res.new_name)
            if src_mod_dir.exists():
                shutil.move(str(src_mod_dir), str(target_dir / new_mod_name))
            if old_id in state.mods:
                entry = state.mods.pop(old_id)
                entry.author = target_author
                entry.name = new_mod_name
                state.mods[entry.mod_id] = entry
            renamed_mods.append((mod_name, new_mod_name))
            moved_count += 1
        elif res.action == "keep_incoming_backup_existing":
            existing_dir = target_dir / mod_name
            if existing_dir.exists():
                backed_up.append(backup_mod_folder(state, target_author, mod_name))
            existing_target_id = make_mod_id(target_author, mod_name)
            state.mods.pop(existing_target_id, None)
            if src_mod_dir.exists():
                shutil.move(str(src_mod_dir), str(target_dir / mod_name))
            if old_id in state.mods:
                entry = state.mods.pop(old_id)
                entry.author = target_author
                state.mods[entry.mod_id] = entry
            moved_count += 1
        elif res.action == "keep_existing_backup_incoming":
            if src_mod_dir.exists():
                backed_up.append(backup_mod_folder(state, old_author, mod_name))
            state.mods.pop(old_id, None)

    if old_dir.is_dir() and not any(old_dir.iterdir()):
        old_dir.rmdir()

    enforce_character_exclusivity(state)
    sync = sync_symlinks(state)
    return AuthorRenameResult(
        old_author=old_author,
        new_author=target_author,
        merged=True,
        moved_count=moved_count,
        backed_up=backed_up,
        renamed_mods=renamed_mods,
        sync=sync,
    )


def _split_name_tokens(text: str) -> list[str]:
    """Split text into lowercased word/camelCase alphanumeric tokens."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return [tok.casefold() for tok in re.findall(r"[^\W_]+", spaced)]


def guess_character_for_mod(mod: ModEntry, characters: list[str]) -> str | None:
    """Return the first matching character name found in mod's folder or archive name.

    Supports multi-word character names (matching any component string), stopping at
    the first match found. Short tokens (<=2 chars) require a token boundary match
    to avoid false positives (e.g. 'Hu' inside 'Hud').
    """
    if not characters:
        return None

    candidates = [mod.name]
    if mod.source and mod.source.file_name:
        candidates.append(Path(mod.source.file_name).stem)

    cand_data = [
        (cand.casefold(), _split_name_tokens(cand), "".join(_split_name_tokens(cand)))
        for cand in candidates
        if cand
    ]

    # Pass 1: full character name match (ignoring spaces/separators).
    for char in characters:
        compact_char = "".join(_split_name_tokens(char))
        if not compact_char:
            continue
        for _, cand_tokens, cand_compact in cand_data:
            if len(compact_char) >= 3:
                if compact_char in cand_compact:
                    return char
            elif compact_char in cand_tokens:
                return char

    # Pass 2: match any individual word/token of a multi-part character name.
    for char in characters:
        char_tokens = _split_name_tokens(char)
        for tok in char_tokens:
            for cand_lower, cand_tokens, _ in cand_data:
                if tok in cand_tokens:
                    return char
                if len(tok) >= 3 and tok in cand_lower:
                    return char

    return None
