"""Core mod discovery, assignment, exclusivity, and symlink management."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import os
from pathlib import Path
import shutil
import tempfile

from .archive import ArchiveError, detect_extractors, extract_archive_to_dir
from .models import ALWAYS_ON, AppState, ModEntry, ModSource, make_mod_id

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


def assign_mod(state: AppState, mod_id: str, category: str) -> SyncResult:
    """Assign a mod to a character or ALWAYS_ON and sync symlinks."""
    mod = state.mods[mod_id]
    if category == ALWAYS_ON:
        mod.category = ALWAYS_ON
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

    return sync_symlinks(state)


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


def ensure_extractors(state: AppState) -> dict[str, str]:
    """Detect and cache archive extractors on first launch (or if unset)."""
    if not state.extractors_checked or not state.extractors:
        state.extractors = detect_extractors()
        state.extractors_checked = True
    return state.extractors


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


def install_mod_from_archive(
    state: AppState,
    archive_path: Path,
    author: str,
    mod_name: str,
    source: ModSource,
    *,
    replace_existing: bool = False,
    preserve_assignment: bool = False,
) -> tuple[ModEntry, Path | None, SyncResult]:
    """Extract archive_path safely into mods_store/<author>/<mod_name>.

    Extracts into staging before moving any existing mod to .backups, so a failed
    extraction never alters existing store contents. Returns (entry, backup_path, sync_result).
    """
    extractors = ensure_extractors(state)
    dest_dir = state.store_path / author / mod_name

    with tempfile.TemporaryDirectory(prefix="modman_install_") as tmp:
        staged_mod = Path(tmp) / mod_name
        extract_archive_to_dir(archive_path, staged_mod, extractors)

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
