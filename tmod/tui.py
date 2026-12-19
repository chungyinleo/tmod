"""Curses-based terminal user interface for tmod."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import curses
from dataclasses import dataclass
from datetime import datetime
import locale
from pathlib import Path
import queue
import shutil
import tempfile
import threading
import time
from typing import Literal

from .archive import (
    ArchiveError,
    archive_stem,
    detect_extractors,
    extract_archive_to_dir,
    is_supported_archive,
)
from .gamebanana import (
    GBFile,
    GBModInfo,
    GameBananaError,
    GameBananaUnavailableError,
    UpdateCheckResult,
    check_mod_update,
    download_file,
    fetch_mod_info,
    parse_gamebanana_url,
    sanitize_folder_name,
)
from .manager import (
    AuthorConflictResolution,
    SyncResult,
    apply_new_mod_selections,
    assign_mod,
    author_exists,
    clean_backups,
    default_staged_enable_set,
    discover_and_merge,
    discover_import_items,
    ensure_extractors,
    find_author_merge_conflicts,
    find_character_collision,
    find_missing_mods,
    guess_character_for_mod,
    install_mod_from_archive,
    install_mod_from_folder,
    install_staged_mod,
    known_authors,
    list_backups,
    original_name_from_backup,
    remove_mod_to_backup,
    rename_character,
    rename_or_merge_author,
    restore_backup,
    sync_symlinks,
    toggle_all_staged_mods,
    toggle_mod,
    toggle_staged_mod,
    unassigned_mods,
)
from .models import (
    ALWAYS_ON,
    AppState,
    CommonConfig,
    ModEntry,
    ModSource,
    backup_game_json,
    common_config_path,
    default_config_dir,
    game_data_path,
    is_legacy_config_file,
    is_valid_game_json,
    load_common_config,
    load_state,
    make_mod_id,
    migrate_legacy_config,
    save_common_config,
    save_state,
    validate_game_name,
)

ViewMode = Literal["character", "author"]

# Color pair IDs
PAIR_HEADER = 1
PAIR_ENABLED = 2
PAIR_ALWAYS = 3
PAIR_ERROR = 4
PAIR_DIM = 5
PAIR_GROUP = 6


@dataclass
class DisplayRow:
    """A single row rendered in the main mod list."""

    kind: Literal["group", "mod"]
    group_key: str
    label: str
    mod_id: str | None = None
    collapsed: bool = False
    active_count: int = 0
    total_count: int = 0


def _init_colors() -> None:
    if not curses.has_colors():
        return
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(PAIR_HEADER, curses.COLOR_CYAN, -1)
    curses.init_pair(PAIR_ENABLED, curses.COLOR_GREEN, -1)
    curses.init_pair(PAIR_ALWAYS, curses.COLOR_YELLOW, -1)
    curses.init_pair(PAIR_ERROR, curses.COLOR_RED, -1)
    curses.init_pair(PAIR_DIM, curses.COLOR_WHITE, -1)
    curses.init_pair(PAIR_GROUP, curses.COLOR_BLUE, -1)


def _pair(pair_id: int, extra: int = 0) -> int:
    if curses.has_colors():
        return curses.color_pair(pair_id) | extra
    return extra


def _safe_addstr(win: curses.window, y: int, x: int, text: str, attr: int = 0) -> None:
    """Safely draw text clipped to window bounds without raising curses errors."""
    height, width = win.getmaxyx()
    if y < 0 or y >= height or x >= width:
        return
    if x < 0:
        text = text[-x:]
        x = 0
    avail = width - x - 1
    if avail <= 0:
        return
    clipped = text[:avail]
    if len(text) > avail and avail >= 4:
        clipped = text[: avail - 3] + "..."
    try:
        win.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def _fill_line(win: curses.window, y: int, attr: int = 0) -> None:
    height, width = win.getmaxyx()
    if 0 <= y < height and width > 1:
        try:
            win.addstr(y, 0, " " * (width - 1), attr)
        except curses.error:
            pass


def _read_key(win: curses.window) -> int | str:
    """Read a key press, normalizing Enter/Backspace/Escape."""
    ch = win.get_wch()
    if ch in ("\n", "\r", curses.KEY_ENTER):
        return "ENTER"
    if ch in ("\x7f", "\x08", curses.KEY_BACKSPACE):
        return "BACKSPACE"
    if ch == "\x1b":
        return "ESC"
    if ch == "\t":
        return "TAB"
    return ch


def _complete_dir_path(raw: str, include_archives: bool = False) -> tuple[str, list[str]]:
    """Return (completed_path, matching_names) for Tab completion."""
    if not raw:
        raw = "~/"
    expanded = Path(raw).expanduser()
    if raw.endswith("/"):
        parent = expanded
        prefix = ""
    else:
        parent = expanded.parent
        prefix = expanded.name

    if not parent.is_dir():
        return raw, []

    candidates = [
        p
        for p in parent.iterdir()
        if p.name.startswith(prefix)
        and not (prefix == "" and p.name.startswith("."))
        and (p.is_dir() or (include_archives and is_supported_archive(p)))
    ]
    candidates.sort(key=lambda p: (not p.is_dir(), p.name.casefold()))
    matches = [p.name for p in candidates]
    if not matches:
        return raw, []

    if len(matches) == 1:
        chosen = candidates[0]
        base_prefix = raw[: len(raw) - len(prefix)]
        suffix = "/" if chosen.is_dir() else ""
        return f"{base_prefix}{chosen.name}{suffix}", matches

    # Expand to longest common prefix of matches.
    common = matches[0]
    for m in matches[1:]:
        while not m.startswith(common):
            common = common[:-1]
    base_prefix = raw[: len(raw) - len(prefix)]
    return f"{base_prefix}{common}", matches


def _prompt_text(
    stdscr: curses.window,
    title: str,
    subtitle: str,
    prompt_label: str,
    initial: str = "",
    allow_tab_dir_complete: bool = False,
    allow_empty: bool = False,
    include_archives: bool = False,
) -> str | None:
    """Render a centered/full-screen text input dialog. Returns None on Esc."""
    buf = initial
    hint = ""
    error = ""

    while True:
        stdscr.erase()
        height, width = stdscr.getmaxyx()

        _safe_addstr(stdscr, 1, 2, title, _pair(PAIR_HEADER, curses.A_BOLD))
        _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
        _safe_addstr(stdscr, 4, 2, subtitle)
        _safe_addstr(stdscr, 6, 2, prompt_label, curses.A_BOLD)

        input_y = 7
        box_w = max(20, width - 6)
        display_buf = buf[-(box_w - 2) :] if len(buf) >= box_w - 2 else buf
        _safe_addstr(stdscr, input_y, 2, f"> {display_buf}_", _pair(PAIR_HEADER))

        if hint:
            _safe_addstr(stdscr, 9, 2, hint, _pair(PAIR_DIM, curses.A_DIM))
        if error:
            _safe_addstr(stdscr, 10, 2, error, _pair(PAIR_ERROR, curses.A_BOLD))

        footer = "Enter: Confirm | Esc: Cancel"
        if allow_tab_dir_complete:
            footer += " | Tab: Complete directory"
        _safe_addstr(stdscr, height - 2, 2, footer, _pair(PAIR_DIM, curses.A_DIM))

        stdscr.refresh()
        key = _read_key(stdscr)
        if key == curses.KEY_RESIZE:
            continue
        if key == "ESC":
            return None
        if key == "ENTER":
            cleaned = buf.strip()
            if not cleaned and not allow_empty:
                error = "Input cannot be empty."
                continue
            return cleaned
        if key == "BACKSPACE":
            buf = buf[:-1]
            hint = ""
            error = ""
        elif key == "TAB" and allow_tab_dir_complete:
            new_buf, matches = _complete_dir_path(buf, include_archives=include_archives)
            buf = new_buf
            if len(matches) > 1:
                preview = ", ".join(matches[:8])
                if len(matches) > 8:
                    preview += f", ... (+{len(matches) - 8})"
                hint = f"Matches: {preview}"
            elif len(matches) == 1:
                hint = ""
            else:
                hint = "No matching directories."
            error = ""
        elif isinstance(key, str) and key.isprintable():
            buf += key
            hint = ""
            error = ""


def _prompt_yes_no(stdscr: curses.window, title: str, message: str) -> bool:
    """Ask a yes/no confirmation question."""
    while True:
        stdscr.erase()
        height, width = stdscr.getmaxyx()
        _safe_addstr(stdscr, 1, 2, title, _pair(PAIR_HEADER, curses.A_BOLD))
        _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
        _safe_addstr(stdscr, 4, 2, message)
        _safe_addstr(stdscr, 6, 2, "Press [y] Yes or [n] No", curses.A_BOLD)
        stdscr.refresh()
        key = _read_key(stdscr)
        if key in ("y", "Y", "ENTER"):
            return True
        if key in ("n", "N", "ESC"):
            return False


def run_store_path_setup(
    stdscr: curses.window,
    initial_store: str = "",
    allow_cancel: bool = False,
) -> str | None:
    """Prompt the user for mods_store path. Returns resolved path string or None."""
    store_input = initial_store
    while True:
        val = _prompt_text(
            stdscr,
            "tmod — Mods Store Folder",
            "Enter the folder where mods are stored (organized as <store>/<author>/<mod>).",
            "Mods Store Folder:",
            initial=store_input,
            allow_tab_dir_complete=True,
        )
        if val is None:
            return None
        store_path = Path(val).expanduser()
        if not store_path.is_dir():
            if _prompt_yes_no(
                stdscr,
                "Directory Not Found",
                f"Store folder does not exist: {store_path}. Try a different path?",
            ):
                store_input = val
                continue
            return None
        return str(store_path.resolve())


def run_loader_path_setup(
    stdscr: curses.window,
    initial_mods_dir: str = "",
    allow_cancel: bool = False,
) -> str | None:
    """Prompt the user for the loader's Mods folder path. Returns resolved path string or None."""
    mods_input = initial_mods_dir
    while True:
        val = _prompt_text(
            stdscr,
            "tmod — Loader Mods Folder",
            "Enter the mod loader's Mods folder where active mods should be symlinked.",
            "Loader Mods Folder:",
            initial=mods_input,
            allow_tab_dir_complete=True,
        )
        if val is None:
            return None
        mods_path = Path(val).expanduser()
        if not mods_path.exists():
            if _prompt_yes_no(
                stdscr,
                "Create Loader Mods Folder?",
                f"Directory does not exist: {mods_path}. Create it now?",
            ):
                try:
                    mods_path.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    _prompt_yes_no(
                        stdscr,
                        "Failed to Create Folder",
                        f"Error: {exc}. Press Enter to re-enter path.",
                    )
                    mods_input = val
                    continue
            else:
                mods_input = val
                continue
        elif not mods_path.is_dir():
            mods_input = val
            continue
        return str(mods_path.resolve())


def run_path_setup(stdscr: curses.window, state: AppState, allow_cancel: bool = False) -> bool:
    """Prompt the user for mods_store and mods_dir paths. Returns True if saved."""
    store_input = run_store_path_setup(stdscr, state.mods_store, allow_cancel=allow_cancel)
    if store_input is None:
        return False
    mods_input = run_loader_path_setup(stdscr, state.mods_dir, allow_cancel=allow_cancel)
    if mods_input is None:
        return False

    state.mods_store = store_input
    state.mods_dir = mods_input
    return True


def prompt_assign_mod(
    stdscr: curses.window,
    state: AppState,
    mod: ModEntry,
    progress_label: str = "",
    wizard_mode: bool = False,
    defer_enable: bool = False,
) -> Literal["assigned", "skipped", "quit", "cancelled"]:
    """Interactive picker to assign a mod to an existing character, new character, or Always On."""
    filter_text = ""
    initial_chars = state.known_characters()
    suggested: str | None = None
    cursor = 0
    if mod.is_unassigned:
        suggested = guess_character_for_mod(mod, initial_chars)
        if suggested and suggested in initial_chars:
            cursor = 2 + initial_chars.index(suggested)
    elif not mod.is_always_on and mod.category in initial_chars:
        cursor = 2 + initial_chars.index(mod.category)

    while True:
        chars = state.known_characters()
        if filter_text:
            needle = filter_text.casefold()
            chars = [c for c in chars if needle in c.casefold()]

        # Options:
        # 0: Always On
        # 1: Create new character...
        # 2..: Existing characters
        options: list[tuple[str, str]] = [
            ("always", "Always On (auto-enabled, not tied to a character)"),
            ("new", "+ Create new character..."),
        ]
        for ch in chars:
            options.append(("char", ch))

        if cursor >= len(options):
            cursor = max(0, len(options) - 1)

        stdscr.erase()
        height, width = stdscr.getmaxyx()

        header = "Assign Mod"
        if progress_label:
            header = f"First-Time / New Mod Setup ({progress_label})"
        _safe_addstr(stdscr, 1, 2, header, _pair(PAIR_HEADER, curses.A_BOLD))
        _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))

        _safe_addstr(stdscr, 4, 2, f"Author : {mod.author}", curses.A_BOLD)
        _safe_addstr(stdscr, 5, 2, f"Mod    : {mod.name}", curses.A_BOLD)
        if not mod.is_unassigned:
            curr = "Always On" if mod.is_always_on else str(mod.category)
            _safe_addstr(stdscr, 6, 2, f"Current: {curr}", _pair(PAIR_DIM))
            list_top = 8
        elif suggested:
            _safe_addstr(stdscr, 6, 2, f"Match  : {suggested}", _pair(PAIR_ENABLED, curses.A_BOLD))
            list_top = 8
        else:
            list_top = 7

        if filter_text:
            _safe_addstr(
                stdscr,
                list_top,
                2,
                f"Filter characters: {filter_text}  (Esc to clear)",
                _pair(PAIR_ALWAYS),
            )
            list_top += 2
        else:
            _safe_addstr(
                stdscr,
                list_top,
                2,
                "Choose a category (press / to filter existing characters):",
                _pair(PAIR_DIM),
            )
            list_top += 1

        list_height = max(3, height - list_top - 3)
        scroll = 0
        if cursor >= list_height:
            scroll = cursor - list_height + 1

        for idx in range(scroll, min(len(options), scroll + list_height)):
            y = list_top + (idx - scroll)
            kind, label = options[idx]
            selected = idx == cursor
            prefix = "▸ " if selected else "  "
            if kind == "always":
                text = f"{prefix}[★] {label}"
                attr = _pair(PAIR_ALWAYS, curses.A_BOLD if selected else 0)
            elif kind == "new":
                text = f"{prefix}{label}"
                attr = _pair(PAIR_ENABLED, curses.A_BOLD if selected else 0)
            else:
                text = f"{prefix}    {label}"
                attr = curses.A_BOLD if selected else 0
            if selected:
                _fill_line(stdscr, y, curses.A_REVERSE)
                attr = curses.A_REVERSE | curses.A_BOLD
            _safe_addstr(stdscr, y, 2, text, attr)

        if wizard_mode:
            footer = "↑/↓ or j/k: Move | Enter: Select | /: Filter | n: New Char | s: Skip | Esc/q: Exit Wizard"
        else:
            footer = "↑/↓ or j/k: Move | Enter: Select | /: Filter | n: New Char | Esc/q: Cancel"
        _safe_addstr(stdscr, height - 2, 2, footer, _pair(PAIR_DIM, curses.A_DIM))
        stdscr.refresh()

        key = _read_key(stdscr)
        if key == curses.KEY_RESIZE:
            continue
        if key in (curses.KEY_UP, "k"):
            cursor = max(0, cursor - 1)
        elif key in (curses.KEY_DOWN, "j"):
            cursor = min(len(options) - 1, cursor + 1)
        elif key == curses.KEY_PPAGE:
            cursor = max(0, cursor - list_height)
        elif key == curses.KEY_NPAGE:
            cursor = min(len(options) - 1, cursor + list_height)
        elif key == "g":
            cursor = 0
        elif key == "G":
            cursor = max(0, len(options) - 1)
        elif key == "ESC":
            if filter_text:
                filter_text = ""
                cursor = 0
            else:
                return "quit" if wizard_mode else "cancelled"
        elif key in ("\x11", "q", "Q"):  # Ctrl+Q or q
            return "quit" if wizard_mode else "cancelled"
        elif key in ("\x13", "s", "S") and wizard_mode:  # Ctrl+S or s
            return "skipped"
        elif key == "/":
            new_filter = _prompt_text(
                stdscr,
                "Filter Characters",
                "Filter existing characters (empty to clear):",
                "Filter:",
                initial=filter_text,
                allow_empty=True,
            )
            if new_filter is not None:
                filter_text = new_filter
                cursor = 2 if len(chars) > 0 else 0
        elif key in ("\x0e", "n", "N"):  # Ctrl+N or n
            new_name = _prompt_text(
                stdscr,
                "New Character",
                f"Create a character for {mod.mod_id}:",
                "Character Name:",
            )
            if new_name:
                assign_mod(
                    state,
                    mod.mod_id,
                    new_name,
                    auto_enable_always_on=not defer_enable,
                    sync=not defer_enable,
                )
                return "assigned"
        elif key == "BACKSPACE":
            if filter_text:
                filter_text = filter_text[:-1]
                cursor = 0
        elif key == "ENTER":
            kind, label = options[cursor]
            if kind == "always":
                assign_mod(
                    state,
                    mod.mod_id,
                    ALWAYS_ON,
                    auto_enable_always_on=not defer_enable,
                    sync=not defer_enable,
                )
                return "assigned"
            if kind == "new":
                new_name = _prompt_text(
                    stdscr,
                    "New Character",
                    f"Create a character for {mod.mod_id}:",
                    "Character Name:",
                    initial=filter_text,
                )
                if new_name:
                    assign_mod(
                        state,
                        mod.mod_id,
                        new_name,
                        auto_enable_always_on=not defer_enable,
                        sync=not defer_enable,
                    )
                    return "assigned"
            else:
                assign_mod(
                    state,
                    mod.mod_id,
                    label,
                    auto_enable_always_on=not defer_enable,
                    sync=not defer_enable,
                )
                return "assigned"


def run_assignment_wizard(
    stdscr: curses.window,
    state: AppState,
    config_path: Path | None,
    *,
    defer_enable: bool = True,
    include_store: bool = False,
) -> list[str]:
    """Assign all currently unassigned mods interactively. Returns assigned mod IDs."""
    pending = unassigned_mods(state)
    total = len(pending)
    assigned_ids: list[str] = []
    for idx, mod in enumerate(pending, start=1):
        outcome = prompt_assign_mod(
            stdscr,
            state,
            mod,
            progress_label=f"{idx}/{total}",
            wizard_mode=True,
            defer_enable=defer_enable,
        )
        if outcome == "assigned":
            assigned_ids.append(mod.mod_id)
        save_state(state, config_path, include_store=include_store)
        if outcome == "quit":
            break
    return assigned_ids


def review_new_mods(
    stdscr: curses.window,
    state: AppState,
    new_mod_ids: list[str],
    config_path: Path | None,
    *,
    include_store: bool = False,
) -> tuple[list[str], list[str], SyncResult] | None:
    """Show newly added mods organized by character to review & enable before symlinking.

    Defaults to enabling all new mods subject to at most 1 enabled per character.
    Nothing is enabled or symlinked (and no existing active mods are disabled) until
    confirmed with Enter. Pressing Esc/q cancels enabling.
    """
    eligible_ids = [
        mid for mid in dict.fromkeys(new_mod_ids)
        if mid in state.mods and not state.mods[mid].is_unassigned
    ]
    if not eligible_ids:
        return None

    eligible_set = set(eligible_ids)
    staged = default_staged_enable_set(state, eligible_ids)

    existing_active_by_char: dict[str, str] = {}
    for mod in state.mods.values():
        if (
            mod.mod_id not in eligible_set
            and mod.enabled
            and not mod.is_always_on
            and not mod.is_unassigned
            and mod.category is not None
        ):
            existing_active_by_char[mod.category] = mod.mod_id

    grouped: dict[str, list[ModEntry]] = {}
    for mid in eligible_ids:
        mod = state.mods[mid]
        assert mod.category is not None
        grouped.setdefault(mod.category, []).append(mod)

    ordered_keys: list[str] = []
    if ALWAYS_ON in grouped:
        ordered_keys.append(ALWAYS_ON)
    ordered_keys.extend(sorted((k for k in grouped if k != ALWAYS_ON), key=str.casefold))

    rows: list[DisplayRow] = []
    for gkey in ordered_keys:
        gmods = sorted(grouped[gkey], key=lambda m: (m.name.casefold(), m.author.casefold()))
        glabel = "★ Always On" if gkey == ALWAYS_ON else gkey
        rows.append(
            DisplayRow(
                kind="group",
                group_key=gkey,
                label=glabel,
                total_count=len(gmods),
            )
        )
        for m in gmods:
            rows.append(
                DisplayRow(
                    kind="mod",
                    group_key=gkey,
                    label=m.name,
                    mod_id=m.mod_id,
                )
            )

    cursor = 0
    for idx, r in enumerate(rows):
        if r.kind == "mod":
            cursor = idx
            break
    scroll = 0

    while True:
        stdscr.erase()
        height, width = stdscr.getmaxyx()

        title = f"Enable New Mods ({len(staged)}/{len(eligible_ids)} selected)"
        _safe_addstr(stdscr, 1, 2, title, _pair(PAIR_HEADER, curses.A_BOLD))
        _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
        _safe_addstr(
            stdscr,
            3,
            2,
            "Review newly added mods by character (only 1 per character; nothing applied until Enter):",
            _pair(PAIR_DIM),
        )

        list_top = 5
        list_height = max(2, height - list_top - 3)
        if cursor < scroll:
            scroll = cursor
        elif cursor >= scroll + list_height:
            scroll = cursor - list_height + 1

        for i in range(scroll, min(len(rows), scroll + list_height)):
            y = list_top + (i - scroll)
            row = rows[i]
            selected = i == cursor
            if selected:
                _fill_line(stdscr, y, curses.A_REVERSE)

            if row.kind == "group":
                if row.group_key == ALWAYS_ON:
                    active_in_group = sum(
                        1 for m in grouped[row.group_key] if m.mod_id in staged
                    )
                    g_attr = _pair(PAIR_ALWAYS, curses.A_BOLD)
                else:
                    active_in_group = sum(
                        1 for m in grouped[row.group_key] if m.mod_id in staged
                    )
                    g_attr = _pair(PAIR_HEADER, curses.A_BOLD)
                if selected:
                    g_attr = curses.A_REVERSE | curses.A_BOLD
                _safe_addstr(
                    stdscr,
                    y,
                    2,
                    f"▾ {row.label} ({active_in_group}/{row.total_count} staged)",
                    g_attr,
                )
            else:
                assert row.mod_id is not None
                mod = state.mods[row.mod_id]
                is_on = mod.mod_id in staged
                badge = "[●]" if is_on else "[ ]"
                conflict_note = ""
                if not mod.is_always_on and mod.category in existing_active_by_char:
                    other_id = existing_active_by_char[mod.category]
                    if is_on:
                        conflict_note = f"  [replaces {other_id}]"
                    else:
                        conflict_note = f"  (active: {other_id})"
                meta = f"by {mod.author}{conflict_note}"
                if selected:
                    _safe_addstr(
                        stdscr,
                        y,
                        2,
                        f"  {badge} {mod.name}  {meta}",
                        curses.A_REVERSE | curses.A_BOLD,
                    )
                else:
                    badge_attr = (
                        _pair(PAIR_ENABLED, curses.A_BOLD)
                        if is_on
                        else _pair(PAIR_DIM, curses.A_DIM)
                    )
                    _safe_addstr(stdscr, y, 4, badge, badge_attr)
                    _safe_addstr(stdscr, y, 8, mod.name, curses.A_BOLD if is_on else 0)
                    meta_attr = (
                        _pair(PAIR_ALWAYS, curses.A_BOLD)
                        if (is_on and not mod.is_always_on and mod.category in existing_active_by_char)
                        else _pair(PAIR_DIM, curses.A_DIM)
                    )
                    _safe_addstr(stdscr, y, 8 + len(mod.name) + 2, meta, meta_attr)

        _safe_addstr(
            stdscr,
            height - 2,
            2,
            "Space: Toggle | a: Toggle all | Enter: Confirm & Apply | Esc/q: Skip enabling",
            _pair(PAIR_DIM, curses.A_DIM),
        )
        stdscr.refresh()

        key = _read_key(stdscr)
        if key == curses.KEY_RESIZE:
            continue
        if key in ("ESC", "q", "Q"):
            return None
        if key in (curses.KEY_UP, "k"):
            cursor = max(0, cursor - 1)
        elif key in (curses.KEY_DOWN, "j"):
            cursor = min(len(rows) - 1, cursor + 1)
        elif key == curses.KEY_PPAGE:
            cursor = max(0, cursor - list_height)
        elif key == curses.KEY_NPAGE:
            cursor = min(len(rows) - 1, cursor + list_height)
        elif key == "g":
            cursor = 0
        elif key == "G":
            cursor = max(0, len(rows) - 1)
        elif key == " ":
            row = rows[cursor]
            if row.kind == "mod" and row.mod_id:
                toggle_staged_mod(state, staged, row.mod_id)
        elif key in ("a", "A"):
            staged = toggle_all_staged_mods(state, eligible_ids, staged)
        elif key == "ENTER":
            enabled_ids, disabled_others, sync = apply_new_mod_selections(state, staged)
            save_state(state, config_path, include_store=include_store)
            return enabled_ids, disabled_others, sync


def _show_help(stdscr: curses.window) -> None:
    """Display keybindings overlay until any key is pressed."""
    lines = [
        ("Navigation", [
            ("↑ / ↓ or j / k", "Move cursor up / down"),
            ("PgUp / PgDn", "Scroll by page"),
            ("[ / ]", "Jump to previous / next group"),
            ("g / G", "Jump to top / bottom"),
        ]),
        ("Mod Actions", [
            ("Space or Enter", "Toggle mod on/off (or collapse group on header)"),
            ("a", "Assign / reassign mod to character or Always On"),
            ("e", "Edit / rename current Character or Author group"),
            ("x", "Remove selected mod from store (moves to .backups)"),
            ("Tab or v", "Switch between By Character and By Author view"),
            ("/", "Filter mods by name, author, or character"),
            ("Esc", "Clear active filter"),
        ]),
        ("GameBanana & Backups", [
            ("d", "Download one or many mods in parallel from GameBanana"),
            ("i", "Import local archive(s) or mod folder(s) from disk"),
            ("u / U", "Check selected mod / all tracked mods for updates"),
            ("b", "View and clean mod backups in .backups"),
        ]),
        ("Library & Config", [
            ("m", "Switch game or add a new game config"),
            ("r", "Rescan store folder for new or removed mods"),
            ("w", "Run assignment wizard for any unassigned mods"),
            ("s", "Settings (folder paths & archive extractors)"),
            ("q", "Quit"),
        ]),
    ]

    stdscr.erase()
    height, width = stdscr.getmaxyx()
    _safe_addstr(stdscr, 1, 2, "tmod — Keybindings", _pair(PAIR_HEADER, curses.A_BOLD))
    _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))

    y = 4
    for section, bindings in lines:
        if y >= height - 3:
            break
        _safe_addstr(stdscr, y, 2, section, _pair(PAIR_ALWAYS, curses.A_BOLD))
        y += 1
        for key_label, desc in bindings:
            if y >= height - 3:
                break
            _safe_addstr(stdscr, y, 4, f"{key_label:<18} {desc}")
            y += 1
        y += 1

    _safe_addstr(stdscr, height - 2, 2, "Press any key to return...", _pair(PAIR_DIM, curses.A_DIM))
    stdscr.refresh()
    _read_key(stdscr)


def _format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def _format_ts(ts: int | float) -> str:
    if ts <= 0:
        return "unknown"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _draw_busy(stdscr: curses.window, title: str, message: str) -> None:
    stdscr.erase()
    height, width = stdscr.getmaxyx()
    _safe_addstr(stdscr, 1, 2, title, _pair(PAIR_HEADER, curses.A_BOLD))
    _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
    _safe_addstr(stdscr, 5, 2, message, _pair(PAIR_ALWAYS, curses.A_BOLD))
    _safe_addstr(stdscr, height - 2, 2, "Please wait...", _pair(PAIR_DIM, curses.A_DIM))
    stdscr.refresh()


def _show_message(stdscr: curses.window, title: str, message: str, is_error: bool = False) -> None:
    stdscr.erase()
    height, width = stdscr.getmaxyx()
    _safe_addstr(stdscr, 1, 2, title, _pair(PAIR_ERROR if is_error else PAIR_HEADER, curses.A_BOLD))
    _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
    _safe_addstr(stdscr, 4, 2, message, _pair(PAIR_ERROR if is_error else 0))
    _safe_addstr(stdscr, height - 2, 2, "Press any key to continue...", _pair(PAIR_DIM, curses.A_DIM))
    stdscr.refresh()
    _read_key(stdscr)


def _pick_gb_files(
    stdscr: curses.window,
    info: GBModInfo,
    highlight_newer_than: int = 0,
    installed_file_id: int = 0,
    header_prefix: str = "",
) -> list[GBFile]:
    """Interactive multi-select picker for downloadable files on a GameBanana mod."""
    if not info.files:
        _show_message(stdscr, info.name, "No downloadable files found on this mod page.", is_error=True)
        return []

    show_archived = all(f.archived for f in info.files)
    selected_ids: set[int] = set()
    cursor = 0
    scroll = 0

    while True:
        visible = [f for f in info.files if show_archived or not f.archived]
        if not visible:
            visible = list(info.files)

        if cursor >= len(visible):
            cursor = max(0, len(visible) - 1)

        stdscr.erase()
        height, width = stdscr.getmaxyx()
        _safe_addstr(
            stdscr,
            1,
            2,
            f"{header_prefix}GameBanana: {info.name}  by {info.author}",
            _pair(PAIR_HEADER, curses.A_BOLD),
        )
        _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
        _safe_addstr(
            stdscr,
            3,
            2,
            "Select file(s) to download (Space to multi-select, Enter to confirm):",
            _pair(PAIR_DIM),
        )

        list_top = 5
        list_height = max(2, height - list_top - 3)
        if cursor < scroll:
            scroll = cursor
        elif cursor >= scroll + list_height:
            scroll = cursor - list_height + 1

        for idx in range(scroll, min(len(visible), scroll + list_height)):
            y = list_top + (idx - scroll)
            f = visible[idx]
            is_cur = idx == cursor
            checked = "[x]" if f.file_id in selected_ids else "[ ]"
            tags: list[str] = []
            if highlight_newer_than and not f.archived and f.date_added > highlight_newer_than:
                tags.append("NEW")
            if installed_file_id and f.file_id == installed_file_id:
                tags.append("INSTALLED")
            if f.archived:
                tags.append("ARCHIVED")
            tag_str = f" [{' '.join(tags)}]" if tags else ""
            desc = f" — {f.description}" if f.description else ""
            line = f"{checked} {f.filename}  ({_format_size(f.size_bytes)}, {_format_ts(f.date_added)}){tag_str}{desc}"

            if is_cur:
                _fill_line(stdscr, y, curses.A_REVERSE)
                _safe_addstr(stdscr, y, 2, line, curses.A_REVERSE | curses.A_BOLD)
            elif "NEW" in tags:
                _safe_addstr(stdscr, y, 2, line, _pair(PAIR_ENABLED, curses.A_BOLD))
            elif f.archived:
                _safe_addstr(stdscr, y, 2, line, _pair(PAIR_DIM, curses.A_DIM))
            else:
                _safe_addstr(stdscr, y, 2, line)

        arch_hint = "Hide archived" if show_archived else "Show archived"
        _safe_addstr(
            stdscr,
            height - 2,
            2,
            f"Space: Toggle | Enter: Download ({len(selected_ids)} selected, or current) | h: {arch_hint} | Esc: Cancel",
            _pair(PAIR_DIM, curses.A_DIM),
        )
        stdscr.refresh()

        key = _read_key(stdscr)
        if key == curses.KEY_RESIZE:
            continue
        if key == "ESC":
            return []
        if key in (curses.KEY_UP, "k"):
            cursor = max(0, cursor - 1)
        elif key in (curses.KEY_DOWN, "j"):
            cursor = min(len(visible) - 1, cursor + 1)
        elif key in ("h", "H"):
            show_archived = not show_archived
            cursor = 0
            scroll = 0
        elif key == " ":
            fid = visible[cursor].file_id
            if fid in selected_ids:
                selected_ids.remove(fid)
            else:
                selected_ids.add(fid)
        elif key == "ENTER":
            if not selected_ids:
                return [visible[cursor]]
            return [f for f in visible if f.file_id in selected_ids]


def _prompt_choice(
    stdscr: curses.window,
    title: str,
    heading: str,
    subtitle: str,
    options: list[tuple[str, str]],
) -> str | None:
    """Render a reusable choice dialog supporting ↑/↓ and j/k. Returns key or None on Esc/q."""
    cursor = 0
    while True:
        stdscr.erase()
        height, width = stdscr.getmaxyx()
        _safe_addstr(stdscr, 1, 2, title, _pair(PAIR_ALWAYS, curses.A_BOLD))
        _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
        _safe_addstr(stdscr, 4, 2, heading, _pair(PAIR_ERROR, curses.A_BOLD))
        _safe_addstr(stdscr, 5, 2, subtitle)

        for idx, (_, label) in enumerate(options):
            y = 7 + idx
            if idx == cursor:
                _fill_line(stdscr, y, curses.A_REVERSE)
                _safe_addstr(stdscr, y, 2, f"▸ {label}", curses.A_REVERSE | curses.A_BOLD)
            else:
                _safe_addstr(stdscr, y, 2, f"  {label}")

        _safe_addstr(
            stdscr,
            height - 2,
            2,
            "↑/↓ or j/k: Move | Enter: Confirm | Esc/q: Cancel",
            _pair(PAIR_DIM, curses.A_DIM),
        )
        stdscr.refresh()
        key = _read_key(stdscr)
        if key == curses.KEY_RESIZE:
            continue
        if key in ("ESC", "q", "Q"):
            return None
        if key in (curses.KEY_UP, "k"):
            cursor = max(0, cursor - 1)
        elif key in (curses.KEY_DOWN, "j"):
            cursor = min(len(options) - 1, cursor + 1)
        elif key == "ENTER":
            return options[cursor][0]


def _resolve_collision(
    stdscr: curses.window,
    author: str,
    mod_name: str,
) -> Literal["backup_replace", "rename", "cancel"]:
    """Notify user of an existing folder collision and let them choose how to proceed."""
    choice = _prompt_choice(
        stdscr,
        "Mod Name Collision",
        f"A mod already exists at: {author}/{mod_name}",
        "Choose how to handle this collision:",
        [
            ("backup_replace", "Backup existing mod to .backups and replace"),
            ("rename", "Enter a different folder name for the new download"),
            ("cancel", "Skip / cancel this download"),
        ],
    )
    return choice if choice is not None else "cancel"  # type: ignore[return-value]


def _show_extractor_settings(
    stdscr: curses.window,
    common: CommonConfig,
    config_dir: Path | None,
    persist: bool = True,
) -> None:
    """Display detected archive extractors and allow re-detection."""
    while True:
        stdscr.erase()
        height, width = stdscr.getmaxyx()
        _safe_addstr(
            stdscr,
            1,
            2,
            "Archive Extractors Configuration",
            _pair(PAIR_HEADER, curses.A_BOLD),
        )
        _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))

        y = 4
        for fmt in ("7z", "rar", "zip"):
            val = common.extractors.get(fmt) or "(not found — install 7zz or unar)"
            attr = _pair(PAIR_ENABLED) if common.extractors.get(fmt) else _pair(PAIR_ERROR)
            _safe_addstr(stdscr, y, 2, f".{fmt:<4} -> {val}", attr)
            y += 1

        _safe_addstr(
            stdscr,
            height - 2,
            2,
            "r: Re-detect extractors (7zz, unar, 7z, unrar, unzip) | Esc/q: Back",
            _pair(PAIR_DIM, curses.A_DIM),
        )
        stdscr.refresh()
        key = _read_key(stdscr)
        if key in ("ESC", "q", "Q", "ENTER"):
            return
        if key in ("r", "R"):
            common.extractors = detect_extractors()
            common.extractors_checked = True
            if persist:
                save_common_config(common, config_dir)


def _prompt_multi_urls(stdscr: curses.window) -> list[str]:
    """Multi-line URL input box.

    Enter on a non-empty line opens a new line for pasting another URL.
    Enter on an empty line (twice consecutively) or Ctrl+D starts downloading.
    """
    lines: list[str] = [""]
    row = 0
    scroll = 0
    error = ""
    pending_key: int | str | None = None

    while True:
        if pending_key is not None:
            key: int | str = pending_key
            pending_key = None
        else:
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            _safe_addstr(
                stdscr,
                1,
                2,
                "Download from GameBanana (Batch / Single)",
                _pair(PAIR_HEADER, curses.A_BOLD),
            )
            _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
            _safe_addstr(
                stdscr,
                4,
                2,
                "Paste one or more GameBanana mod URLs (Enter = new line, Enter twice = download):",
            )

            box_top = 6
            box_height = max(3, height - 10)
            if row < scroll:
                scroll = row
            elif row >= scroll + box_height:
                scroll = row - box_height + 1

            for idx in range(scroll, min(len(lines), scroll + box_height)):
                y = box_top + (idx - scroll)
                prefix = f"{idx + 1:>2}. "
                text = lines[idx]
                avail = max(10, width - 8)
                if idx == row:
                    shown = text[-(avail - 1) :] if len(text) >= avail - 1 else text
                    _safe_addstr(stdscr, y, 2, f"{prefix}{shown}_", _pair(PAIR_HEADER, curses.A_BOLD))
                else:
                    _safe_addstr(stdscr, y, 2, f"{prefix}{text}")

            non_empty_count = sum(len(ln.split()) for ln in lines if ln.strip())
            if error:
                _safe_addstr(stdscr, height - 4, 2, error, _pair(PAIR_ERROR, curses.A_BOLD))
            else:
                _safe_addstr(
                    stdscr,
                    height - 4,
                    2,
                    f"URLs queued: {non_empty_count}",
                    _pair(PAIR_ENABLED if non_empty_count else PAIR_DIM),
                )

            _safe_addstr(
                stdscr,
                height - 2,
                2,
                "Enter: New line | Enter x2 (empty line) / Ctrl+D: Download | ↑/↓: Line | Esc: Cancel",
                _pair(PAIR_DIM, curses.A_DIM),
            )
            stdscr.refresh()
            key = _read_key(stdscr)

        if key == curses.KEY_RESIZE:
            continue
        if key == "ESC":
            return []
        if key == "\x04":  # Ctrl+D
            urls = [tok for ln in lines for tok in ln.split() if tok.strip()]
            if not urls:
                error = "Paste at least one GameBanana URL first."
                continue
            return urls
        if key == curses.KEY_UP:
            row = max(0, row - 1)
            error = ""
        elif key == curses.KEY_DOWN:
            row = min(len(lines) - 1, row + 1)
            error = ""
        elif key == "BACKSPACE":
            error = ""
            if lines[row]:
                lines[row] = lines[row][:-1]
            elif row > 0:
                lines.pop(row)
                row -= 1
        elif key == "ENTER":
            error = ""
            if lines[row].strip():
                row += 1
                lines.insert(row, "")
            else:
                # Peek briefly to avoid premature submit during multi-line clipboard pastes with blank lines.
                stdscr.timeout(25)
                try:
                    nxt = _read_key(stdscr)
                except curses.error:
                    nxt = None
                finally:
                    stdscr.timeout(-1)
                if nxt is not None:
                    pending_key = nxt
                    continue
                urls = [tok for ln in lines for tok in ln.split() if tok.strip()]
                if not urls:
                    error = "Paste at least one GameBanana URL first."
                    continue
                return urls
        elif isinstance(key, str) and key.isprintable():
            error = ""
            lines[row] += key


@dataclass
class _DownloadJob:
    idx: int
    info: GBModInfo
    gb_file: GBFile
    author: str
    mod_name: str
    replace_existing: bool


@dataclass
class _DownloadOutcome:
    job: _DownloadJob
    tmp_dir: Path | None
    staged_mod: Path | None
    backup_path: Path | None = None
    error: str = ""


def _draw_parallel_progress(
    stdscr: curses.window,
    jobs: list[_DownloadJob],
    status_map: dict[int, str],
    done_count: int,
) -> None:
    stdscr.erase()
    height, width = stdscr.getmaxyx()
    _safe_addstr(
        stdscr,
        1,
        2,
        f"Downloading & Extracting in Parallel ({done_count}/{len(jobs)} finished)",
        _pair(PAIR_HEADER, curses.A_BOLD),
    )
    _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))

    max_rows = max(1, height - 6)
    for idx, job in enumerate(jobs[:max_rows]):
        y = 4 + idx
        st = status_map.get(job.idx, "Queued...")
        attr = _pair(PAIR_ENABLED) if st.startswith("Ready") or st.startswith("Installed") else (
            _pair(PAIR_ERROR) if st.startswith("Failed") else _pair(PAIR_ALWAYS)
        )
        _safe_addstr(stdscr, y, 2, f"{job.author}/{job.mod_name}: {st}", attr)

    if len(jobs) > max_rows:
        _safe_addstr(
            stdscr,
            4 + max_rows,
            2,
            f"... and {len(jobs) - max_rows} more",
            _pair(PAIR_DIM, curses.A_DIM),
        )

    _safe_addstr(
        stdscr,
        height - 2,
        2,
        "Character assignment prompts will open as each download finishes...",
        _pair(PAIR_DIM, curses.A_DIM),
    )
    stdscr.refresh()


def _pick_import_items(
    stdscr: curses.window,
    base_dir: Path,
    items: list[Path],
) -> list[Path]:
    """Multi-select picker for local archives and mod folders inside base_dir."""
    selected: set[int] = set()
    cursor = 0
    scroll = 0

    while True:
        stdscr.erase()
        height, width = stdscr.getmaxyx()
        _safe_addstr(
            stdscr,
            1,
            2,
            f"Import Local Mods — {base_dir}",
            _pair(PAIR_HEADER, curses.A_BOLD),
        )
        _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
        _safe_addstr(
            stdscr,
            3,
            2,
            "Select archive(s) or folder(s) to import (Space to multi-select, a to toggle all):",
            _pair(PAIR_DIM),
        )

        list_top = 5
        list_height = max(2, height - list_top - 3)
        if cursor < scroll:
            scroll = cursor
        elif cursor >= scroll + list_height:
            scroll = cursor - list_height + 1

        for idx in range(scroll, min(len(items), scroll + list_height)):
            y = list_top + (idx - scroll)
            item = items[idx]
            is_cur = idx == cursor
            checked = "[x]" if idx in selected else "[ ]"
            kind_tag = "[DIR]" if item.is_dir() else "[ARC]"
            extra = ""
            if item.is_file():
                try:
                    extra = f"  ({_format_size(item.stat().st_size)})"
                except OSError:
                    pass
            line = f"{checked} {kind_tag} {item.name}{extra}"
            if is_cur:
                _fill_line(stdscr, y, curses.A_REVERSE)
                _safe_addstr(stdscr, y, 2, line, curses.A_REVERSE | curses.A_BOLD)
            elif item.is_dir():
                _safe_addstr(stdscr, y, 2, line, _pair(PAIR_HEADER))
            else:
                _safe_addstr(stdscr, y, 2, line)

        _safe_addstr(
            stdscr,
            height - 2,
            2,
            f"Space: Toggle | a: All/None | Enter: Import ({len(selected)} selected, or current) | Esc: Cancel",
            _pair(PAIR_DIM, curses.A_DIM),
        )
        stdscr.refresh()

        key = _read_key(stdscr)
        if key == curses.KEY_RESIZE:
            continue
        if key in ("ESC", "q", "Q"):
            return []
        if key in (curses.KEY_UP, "k"):
            cursor = max(0, cursor - 1)
        elif key in (curses.KEY_DOWN, "j"):
            cursor = min(len(items) - 1, cursor + 1)
        elif key == curses.KEY_PPAGE:
            cursor = max(0, cursor - list_height)
        elif key == curses.KEY_NPAGE:
            cursor = min(len(items) - 1, cursor + list_height)
        elif key == " ":
            if cursor in selected:
                selected.remove(cursor)
            else:
                selected.add(cursor)
        elif key in ("a", "A"):
            if len(selected) == len(items):
                selected.clear()
            else:
                selected = set(range(len(items)))
        elif key == "ENTER":
            if not selected:
                return [items[cursor]]
            return [items[i] for i in sorted(selected)]


def prompt_pick_author(
    stdscr: curses.window,
    state: AppState,
    item_label: str,
    progress_label: str = "",
    default_author: str = "",
) -> str | None:
    """Interactive picker to choose an existing author or type a new one (no auto-match)."""
    filter_text = ""
    initial_authors = known_authors(state)
    cursor = 0
    if default_author and default_author in initial_authors:
        cursor = 1 + initial_authors.index(default_author)

    while True:
        authors = known_authors(state)
        if filter_text:
            needle = filter_text.casefold()
            authors = [a for a in authors if needle in a.casefold()]

        options: list[tuple[str, str]] = [("new", "+ Create new author...")]
        for auth in authors:
            options.append(("author", auth))

        if cursor >= len(options):
            cursor = max(0, len(options) - 1)

        stdscr.erase()
        height, width = stdscr.getmaxyx()
        header = "Select Author for Import"
        if progress_label:
            header = f"Select Author for Import ({progress_label})"
        _safe_addstr(stdscr, 1, 2, header, _pair(PAIR_HEADER, curses.A_BOLD))
        _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
        _safe_addstr(stdscr, 4, 2, f"Item: {item_label}", curses.A_BOLD)

        list_top = 6
        if filter_text:
            _safe_addstr(
                stdscr,
                list_top,
                2,
                f"Filter authors: {filter_text}  (Esc to clear)",
                _pair(PAIR_ALWAYS),
            )
            list_top += 2
        else:
            _safe_addstr(
                stdscr,
                list_top,
                2,
                "Choose an existing author or create a new one (press / to filter):",
                _pair(PAIR_DIM),
            )
            list_top += 1

        list_height = max(3, height - list_top - 3)
        scroll = 0
        if cursor >= list_height:
            scroll = cursor - list_height + 1

        for idx in range(scroll, min(len(options), scroll + list_height)):
            y = list_top + (idx - scroll)
            kind, label = options[idx]
            selected = idx == cursor
            prefix = "▸ " if selected else "  "
            if kind == "new":
                text = f"{prefix}{label}"
                attr = _pair(PAIR_ENABLED, curses.A_BOLD if selected else 0)
            else:
                text = f"{prefix}  {label}"
                attr = curses.A_BOLD if selected else 0
            if selected:
                _fill_line(stdscr, y, curses.A_REVERSE)
                attr = curses.A_REVERSE | curses.A_BOLD
            _safe_addstr(stdscr, y, 2, text, attr)

        _safe_addstr(
            stdscr,
            height - 2,
            2,
            "↑/↓ or j/k: Move | Enter: Select | /: Filter | n: New Author | Esc/q: Skip item",
            _pair(PAIR_DIM, curses.A_DIM),
        )
        stdscr.refresh()

        key = _read_key(stdscr)
        if key == curses.KEY_RESIZE:
            continue
        if key in (curses.KEY_UP, "k"):
            cursor = max(0, cursor - 1)
        elif key in (curses.KEY_DOWN, "j"):
            cursor = min(len(options) - 1, cursor + 1)
        elif key == curses.KEY_PPAGE:
            cursor = max(0, cursor - list_height)
        elif key == curses.KEY_NPAGE:
            cursor = min(len(options) - 1, cursor + list_height)
        elif key == "g":
            cursor = 0
        elif key == "G":
            cursor = max(0, len(options) - 1)
        elif key == "ESC":
            if filter_text:
                filter_text = ""
                cursor = 0
            else:
                return None
        elif key in ("q", "Q"):
            return None
        elif key == "/":
            new_filter = _prompt_text(
                stdscr,
                "Filter Authors",
                "Filter existing authors (empty to clear):",
                "Filter:",
                initial=filter_text,
                allow_empty=True,
            )
            if new_filter is not None:
                filter_text = new_filter
                cursor = 1 if authors else 0
        elif key in ("\x0e", "n", "N"):
            new_author = _prompt_text(
                stdscr,
                "New Author",
                f"Enter author name for {item_label}:",
                "Author Name:",
                initial=filter_text,
            )
            if new_author:
                sanitized = sanitize_folder_name(new_author, "")
                if sanitized and sanitized != ".backups":
                    return sanitized
                _show_message(
                    stdscr,
                    "Invalid Author Name",
                    f"'{new_author}' cannot be used as an author folder name.",
                    is_error=True,
                )
        elif key == "ENTER":
            kind, label = options[cursor]
            if kind == "new":
                new_author = _prompt_text(
                    stdscr,
                    "New Author",
                    f"Enter author name for {item_label}:",
                    "Author Name:",
                    initial=filter_text,
                )
                if new_author:
                    sanitized = sanitize_folder_name(new_author, "")
                    if sanitized and sanitized != ".backups":
                        return sanitized
                    _show_message(
                        stdscr,
                        "Invalid Author Name",
                        f"'{new_author}' cannot be used as an author folder name.",
                        is_error=True,
                    )
            else:
                return label


class MainTUI:
    """Main interactive TUI browser for managing mods."""

    def __init__(
        self,
        stdscr: curses.window,
        state: AppState,
        config_path: Path | None,
        *,
        common: CommonConfig | None = None,
        game_name: str = "",
        config_dir: Path | None = None,
        multi_game_enabled: bool = True,
    ) -> None:
        self.stdscr = stdscr
        self.state = state
        self.config_path = config_path
        self.common = common or CommonConfig()
        self.game_name = game_name
        self.config_dir = config_dir
        self.multi_game_enabled = multi_game_enabled
        self.view_mode: ViewMode = "character"
        self.filter_text: str = ""
        self.collapsed_groups: set[str] = set()
        self.cursor: int = 0
        self.scroll: int = 0
        self.status_msg: str = "Ready."
        self.status_is_warn: bool = False
        self.available_updates: dict[str, UpdateCheckResult] = {}

    def _save_common(self) -> None:
        if self.multi_game_enabled:
            save_common_config(self.common, self.config_dir)

    def _save_game(self) -> None:
        save_state(self.state, self.config_path, include_store=not self.multi_game_enabled)

    def _build_rows(self) -> list[DisplayRow]:
        needle = self.filter_text.casefold().strip()
        mods = list(self.state.mods.values())
        if needle:
            mods = [
                m
                for m in mods
                if needle in m.name.casefold()
                or needle in m.author.casefold()
                or (m.category and m.category != ALWAYS_ON and needle in m.category.casefold())
                or (m.is_always_on and "always on".startswith(needle))
            ]

        grouped: dict[str, list[ModEntry]] = {}
        if self.view_mode == "character":
            for mod in mods:
                key = mod.category if mod.category is not None else "__unassigned__"
                grouped.setdefault(key, []).append(mod)

            ordered_keys: list[str] = []
            if ALWAYS_ON in grouped:
                ordered_keys.append(ALWAYS_ON)
            char_keys = sorted(
                (k for k in grouped if k not in (ALWAYS_ON, "__unassigned__")),
                key=str.casefold,
            )
            ordered_keys.extend(char_keys)
            if "__unassigned__" in grouped:
                ordered_keys.append("__unassigned__")
        else:
            for mod in mods:
                grouped.setdefault(mod.author, []).append(mod)
            ordered_keys = sorted(grouped, key=str.casefold)

        rows: list[DisplayRow] = []
        for gkey in ordered_keys:
            group_mods = sorted(
                grouped[gkey],
                key=lambda m: (m.name.casefold(), m.author.casefold()),
            )
            active_count = sum(1 for m in group_mods if m.enabled)
            total_count = len(group_mods)
            is_collapsed = gkey in self.collapsed_groups and not needle

            if self.view_mode == "character":
                if gkey == ALWAYS_ON:
                    glabel = "★ Always On"
                elif gkey == "__unassigned__":
                    glabel = "⚠ Unassigned"
                else:
                    glabel = gkey
            else:
                glabel = gkey

            rows.append(
                DisplayRow(
                    kind="group",
                    group_key=gkey,
                    label=glabel,
                    collapsed=is_collapsed,
                    active_count=active_count,
                    total_count=total_count,
                )
            )
            if not is_collapsed:
                for mod in group_mods:
                    rows.append(
                        DisplayRow(
                            kind="mod",
                            group_key=gkey,
                            label=mod.name,
                            mod_id=mod.mod_id,
                        )
                    )
        return rows

    def _set_status(self, msg: str, warn: bool = False) -> None:
        self.status_msg = msg
        self.status_is_warn = warn

    def _ensure_cursor_in_bounds(self, rows: list[DisplayRow], list_height: int) -> None:
        if not rows:
            self.cursor = 0
            self.scroll = 0
            return
        self.cursor = max(0, min(self.cursor, len(rows) - 1))
        if self.cursor < self.scroll:
            self.scroll = self.cursor
        elif self.cursor >= self.scroll + list_height:
            self.scroll = self.cursor - list_height + 1

    def _render(self, rows: list[DisplayRow]) -> int:
        self.stdscr.erase()
        height, width = self.stdscr.getmaxyx()

        total_mods = len(self.state.mods)
        active_mods = sum(1 for m in self.state.mods.values() if m.enabled)
        num_chars = len(self.state.known_characters())
        view_label = "By Character" if self.view_mode == "character" else "By Author"

        game_tag = f"[{self.game_name}] " if self.game_name else ""
        title = f"tmod {game_tag}[{view_label}]"
        stats = f"{active_mods}/{total_mods} active | {num_chars} chars"
        _safe_addstr(self.stdscr, 0, 1, title, _pair(PAIR_HEADER, curses.A_BOLD))
        if width > len(title) + len(stats) + 4:
            _safe_addstr(
                self.stdscr,
                0,
                width - len(stats) - 2,
                stats,
                _pair(PAIR_ENABLED if active_mods else PAIR_DIM),
            )

        paths_line = f"Store: {self.state.mods_store}  |  Loader: {self.state.mods_dir}"
        _safe_addstr(self.stdscr, 1, 1, paths_line, _pair(PAIR_DIM, curses.A_DIM))

        if self.filter_text:
            _safe_addstr(
                self.stdscr,
                2,
                1,
                f"Filter: {self.filter_text}  (Esc to clear)",
                _pair(PAIR_ALWAYS, curses.A_BOLD),
            )
        else:
            _safe_addstr(self.stdscr, 2, 1, "─" * max(10, width - 2), _pair(PAIR_DIM, curses.A_DIM))

        list_top = 3
        list_height = max(1, height - 5)
        self._ensure_cursor_in_bounds(rows, list_height)

        if not rows:
            empty_msg = (
                "No mods match your filter."
                if self.filter_text
                else "No mods found in store folder. Press [r] to rescan."
            )
            _safe_addstr(self.stdscr, list_top + 1, 3, empty_msg, _pair(PAIR_DIM, curses.A_DIM))
        else:
            for i in range(self.scroll, min(len(rows), self.scroll + list_height)):
                y = list_top + (i - self.scroll)
                row = rows[i]
                selected = i == self.cursor
                if selected:
                    _fill_line(self.stdscr, y, curses.A_REVERSE)

                if row.kind == "group":
                    arrow = "▸" if row.collapsed else "▾"
                    if self.view_mode == "character" and row.group_key == ALWAYS_ON:
                        g_attr = _pair(PAIR_ALWAYS, curses.A_BOLD)
                    elif self.view_mode == "character" and row.group_key == "__unassigned__":
                        g_attr = _pair(PAIR_ERROR, curses.A_BOLD)
                    else:
                        g_attr = _pair(PAIR_HEADER, curses.A_BOLD)
                    if selected:
                        g_attr = curses.A_REVERSE | curses.A_BOLD
                    text = f"{arrow} {row.label} ({row.active_count}/{row.total_count} active)"
                    _safe_addstr(self.stdscr, y, 1, text, g_attr)
                else:
                    assert row.mod_id is not None
                    mod = self.state.mods[row.mod_id]
                    badge = "[●]" if mod.enabled else "[ ]"
                    upd = self.available_updates.get(mod.mod_id)
                    upd_tag = " [↑ UPDATE]" if (upd and upd.has_update) else (" [GB]" if mod.source else "")
                    if self.view_mode == "character":
                        meta = f"by {mod.author}{upd_tag}"
                    else:
                        if mod.is_always_on:
                            meta = f"[Always On]{upd_tag}"
                        elif mod.is_unassigned:
                            meta = f"[Unassigned]{upd_tag}"
                        else:
                            meta = f"[{mod.category}]{upd_tag}"

                    if selected:
                        line = f"  {badge} {mod.name}  {meta}"
                        _safe_addstr(self.stdscr, y, 1, line, curses.A_REVERSE | curses.A_BOLD)
                    else:
                        badge_attr = (
                            _pair(PAIR_ENABLED, curses.A_BOLD)
                            if mod.enabled
                            else _pair(PAIR_DIM, curses.A_DIM)
                        )
                        _safe_addstr(self.stdscr, y, 3, badge, badge_attr)
                        _safe_addstr(self.stdscr, y, 7, mod.name, curses.A_BOLD if mod.enabled else 0)
                        meta_x = 7 + len(mod.name) + 2
                        if upd and upd.has_update:
                            meta_attr = _pair(PAIR_ALWAYS, curses.A_BOLD)
                        elif self.view_mode == "author" and mod.is_always_on:
                            meta_attr = _pair(PAIR_ALWAYS)
                        elif self.view_mode == "author" and mod.is_unassigned:
                            meta_attr = _pair(PAIR_ERROR)
                        elif self.view_mode == "author":
                            meta_attr = _pair(PAIR_HEADER)
                        else:
                            meta_attr = _pair(PAIR_DIM, curses.A_DIM)
                        _safe_addstr(self.stdscr, y, meta_x, meta, meta_attr)

        status_y = height - 2
        status_attr = _pair(PAIR_ERROR if self.status_is_warn else PAIR_ENABLED)
        _safe_addstr(self.stdscr, status_y, 1, self.status_msg, status_attr)

        footer = "Space: Toggle | Tab: View | a: Assign | m: Game | d: Download | i: Import | u/U: Update | ?: Help | q: Quit"
        _safe_addstr(self.stdscr, height - 1, 1, footer, _pair(PAIR_DIM, curses.A_DIM))
        self.stdscr.refresh()
        return list_height

    def _jump_group(self, rows: list[DisplayRow], direction: int) -> None:
        if not rows:
            return
        idx = self.cursor + direction
        while 0 <= idx < len(rows):
            if rows[idx].kind == "group":
                self.cursor = idx
                return
            idx += direction

    def _handle_toggle(self, row: DisplayRow) -> None:
        if row.kind == "group":
            if row.group_key in self.collapsed_groups:
                self.collapsed_groups.remove(row.group_key)
            else:
                self.collapsed_groups.add(row.group_key)
            return

        assert row.mod_id is not None
        result = toggle_mod(self.state, row.mod_id)
        if result.needs_assignment:
            mod = self.state.mods[row.mod_id]
            outcome = prompt_assign_mod(self.stdscr, self.state, mod)
            if outcome == "assigned":
                save_state(self.state, self.config_path)
                self._set_status(f"Assigned {mod.mod_id}.")
            return

        save_state(self.state, self.config_path)
        if result.warnings:
            self._set_status("; ".join(result.warnings), warn=True)
        elif result.enabled:
            if result.disabled_others:
                replaced = ", ".join(result.disabled_others)
                self._set_status(f"Enabled {result.mod_id} (disabled {replaced}).")
            else:
                self._set_status(f"Enabled {result.mod_id}.")
        else:
            self._set_status(f"Disabled {result.mod_id}.")

    def _handle_rescan(self) -> None:
        added, removed = discover_and_merge(self.state)
        sync = sync_symlinks(self.state)
        self._save_game()

        enabled_count = 0
        if added:
            assigned_ids = run_assignment_wizard(
                self.stdscr,
                self.state,
                self.config_path,
                include_store=not self.multi_game_enabled,
            )
            if assigned_ids:
                res = review_new_mods(
                    self.stdscr,
                    self.state,
                    assigned_ids,
                    self.config_path,
                    include_store=not self.multi_game_enabled,
                )
                if res is not None:
                    enabled_ids, _, sync = res
                    enabled_count = len(enabled_ids)
                else:
                    sync = sync_symlinks(self.state)
            else:
                sync = sync_symlinks(self.state)
            self._save_game()

        parts = []
        if added:
            parts.append(f"{len(added)} new")
        if enabled_count:
            parts.append(f"{enabled_count} enabled")
        if removed:
            parts.append(f"{len(removed)} removed")
        if sync.warnings:
            self._set_status("; ".join(sync.warnings), warn=True)
        elif parts:
            self._set_status("Rescan complete: " + ", ".join(parts) + ".")
        else:
            self._set_status("Rescan complete: no changes.")

    def _download_and_install_gb_file(
        self,
        info: GBModInfo,
        gb_file: GBFile,
        author: str,
        mod_name: str,
        *,
        replace_existing: bool = False,
        preserve_assignment: bool = False,
    ) -> tuple[ModEntry, Path | None] | None:
        """Download a single GBFile and extract it into mods_store/<author>/<mod_name>."""
        with tempfile.TemporaryDirectory(prefix="tmod_dl_") as tmp_dl:
            archive_path = Path(tmp_dl) / gb_file.filename
            last_pct = [-1]
            last_draw = [0.0]

            def _progress(read_bytes: int, total_bytes: int) -> None:
                now = time.monotonic()
                if total_bytes > 0:
                    pct = int(read_bytes * 100 / total_bytes)
                    if pct != last_pct[0] and (pct % 5 == 0 or pct == 100):
                        last_pct[0] = pct
                        _draw_busy(
                            self.stdscr,
                            f"Downloading {info.name}",
                            f"{gb_file.filename} — {pct}% ({_format_size(read_bytes)} / {_format_size(total_bytes)})",
                        )
                elif now - last_draw[0] >= 0.12:
                    last_draw[0] = now
                    _draw_busy(
                        self.stdscr,
                        f"Downloading {info.name}",
                        f"{gb_file.filename} — {_format_size(read_bytes)}",
                    )

            _draw_busy(self.stdscr, f"Downloading {info.name}", f"Connecting for {gb_file.filename}...")
            download_file(gb_file.download_url, archive_path, progress_cb=_progress)

            _draw_busy(self.stdscr, f"Installing {info.name}", f"Extracting {gb_file.filename}...")
            source = ModSource(
                provider="gamebanana",
                url=info.profile_url,
                mod_id=info.mod_id,
                file_id=gb_file.file_id,
                file_name=gb_file.filename,
                file_ts=gb_file.date_added,
                mod_ts=max(info.date_updated, info.date_modified),
                md5=gb_file.md5,
            )
            extractors = ensure_extractors(self.common)
            self._save_common()
            entry, backup_path, sync = install_mod_from_archive(
                self.state,
                archive_path,
                author,
                mod_name,
                source=source,
                extractors=extractors,
                replace_existing=replace_existing,
                preserve_assignment=preserve_assignment,
            )
            if sync.warnings:
                self._set_status("; ".join(sync.warnings), warn=True)
            return entry, backup_path

    def _handle_download(self) -> None:
        raw_urls = _prompt_multi_urls(self.stdscr)
        if not raw_urls:
            return

        mod_ids: list[int] = []
        seen_ids: set[int] = set()
        bad_urls: list[str] = []
        for raw_url in raw_urls:
            try:
                mid = parse_gamebanana_url(raw_url)
            except GameBananaError as exc:
                bad_urls.append(f"{raw_url}: {exc}")
                continue
            if mid not in seen_ids:
                seen_ids.add(mid)
                mod_ids.append(mid)

        if bad_urls and not mod_ids:
            _show_message(self.stdscr, "Invalid GameBanana URL(s)", "\n".join(bad_urls[:6]), is_error=True)
            self._set_status("Download aborted: no valid URLs.", warn=True)
            return
        if bad_urls:
            _show_message(
                self.stdscr,
                "Skipped Invalid URL(s)",
                f"Skipped {len(bad_urls)} invalid link(s); continuing with {len(mod_ids)} valid link(s).",
                is_error=True,
            )

        _draw_busy(
            self.stdscr,
            "GameBanana",
            f"Fetching metadata for {len(mod_ids)} mod(s) in parallel...",
        )
        infos_by_id: dict[int, GBModInfo] = {}
        fetch_errors: list[str] = []
        with ThreadPoolExecutor(max_workers=min(6, len(mod_ids))) as pool:
            future_map = {pool.submit(fetch_mod_info, mid): mid for mid in mod_ids}
            for fut in as_completed(future_map):
                mid = future_map[fut]
                try:
                    infos_by_id[mid] = fut.result()
                except GameBananaError as exc:
                    fetch_errors.append(f"mod {mid}: {exc}")

        if fetch_errors and not infos_by_id:
            _show_message(self.stdscr, "GameBanana Error", "; ".join(fetch_errors[:4]), is_error=True)
            self._set_status(fetch_errors[0], warn=True)
            return
        if fetch_errors:
            _show_message(
                self.stdscr,
                "Some Metadata Fetches Failed",
                f"Failed: {'; '.join(fetch_errors[:4])}. Continuing with {len(infos_by_id)} mod(s).",
                is_error=True,
            )

        ordered_infos = [infos_by_id[mid] for mid in mod_ids if mid in infos_by_id]
        jobs: list[_DownloadJob] = []
        planned_targets: set[tuple[str, str]] = set()

        for info_idx, info in enumerate(ordered_infos, start=1):
            prefix = f"[{info_idx}/{len(ordered_infos)}] " if len(ordered_infos) > 1 else ""
            chosen_files = _pick_gb_files(self.stdscr, info, header_prefix=prefix)
            if not chosen_files:
                continue

            author = sanitize_folder_name(info.author, "unknown_author")
            base_mod = sanitize_folder_name(info.name, f"mod_{info.mod_id}")

            for gb_file in chosen_files:
                if len(chosen_files) == 1:
                    mod_name = base_mod
                else:
                    stem = sanitize_folder_name(Path(gb_file.filename).stem, str(gb_file.file_id))
                    mod_name = f"{base_mod}__{stem}"

                replace_existing = False
                while (author, mod_name) in planned_targets or (self.state.store_path / author / mod_name).exists():
                    if (author, mod_name) in planned_targets:
                        new_name = _prompt_text(
                            self.stdscr,
                            "Duplicate Target in Batch",
                            f"Another queued download already targets {author}/{mod_name}. Enter a different name:",
                            "Folder Name:",
                            initial=f"{mod_name}_{gb_file.file_id}",
                        )
                        if not new_name:
                            mod_name = ""
                            break
                        mod_name = sanitize_folder_name(new_name, mod_name)
                        continue

                    action = _resolve_collision(self.stdscr, author, mod_name)
                    if action == "cancel":
                        mod_name = ""
                        break
                    if action == "backup_replace":
                        replace_existing = True
                        break
                    new_name = _prompt_text(
                        self.stdscr,
                        "Rename Downloaded Mod",
                        f"Enter a new folder name under {author}/:",
                        "Folder Name:",
                        initial=mod_name,
                    )
                    if not new_name:
                        mod_name = ""
                        break
                    mod_name = sanitize_folder_name(new_name, mod_name)

                if not mod_name:
                    continue

                planned_targets.add((author, mod_name))
                jobs.append(
                    _DownloadJob(
                        idx=len(jobs),
                        info=info,
                        gb_file=gb_file,
                        author=author,
                        mod_name=mod_name,
                        replace_existing=replace_existing,
                    )
                )

        if not jobs:
            self._set_status("Download cancelled.")
            return

        extractors = ensure_extractors(self.common)
        self._save_common()
        status_map: dict[int, str] = {j.idx: "Queued..." for j in jobs}
        status_lock = threading.Lock()
        result_queue: queue.Queue[_DownloadOutcome] = queue.Queue()

        def _worker(job: _DownloadJob) -> None:
            tmp_dir = Path(tempfile.mkdtemp(prefix="tmod_pdl_"))
            archive_path = tmp_dir / job.gb_file.filename
            staged_mod = tmp_dir / "staged" / job.mod_name
            last_update = [0.0]

            def _progress(read_bytes: int, total_bytes: int) -> None:
                now = time.monotonic()
                if now - last_update[0] < 0.12 and (total_bytes <= 0 or read_bytes < total_bytes):
                    return
                last_update[0] = now
                if total_bytes > 0:
                    pct = int(read_bytes * 100 / total_bytes)
                    msg = f"Downloading {pct}% ({_format_size(read_bytes)} / {_format_size(total_bytes)})"
                else:
                    msg = f"Downloading {_format_size(read_bytes)}"
                with status_lock:
                    status_map[job.idx] = msg

            try:
                with status_lock:
                    status_map[job.idx] = "Connecting..."
                download_file(job.gb_file.download_url, archive_path, progress_cb=_progress)
                with status_lock:
                    status_map[job.idx] = "Extracting..."
                extract_archive_to_dir(archive_path, staged_mod, extractors)
                with status_lock:
                    status_map[job.idx] = "Ready for assignment"
                result_queue.put(_DownloadOutcome(job=job, tmp_dir=tmp_dir, staged_mod=staged_mod))
            except (GameBananaError, ArchiveError, OSError) as exc:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                with status_lock:
                    status_map[job.idx] = f"Failed: {exc}"
                result_queue.put(_DownloadOutcome(job=job, tmp_dir=None, staged_mod=None, error=str(exc)))

        installed_count = 0
        backup_count = 0
        failures: list[str] = []
        assigned_ids: list[str] = []
        done_count = 0
        total_jobs = len(jobs)

        with ThreadPoolExecutor(max_workers=min(4, total_jobs)) as pool:
            for job in jobs:
                pool.submit(_worker, job)

            while done_count < total_jobs:
                outcome: _DownloadOutcome | None = None
                while outcome is None:
                    with status_lock:
                        snapshot = dict(status_map)
                    _draw_parallel_progress(self.stdscr, jobs, snapshot, done_count)
                    try:
                        outcome = result_queue.get(timeout=0.1)
                    except queue.Empty:
                        continue

                done_count += 1
                job = outcome.job
                if outcome.error or outcome.staged_mod is None:
                    failures.append(f"{job.author}/{job.mod_name}: {outcome.error}")
                    continue

                source = ModSource(
                    provider="gamebanana",
                    url=job.info.profile_url,
                    mod_id=job.info.mod_id,
                    file_id=job.gb_file.file_id,
                    file_name=job.gb_file.filename,
                    file_ts=job.gb_file.date_added,
                    mod_ts=max(job.info.date_updated, job.info.date_modified),
                    md5=job.gb_file.md5,
                )
                try:
                    entry, backup_path, sync = install_staged_mod(
                        self.state,
                        outcome.staged_mod,
                        job.author,
                        job.mod_name,
                        source=source,
                        replace_existing=job.replace_existing,
                        preserve_assignment=False,
                    )
                except (ArchiveError, OSError) as exc:
                    failures.append(f"{job.author}/{job.mod_name}: {exc}")
                    continue
                finally:
                    if outcome.tmp_dir is not None:
                        shutil.rmtree(outcome.tmp_dir, ignore_errors=True)

                with status_lock:
                    status_map[job.idx] = "Installed"
                installed_count += 1
                if backup_path is not None:
                    backup_count += 1
                if sync.warnings:
                    self._set_status("; ".join(sync.warnings), warn=True)
                self._save_game()

                if entry.is_unassigned:
                    still_running = total_jobs - done_count - result_queue.qsize()
                    if total_jobs > 1:
                        prog = f"{installed_count}/{total_jobs}"
                        if still_running > 0:
                            prog += f" — {still_running} downloading"
                    else:
                        prog = ""
                    assign_outcome = prompt_assign_mod(
                        self.stdscr,
                        self.state,
                        entry,
                        progress_label=prog,
                        defer_enable=True,
                    )
                    if assign_outcome == "assigned":
                        assigned_ids.append(entry.mod_id)
                    self._save_game()

        enabled_count = 0
        if assigned_ids:
            review_res = review_new_mods(
                self.stdscr,
                self.state,
                assigned_ids,
                self.config_path,
                include_store=not self.multi_game_enabled,
            )
            if review_res is not None:
                enabled_ids, _, sync = review_res
                enabled_count = len(enabled_ids)
                if sync.warnings:
                    self._set_status("; ".join(sync.warnings), warn=True)

        if failures:
            _show_message(
                self.stdscr,
                "Some Downloads Failed",
                "; ".join(failures[:4]),
                is_error=True,
            )

        if installed_count:
            parts = [f"Downloaded {installed_count} mod(s)"]
            if enabled_count:
                parts.append(f"{enabled_count} enabled")
            if backup_count:
                parts.append(f"{backup_count} backed up")
            if failures:
                parts.append(f"{len(failures)} failed")
            self._set_status(", ".join(parts) + ".", warn=bool(failures))
        elif failures:
            self._set_status(failures[0], warn=True)

    def _handle_import(self) -> None:
        raw_path = _prompt_text(
            self.stdscr,
            "Import Local Mods",
            "Enter a path to an archive, mod folder, or folder containing multiple archives/folders:",
            "Import Path:",
            initial=self.common.last_import_path,
            allow_tab_dir_complete=True,
            include_archives=True,
        )
        if not raw_path:
            return

        target = Path(raw_path).expanduser()
        if not target.exists():
            _show_message(self.stdscr, "Import Error", f"Path does not exist: {target}", is_error=True)
            self._set_status(f"Import path not found: {target}", warn=True)
            return

        resolved = target.resolve()
        self.common.last_import_path = str(resolved) if resolved.is_dir() else f"{resolved.parent}/"
        self._save_common()

        try:
            is_single_mod_folder, items = discover_import_items(resolved)
        except (ArchiveError, OSError) as exc:
            _show_message(self.stdscr, "Import Error", str(exc), is_error=True)
            self._set_status(str(exc), warn=True)
            return

        if not items:
            _show_message(
                self.stdscr,
                "Nothing to Import",
                f"No supported archives or subfolders found in: {resolved}",
                is_error=True,
            )
            self._set_status("No importable archives or folders found.", warn=True)
            return

        if is_single_mod_folder or resolved.is_file():
            chosen = items
        else:
            chosen = _pick_import_items(self.stdscr, resolved, items)
            if not chosen:
                self._set_status("Import cancelled.")
                return

        extractors = ensure_extractors(self.common)
        self._save_common()
        imported_count = 0
        backup_count = 0
        failures: list[str] = []
        assigned_ids: list[str] = []

        for idx, item in enumerate(chosen, start=1):
            prog = f"{idx}/{len(chosen)}" if len(chosen) > 1 else ""
            author = prompt_pick_author(
                self.stdscr,
                self.state,
                item.name,
                progress_label=prog,
                default_author=self.common.last_import_author,
            )
            if not author:
                continue
            self.common.last_import_author = author
            self._save_common()

            raw_mod_name = item.name if item.is_dir() else archive_stem(item)
            mod_name = sanitize_folder_name(raw_mod_name, "imported_mod")

            replace_existing = False
            while (self.state.store_path / author / mod_name).exists():
                action = _resolve_collision(self.stdscr, author, mod_name)
                if action == "cancel":
                    mod_name = ""
                    break
                if action == "backup_replace":
                    replace_existing = True
                    break
                renamed = _prompt_text(
                    self.stdscr,
                    "Rename Imported Mod",
                    f"Enter a new folder name under {author}/:",
                    "Folder Name:",
                    initial=mod_name,
                )
                if not renamed:
                    mod_name = ""
                    break
                mod_name = sanitize_folder_name(renamed, mod_name)

            if not mod_name:
                continue

            _draw_busy(self.stdscr, "Importing Mod", f"Importing {item.name} -> {author}/{mod_name}...")
            try:
                if item.is_dir():
                    entry, backup_path, sync = install_mod_from_folder(
                        self.state,
                        item,
                        author,
                        mod_name,
                        replace_existing=replace_existing,
                        preserve_assignment=False,
                    )
                else:
                    entry, backup_path, sync = install_mod_from_archive(
                        self.state,
                        item,
                        author,
                        mod_name,
                        source=None,
                        extractors=extractors,
                        replace_existing=replace_existing,
                        preserve_assignment=False,
                    )
            except (ArchiveError, OSError) as exc:
                _show_message(self.stdscr, "Import Failed", f"{item.name}: {exc}", is_error=True)
                failures.append(f"{item.name}: {exc}")
                continue

            imported_count += 1
            if backup_path is not None:
                backup_count += 1
            if sync.warnings:
                self._set_status("; ".join(sync.warnings), warn=True)
            self._save_game()

            if entry.is_unassigned:
                assign_outcome = prompt_assign_mod(
                    self.stdscr,
                    self.state,
                    entry,
                    progress_label=prog,
                    defer_enable=True,
                )
                if assign_outcome == "assigned":
                    assigned_ids.append(entry.mod_id)
                self._save_game()

        enabled_count = 0
        if assigned_ids:
            review_res = review_new_mods(
                self.stdscr,
                self.state,
                assigned_ids,
                self.config_path,
                include_store=not self.multi_game_enabled,
            )
            if review_res is not None:
                enabled_ids, _, sync = review_res
                enabled_count = len(enabled_ids)
                if sync.warnings:
                    self._set_status("; ".join(sync.warnings), warn=True)

        if imported_count:
            parts = [f"Imported {imported_count} mod(s)"]
            if enabled_count:
                parts.append(f"{enabled_count} enabled")
            if backup_count:
                parts.append(f"{backup_count} backed up")
            if failures:
                parts.append(f"{len(failures)} failed")
            self._set_status(", ".join(parts) + ".", warn=bool(failures))
        elif failures:
            self._set_status(failures[0], warn=True)
        else:
            self._set_status("Import skipped / cancelled.")

    def _apply_mod_update(self, mod: ModEntry, info: GBModInfo) -> bool:
        assert mod.source is not None
        chosen = _pick_gb_files(
            self.stdscr,
            info,
            highlight_newer_than=mod.source.file_ts,
            installed_file_id=mod.source.file_id,
        )
        if not chosen:
            return False

        # First chosen file updates the tracked mod in-place (backing up old version).
        primary = chosen[0]
        try:
            res = self._download_and_install_gb_file(
                info,
                primary,
                mod.author,
                mod.name,
                replace_existing=True,
                preserve_assignment=True,
            )
        except (GameBananaError, ArchiveError, OSError) as exc:
            _show_message(self.stdscr, "Update Failed", str(exc), is_error=True)
            self._set_status(str(exc), warn=True)
            return False

        if res is None:
            return False
        self.available_updates.pop(mod.mod_id, None)
        save_state(self.state, self.config_path)

        # Any extra files selected alongside an update are installed as separate mods.
        for extra in chosen[1:]:
            stem = sanitize_folder_name(Path(extra.filename).stem, str(extra.file_id))
            extra_name = f"{mod.name}__{stem}"
            replace_extra = False
            while (self.state.store_path / mod.author / extra_name).exists():
                action = _resolve_collision(self.stdscr, mod.author, extra_name)
                if action == "cancel":
                    extra_name = ""
                    break
                if action == "backup_replace":
                    replace_extra = True
                    break
                renamed = _prompt_text(
                    self.stdscr,
                    "Rename Additional File",
                    f"Enter folder name under {mod.author}/:",
                    "Folder Name:",
                    initial=extra_name,
                )
                if not renamed:
                    extra_name = ""
                    break
                extra_name = sanitize_folder_name(renamed, extra_name)
            if not extra_name:
                continue
            try:
                extra_res = self._download_and_install_gb_file(
                    info,
                    extra,
                    mod.author,
                    extra_name,
                    replace_existing=replace_extra,
                    preserve_assignment=False,
                )
                if extra_res is not None:
                    extra_entry, _ = extra_res
                    save_state(self.state, self.config_path)
                    prompt_assign_mod(self.stdscr, self.state, extra_entry)
                    save_state(self.state, self.config_path)
            except (GameBananaError, ArchiveError, OSError) as exc:
                _show_message(self.stdscr, "Extra File Failed", str(exc), is_error=True)

        return True

    def _handle_check_single_update(self, rows: list[DisplayRow]) -> None:
        if not rows:
            return
        row = rows[self.cursor]
        if row.kind != "mod" or not row.mod_id:
            self._set_status("Select a mod first to check for updates.", warn=True)
            return
        mod = self.state.mods[row.mod_id]
        if mod.source is None:
            self._set_status(f"{mod.mod_id} was not downloaded from GameBanana.", warn=True)
            return

        _draw_busy(self.stdscr, "Checking for Updates", f"Querying GameBanana for {mod.mod_id}...")
        res = check_mod_update(mod)
        if res.error or res.info is None:
            _show_message(self.stdscr, "Update Check Failed", res.error or res.reason, is_error=True)
            self._set_status(res.error or res.reason, warn=True)
            return

        self.available_updates[mod.mod_id] = res
        if res.has_update:
            if _prompt_yes_no(
                self.stdscr,
                f"Update Available: {mod.mod_id}",
                f"{res.reason}. Choose file(s) to update now? (Old version will be moved to .backups)",
            ):
                if self._apply_mod_update(mod, res.info):
                    self._set_status(f"Updated {mod.mod_id} (old version backed up).")
        else:
            if _prompt_yes_no(
                self.stdscr,
                f"Up to Date: {mod.mod_id}",
                "No newer files detected. Open file list anyway to re-download or switch variant?",
            ):
                if self._apply_mod_update(mod, res.info):
                    self._set_status(f"Updated {mod.mod_id} (old version backed up).")
            else:
                self._set_status(f"{mod.mod_id} is up to date.")

    def _handle_check_all_updates(self) -> None:
        tracked = [
            m
            for m in sorted(self.state.mods.values(), key=lambda x: x.mod_id.casefold())
            if m.source is not None
        ]
        if not tracked:
            self._set_status("No GameBanana-tracked mods to check.", warn=True)
            return

        results: list[tuple[ModEntry, UpdateCheckResult]] = []
        for idx, mod in enumerate(tracked, start=1):
            _draw_busy(
                self.stdscr,
                "Checking All GameBanana Mods",
                f"({idx}/{len(tracked)}) Checking {mod.mod_id}...",
            )
            res = check_mod_update(mod)
            self.available_updates[mod.mod_id] = res
            results.append((mod, res))

        updatable = [(m, r) for m, r in results if r.has_update and r.info is not None]
        errors = [(m, r) for m, r in results if r.error]

        if not updatable:
            msg = f"Checked {len(tracked)} tracked mod(s): all up to date"
            if errors:
                msg += f" ({len(errors)} failed)"
            self._set_status(msg + ".", warn=bool(errors))
            return

        cursor = 0
        while updatable:
            if cursor >= len(updatable):
                cursor = len(updatable) - 1
            stdscr = self.stdscr
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            _safe_addstr(
                stdscr,
                1,
                2,
                f"Updates Available ({len(updatable)}/{len(tracked)} checked)",
                _pair(PAIR_HEADER, curses.A_BOLD),
            )
            _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))

            list_top = 4
            list_height = max(2, height - 7)
            scroll = max(0, cursor - list_height + 1) if cursor >= list_height else 0
            for idx in range(scroll, min(len(updatable), scroll + list_height)):
                y = list_top + (idx - scroll)
                mod, res = updatable[idx]
                line = f"{mod.mod_id} — {res.reason}"
                if idx == cursor:
                    _fill_line(stdscr, y, curses.A_REVERSE)
                    _safe_addstr(stdscr, y, 2, f"▸ {line}", curses.A_REVERSE | curses.A_BOLD)
                else:
                    _safe_addstr(stdscr, y, 2, f"  {line}", _pair(PAIR_ALWAYS))

            _safe_addstr(
                stdscr,
                height - 2,
                2,
                "↑/↓: Move | Enter: Update selected | Esc/q: Close",
                _pair(PAIR_DIM, curses.A_DIM),
            )
            stdscr.refresh()

            key = _read_key(stdscr)
            if key == curses.KEY_RESIZE:
                continue
            if key in ("ESC", "q", "Q"):
                break
            if key in (curses.KEY_UP, "k"):
                cursor = max(0, cursor - 1)
            elif key in (curses.KEY_DOWN, "j"):
                cursor = min(len(updatable) - 1, cursor + 1)
            elif key == "ENTER":
                mod, res = updatable[cursor]
                assert res.info is not None
                if self._apply_mod_update(mod, res.info):
                    updatable.pop(cursor)
                    self._set_status(f"Updated {mod.mod_id} (old version backed up).")

        if not updatable:
            self._set_status("All selected updates applied.")

    def _handle_backups(self) -> None:
        cursor = 0
        scroll = 0
        while True:
            backups = list_backups(self.state)
            total_size = sum(b.size_bytes for b in backups)
            if cursor >= len(backups):
                cursor = max(0, len(backups) - 1)

            stdscr = self.stdscr
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            _safe_addstr(
                stdscr,
                1,
                2,
                f"Mod Backups (.backups) — {len(backups)} item(s), {_format_size(total_size)}",
                _pair(PAIR_HEADER, curses.A_BOLD),
            )
            _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))

            list_top = 4
            list_height = max(2, height - 7)
            if not backups:
                _safe_addstr(stdscr, list_top, 2, "No backups stored.", _pair(PAIR_DIM, curses.A_DIM))
            else:
                if cursor < scroll:
                    scroll = cursor
                elif cursor >= scroll + list_height:
                    scroll = cursor - list_height + 1
                for idx in range(scroll, min(len(backups), scroll + list_height)):
                    y = list_top + (idx - scroll)
                    b = backups[idx]
                    line = f"{b.author}/{b.name}  ({_format_size(b.size_bytes)}, {_format_ts(b.mtime)})"
                    if idx == cursor:
                        _fill_line(stdscr, y, curses.A_REVERSE)
                        _safe_addstr(stdscr, y, 2, f"▸ {line}", curses.A_REVERSE | curses.A_BOLD)
                    else:
                        _safe_addstr(stdscr, y, 2, f"  {line}")

            _safe_addstr(
                stdscr,
                height - 2,
                2,
                "r: Restore | d: Delete selected backup | C: Clean ALL backups | Esc/q: Back",
                _pair(PAIR_DIM, curses.A_DIM),
            )
            stdscr.refresh()

            key = _read_key(stdscr)
            if key == curses.KEY_RESIZE:
                continue
            if key in ("ESC", "q", "Q"):
                return
            if not backups:
                continue
            if key in (curses.KEY_UP, "k"):
                cursor = max(0, cursor - 1)
            elif key in (curses.KEY_DOWN, "j"):
                cursor = min(len(backups) - 1, cursor + 1)
            elif key in ("r", "R"):
                target = backups[cursor]
                mod_name = sanitize_folder_name(
                    original_name_from_backup(target.name), "restored_mod"
                )
                replace_existing = False
                while (self.state.store_path / target.author / mod_name).exists():
                    action = _resolve_collision(stdscr, target.author, mod_name)
                    if action == "cancel":
                        mod_name = ""
                        break
                    if action == "backup_replace":
                        replace_existing = True
                        break
                    renamed = _prompt_text(
                        stdscr,
                        "Rename Restored Mod",
                        f"Enter a new folder name under {target.author}/:",
                        "Folder Name:",
                        initial=mod_name,
                    )
                    if not renamed:
                        mod_name = ""
                        break
                    mod_name = sanitize_folder_name(renamed, mod_name)
                if not mod_name:
                    self._set_status("Restore cancelled.")
                    continue
                try:
                    entry, replaced_backup, sync = restore_backup(
                        self.state,
                        target,
                        target_name=mod_name,
                        replace_existing=replace_existing,
                    )
                except (FileExistsError, FileNotFoundError, ValueError, OSError) as exc:
                    _show_message(stdscr, "Restore Failed", str(exc), is_error=True)
                    self._set_status(str(exc), warn=True)
                    continue
                self.available_updates.pop(entry.mod_id, None)
                self._save_game()
                assign_outcome = prompt_assign_mod(
                    stdscr, self.state, entry, defer_enable=True
                )
                if assign_outcome == "assigned":
                    self._save_game()
                    review_res = review_new_mods(
                        stdscr,
                        self.state,
                        [entry.mod_id],
                        self.config_path,
                        include_store=not self.multi_game_enabled,
                    )
                    if review_res is not None:
                        _, _, sync = review_res
                self._save_game()
                msg = f"Restored {entry.mod_id}"
                if replaced_backup is not None:
                    msg += " (existing mod backed up)"
                if sync.warnings:
                    self._set_status("; ".join(sync.warnings), warn=True)
                else:
                    self._set_status(msg + ".")
            elif key in ("d", "D", curses.KEY_DC):
                target = backups[cursor]
                if _prompt_yes_no(
                    stdscr,
                    "Delete Backup",
                    f"Permanently delete {target.author}/{target.name} ({_format_size(target.size_bytes)})?",
                ):
                    removed, freed = clean_backups(self.state, [target.path])
                    self._set_status(f"Deleted {removed} backup ({_format_size(freed)} freed).")
            elif key == "C":
                if _prompt_yes_no(
                    stdscr,
                    "Clean All Backups",
                    f"Permanently delete all {len(backups)} backup(s) ({_format_size(total_size)})?",
                ):
                    removed, freed = clean_backups(self.state)
                    self._set_status(f"Cleaned {removed} backup(s), freed {_format_size(freed)}.")

    def _handle_settings(self) -> None:
        options = [
            "Edit Mods Store & Loader Mods folder paths",
            "View / Re-detect archive extractors (7zz, unar, ...)",
            "Back",
        ]
        cursor = 0
        while True:
            stdscr = self.stdscr
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            _safe_addstr(stdscr, 1, 2, "Settings", _pair(PAIR_HEADER, curses.A_BOLD))
            _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
            for idx, label in enumerate(options):
                y = 4 + idx
                if idx == cursor:
                    _fill_line(stdscr, y, curses.A_REVERSE)
                    _safe_addstr(stdscr, y, 2, f"▸ {label}", curses.A_REVERSE | curses.A_BOLD)
                else:
                    _safe_addstr(stdscr, y, 2, f"  {label}")
            _safe_addstr(
                stdscr,
                height - 2,
                2,
                "↑/↓: Move | Enter: Select | Esc/q: Back",
                _pair(PAIR_DIM, curses.A_DIM),
            )
            stdscr.refresh()
            key = _read_key(stdscr)
            if key == curses.KEY_RESIZE:
                continue
            if key in ("ESC", "q", "Q"):
                return
            if key in (curses.KEY_UP, "k"):
                cursor = max(0, cursor - 1)
            elif key in (curses.KEY_DOWN, "j"):
                cursor = min(len(options) - 1, cursor + 1)
            elif key == "ENTER":
                if cursor == 0:
                    prev_store = self.state.mods_store
                    if run_path_setup(stdscr, self.state, allow_cancel=True):
                        if self.multi_game_enabled and self.state.mods_store != prev_store:
                            conflict = self.common.game_for_store(
                                self.state.mods_store, exclude_game=self.game_name
                            )
                            if conflict is not None:
                                self.state.mods_store = prev_store
                                _show_message(
                                    stdscr,
                                    "Store Path Already Used",
                                    f"That Mods Store is already used by '{conflict}'.",
                                    is_error=True,
                                )
                                return
                            self.common.games[self.game_name] = self.state.mods_store
                            self.config_path = game_data_path(self.state.mods_store)
                            self._save_common()
                        discover_and_merge(self.state)
                        sync_symlinks(self.state)
                        self._save_game()
                        self._set_status("Updated folder paths and synced.")
                    return
                if cursor == 1:
                    _show_extractor_settings(
                        stdscr,
                        self.common,
                        self.config_dir,
                        persist=self.multi_game_enabled,
                    )
                else:
                    return

    def _handle_rename_group(self, rows: list[DisplayRow]) -> None:
        row = rows[self.cursor]
        if self.view_mode == "character":
            self._rename_character_flow(row.group_key)
        else:
            self._rename_author_flow(row.group_key)

    def _handle_remove_mod(self, rows: list[DisplayRow]) -> None:
        row = rows[self.cursor]
        if row.kind != "mod" or not row.mod_id:
            self._set_status("Select a mod to remove.", warn=True)
            return
        mod = self.state.mods[row.mod_id]
        active_note = " It is currently enabled and will be unlinked." if mod.enabled else ""
        if not _prompt_yes_no(
            self.stdscr,
            "Remove Mod",
            f"Move '{mod.mod_id}' to .backups and remove it from the store?{active_note}",
        ):
            self._set_status("Remove cancelled.")
            return
        try:
            backup_path, sync = remove_mod_to_backup(self.state, mod.mod_id)
        except OSError as exc:
            _show_message(self.stdscr, "Remove Failed", str(exc), is_error=True)
            self._set_status(str(exc), warn=True)
            return
        self.available_updates.pop(mod.mod_id, None)
        self._save_game()
        if sync.warnings:
            self._set_status("; ".join(sync.warnings), warn=True)
        elif backup_path is not None:
            self._set_status(f"Removed {mod.mod_id} (backed up to .backups).")
        else:
            self._set_status(f"Removed {mod.mod_id} (folder was already missing).")

    def _rename_character_flow(self, old_name: str) -> None:
        if old_name in (ALWAYS_ON, "__unassigned__"):
            self._set_status("Built-in groups cannot be renamed.", warn=True)
            return

        candidate = old_name
        while True:
            new_name = _prompt_text(
                self.stdscr,
                "Rename Character",
                f"Rename character '{old_name}' (keeps all grouped mods together):",
                "New Character Name:",
                initial=candidate,
            )
            if not new_name:
                return
            if new_name == old_name:
                return

            collision = find_character_collision(self.state, old_name, new_name)
            if collision is not None:
                choice = _prompt_choice(
                    self.stdscr,
                    "Character Name Collision",
                    f"Character '{collision}' already exists.",
                    f"Merge '{old_name}' into '{collision}' or choose a different name?",
                    [
                        ("merge", f"Merge all mods from '{old_name}' into '{collision}'"),
                        ("rename", "Enter a different character name"),
                        ("cancel", "Cancel"),
                    ],
                )
                if choice == "rename":
                    candidate = new_name
                    continue
                if choice != "merge":
                    return

            try:
                res = rename_character(self.state, old_name, new_name)
            except ValueError as exc:
                _show_message(self.stdscr, "Rename Failed", str(exc), is_error=True)
                return

            if old_name in self.collapsed_groups:
                self.collapsed_groups.discard(old_name)
                self.collapsed_groups.add(res.new_name)
            save_state(self.state, self.config_path)

            if res.merged:
                msg = f"Merged '{old_name}' -> '{res.new_name}' ({res.moved_count} mod(s))"
                if res.disabled_mods:
                    msg += f"; disabled {', '.join(res.disabled_mods)} to keep 1 active"
                self._set_status(msg + ".")
            else:
                self._set_status(
                    f"Renamed character '{old_name}' -> '{res.new_name}' ({res.moved_count} mod(s))."
                )
            return

    def _rename_author_flow(self, old_author: str) -> None:
        candidate = old_author
        while True:
            new_author = _prompt_text(
                self.stdscr,
                "Rename Author",
                f"Rename author '{old_author}' (updates store folder and symlinks):",
                "New Author Name:",
                initial=candidate,
            )
            if not new_author:
                return
            sanitized = sanitize_folder_name(new_author, "")
            if not sanitized or sanitized == ".backups":
                _show_message(
                    self.stdscr,
                    "Invalid Author Name",
                    f"'{new_author}' cannot be used as an author folder name.",
                    is_error=True,
                )
                candidate = new_author
                continue
            if sanitized == old_author:
                return

            resolutions: dict[str, AuthorConflictResolution] = {}
            if author_exists(self.state, sanitized):
                choice = _prompt_choice(
                    self.stdscr,
                    "Author Name Collision",
                    f"Author '{sanitized}' already exists.",
                    f"Merge '{old_author}' into '{sanitized}' or choose a different name?",
                    [
                        ("merge", f"Merge all mods from '{old_author}' into '{sanitized}'"),
                        ("rename", "Enter a different author name"),
                        ("cancel", "Cancel"),
                    ],
                )
                if choice == "rename":
                    candidate = sanitized
                    continue
                if choice != "merge":
                    return

                conflicts = find_author_merge_conflicts(self.state, old_author, sanitized)
                if conflicts:
                    # Track already-taken names under target author to prevent secondary collisions.
                    taken = {
                        m.name for m in self.state.mods.values() if m.author == sanitized
                    }
                    target_dir = self.state.store_path / sanitized
                    if target_dir.is_dir():
                        taken.update(
                            p.name
                            for p in target_dir.iterdir()
                            if p.is_dir() and not p.name.startswith(".")
                        )
                    incoming_non_conflict = {
                        m.name
                        for m in self.state.mods.values()
                        if m.author == old_author and m.name not in conflicts
                    }
                    taken.update(incoming_non_conflict)

                    for cname in conflicts:
                        c_choice = _prompt_choice(
                            self.stdscr,
                            f"Merge Conflict ({conflicts.index(cname) + 1}/{len(conflicts)})",
                            f"Both '{old_author}' and '{sanitized}' have '{cname}'.",
                            "Choose how to resolve this mod folder conflict:",
                            [
                                (
                                    "rename_incoming",
                                    f"Rename incoming ({old_author}/{cname}) to a new folder name",
                                ),
                                (
                                    "keep_incoming_backup_existing",
                                    f"Keep incoming ({old_author}/{cname}) & backup existing ({sanitized}/{cname})",
                                ),
                                (
                                    "keep_existing_backup_incoming",
                                    f"Keep existing ({sanitized}/{cname}) & backup incoming ({old_author}/{cname})",
                                ),
                                ("cancel", "Cancel merge (no changes made)"),
                            ],
                        )
                        if c_choice is None or c_choice == "cancel":
                            self._set_status("Author merge cancelled.")
                            return
                        if c_choice == "rename_incoming":
                            default_name = f"{cname}__from_{old_author}"
                            while True:
                                renamed = _prompt_text(
                                    self.stdscr,
                                    "Rename Conflicting Mod",
                                    f"Enter new mod folder name under {sanitized}/:",
                                    "Mod Folder Name:",
                                    initial=default_name,
                                )
                                if not renamed:
                                    self._set_status("Author merge cancelled.")
                                    return
                                clean_mod = sanitize_folder_name(renamed, "")
                                if not clean_mod or clean_mod in taken:
                                    _show_message(
                                        self.stdscr,
                                        "Name Unavailable",
                                        f"'{renamed}' is invalid or already exists under {sanitized}/.",
                                        is_error=True,
                                    )
                                    default_name = renamed
                                    continue
                                taken.add(clean_mod)
                                resolutions[cname] = AuthorConflictResolution(
                                    action="rename_incoming",
                                    new_name=clean_mod,
                                )
                                break
                        else:
                            resolutions[cname] = AuthorConflictResolution(action=c_choice)  # type: ignore[arg-type]

            try:
                res = rename_or_merge_author(
                    self.state, old_author, sanitized, resolutions=resolutions
                )
            except (ValueError, OSError) as exc:
                _show_message(self.stdscr, "Author Rename Failed", str(exc), is_error=True)
                return

            # Re-key cached update notifications for renamed/merged mods.
            renamed_map = dict(res.renamed_mods)
            for old_mid in [k for k in list(self.available_updates) if k.startswith(f"{old_author}/")]:
                upd = self.available_updates.pop(old_mid)
                old_mod_name = old_mid.split("/", 1)[1]
                new_mod_name = renamed_map.get(old_mod_name, old_mod_name)
                new_mid = make_mod_id(res.new_author, new_mod_name)
                if new_mid in self.state.mods:
                    self.available_updates[new_mid] = upd

            if old_author in self.collapsed_groups:
                self.collapsed_groups.discard(old_author)
                self.collapsed_groups.add(res.new_author)
            save_state(self.state, self.config_path)

            if res.sync.warnings:
                self._set_status("; ".join(res.sync.warnings), warn=True)
            elif res.merged:
                parts = [f"{res.moved_count} moved"]
                if res.renamed_mods:
                    parts.append(f"{len(res.renamed_mods)} renamed")
                if res.backed_up:
                    parts.append(f"{len(res.backed_up)} backed up")
                self._set_status(
                    f"Merged author '{old_author}' -> '{res.new_author}' ({', '.join(parts)})."
                )
            else:
                self._set_status(
                    f"Renamed author '{old_author}' -> '{res.new_author}' ({res.moved_count} mod(s), symlinks updated)."
                )
            return

    def _switch_active_game_state(
        self,
        game_name: str,
        new_state: AppState,
        game_path: Path,
        status_msg: str,
        warn: bool = False,
    ) -> None:
        self.game_name = game_name
        self.state = new_state
        self.config_path = game_path
        self.filter_text = ""
        self.collapsed_groups.clear()
        self.available_updates.clear()
        self.cursor = 0
        self.scroll = 0
        rows = self._build_rows()
        for idx, r in enumerate(rows):
            if r.kind == "mod":
                self.cursor = idx
                break
        self._set_status(status_msg, warn=warn)

    def _handle_switch_or_add_game(self) -> None:
        if not self.multi_game_enabled:
            self._set_status(
                "Game switching is disabled in standalone --config mode.",
                warn=True,
            )
            return

        cursor = 0
        games = self.common.managed_games()
        if self.game_name in games:
            cursor = 1 + games.index(self.game_name)

        while True:
            games = self.common.managed_games()
            options: list[tuple[str, str]] = [("add", "+ Add game...")]
            for g in games:
                label = f"{g} (active)" if g == self.game_name else g
                options.append(("game", label))

            if cursor >= len(options):
                cursor = max(0, len(options) - 1)

            stdscr = self.stdscr
            stdscr.erase()
            height, width = stdscr.getmaxyx()
            _safe_addstr(stdscr, 1, 2, "Games — Switch or Add", _pair(PAIR_HEADER, curses.A_BOLD))
            _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))

            list_top = 4
            list_height = max(2, height - 7)
            scroll = max(0, cursor - list_height + 1) if cursor >= list_height else 0
            for idx in range(scroll, min(len(options), scroll + list_height)):
                y = list_top + (idx - scroll)
                kind, label = options[idx]
                selected = idx == cursor
                prefix = "▸ " if selected else "  "
                if kind == "add":
                    attr = _pair(PAIR_ENABLED, curses.A_BOLD if selected else 0)
                elif games[idx - 1] == self.game_name:
                    attr = _pair(PAIR_HEADER, curses.A_BOLD)
                else:
                    attr = curses.A_BOLD if selected else 0
                if selected:
                    _fill_line(stdscr, y, curses.A_REVERSE)
                    attr = curses.A_REVERSE | curses.A_BOLD
                _safe_addstr(stdscr, y, 2, f"{prefix}{label}", attr)

            _safe_addstr(
                stdscr,
                height - 2,
                2,
                "↑/↓ or j/k: Move | Enter: Switch / Add | Esc/q: Back",
                _pair(PAIR_DIM, curses.A_DIM),
            )
            stdscr.refresh()

            key = _read_key(stdscr)
            if key == curses.KEY_RESIZE:
                continue
            if key in ("ESC", "q", "Q"):
                return
            if key in (curses.KEY_UP, "k"):
                cursor = max(0, cursor - 1)
            elif key in (curses.KEY_DOWN, "j"):
                cursor = min(len(options) - 1, cursor + 1)
            elif key == "ENTER":
                kind, _ = options[cursor]
                if kind == "add":
                    self._save_game()
                    added_res = _add_game_flow(stdscr, self.common, self.config_dir)
                    if added_res is not None:
                        new_name, new_state, new_path, msg = added_res
                        self._switch_active_game_state(new_name, new_state, new_path, msg)
                        return
                else:
                    chosen = games[cursor - 1]
                    if chosen == self.game_name:
                        return
                    self._save_game()
                    store_str = self.common.store_for_game(chosen) or ""
                    if not store_str or not Path(store_str).expanduser().is_dir():
                        updated_store = run_store_path_setup(stdscr, store_str, allow_cancel=True)
                        if not updated_store:
                            return
                        conflict = self.common.game_for_store(updated_store, exclude_game=chosen)
                        if conflict is not None:
                            _show_message(
                                stdscr,
                                "Store Path Already Used",
                                f"That Mods Store is already used by '{conflict}'.",
                                is_error=True,
                            )
                            return
                        store_str = updated_store
                        self.common.games[chosen] = store_str
                    self.common.last_game = chosen
                    save_common_config(self.common, self.config_dir)
                    gpath = game_data_path(store_str)
                    new_state = load_state(gpath, mods_store=store_str) or AppState(
                        mods_store=store_str
                    )
                    if not new_state.has_valid_paths:
                        new_mods_dir = run_loader_path_setup(
                            stdscr, new_state.mods_dir, allow_cancel=True
                        )
                        if not new_mods_dir:
                            return
                        new_state.mods_dir = new_mods_dir
                        save_state(new_state, gpath)
                    added_mods, removed_mods = discover_and_merge(new_state)
                    pending = unassigned_mods(new_state)
                    if pending and (not new_state.init_completed or added_mods):
                        assigned_ids = run_assignment_wizard(stdscr, new_state, gpath)
                        if assigned_ids:
                            review_new_mods(stdscr, new_state, assigned_ids, gpath)
                    sync = sync_symlinks(new_state)
                    save_state(new_state, gpath)
                    msg = f"Switched to '{chosen}'"
                    if added_mods or removed_mods:
                        msg += f" (+{len(added_mods)} / -{len(removed_mods)})"
                    if sync.warnings:
                        msg += f" — {'; '.join(sync.warnings)}"
                    self._switch_active_game_state(
                        chosen, new_state, gpath, msg + ".", warn=bool(sync.warnings)
                    )
                    return

    def run(self) -> None:
        # Initial cursor on first mod row if available
        initial_rows = self._build_rows()
        for idx, r in enumerate(initial_rows):
            if r.kind == "mod":
                self.cursor = idx
                break

        while True:
            rows = self._build_rows()
            list_height = self._render(rows)
            key = _read_key(self.stdscr)

            if key == curses.KEY_RESIZE:
                continue
            if key in ("q", "Q"):
                return
            if key in (curses.KEY_UP, "k"):
                self.cursor = max(0, self.cursor - 1)
            elif key in (curses.KEY_DOWN, "j"):
                self.cursor = min(max(0, len(rows) - 1), self.cursor + 1)
            elif key == curses.KEY_PPAGE:
                self.cursor = max(0, self.cursor - list_height)
            elif key == curses.KEY_NPAGE:
                self.cursor = min(max(0, len(rows) - 1), self.cursor + list_height)
            elif key == "g":
                self.cursor = 0
            elif key == "G":
                self.cursor = max(0, len(rows) - 1)
            elif key == "[":
                self._jump_group(rows, -1)
            elif key == "]":
                self._jump_group(rows, 1)
            elif key in ("TAB", "v", "V"):
                self.view_mode = "author" if self.view_mode == "character" else "character"
                self.cursor = 0
                self.scroll = 0
                label = "By Character" if self.view_mode == "character" else "By Author"
                self._set_status(f"Switched view to {label}.")
            elif key in (" ", "ENTER") and rows:
                self._handle_toggle(rows[self.cursor])
            elif key in ("a", "A") and rows:
                row = rows[self.cursor]
                if row.kind == "mod" and row.mod_id:
                    mod = self.state.mods[row.mod_id]
                    outcome = prompt_assign_mod(self.stdscr, self.state, mod)
                    if outcome == "assigned":
                        save_state(self.state, self.config_path)
                        cat = "Always On" if mod.is_always_on else mod.category
                        self._set_status(f"Assigned {mod.mod_id} -> {cat}.")
            elif key in ("e", "E") and rows:
                self._handle_rename_group(rows)
            elif key in ("x", "X") and rows:
                self._handle_remove_mod(rows)
            elif key in ("d", "D"):
                self._handle_download()
            elif key in ("i", "I"):
                self._handle_import()
            elif key == "u":
                self._handle_check_single_update(rows)
            elif key == "U":
                self._handle_check_all_updates()
            elif key in ("b", "B"):
                self._handle_backups()
            elif key == "/":
                new_filter = _prompt_text(
                    self.stdscr,
                    "Filter Mods",
                    "Filter by mod name, author, or character (empty to clear):",
                    "Search:",
                    initial=self.filter_text,
                    allow_empty=True,
                )
                if new_filter is not None:
                    self.filter_text = new_filter
                    self.cursor = 0
                    self.scroll = 0
            elif key == "ESC":
                if self.filter_text:
                    self.filter_text = ""
                    self.cursor = 0
                    self.scroll = 0
                    self._set_status("Cleared filter.")
            elif key in ("m", "M"):
                self._handle_switch_or_add_game()
            elif key in ("r", "R"):
                self._handle_rescan()
            elif key in ("w", "W"):
                pending = unassigned_mods(self.state)
                if not pending:
                    self._set_status("All mods are already assigned.")
                else:
                    assigned_ids = run_assignment_wizard(
                        self.stdscr,
                        self.state,
                        self.config_path,
                        include_store=not self.multi_game_enabled,
                    )
                    if assigned_ids:
                        review_new_mods(
                            self.stdscr,
                            self.state,
                            assigned_ids,
                            self.config_path,
                            include_store=not self.multi_game_enabled,
                        )
                    sync_symlinks(self.state)
                    self._save_game()
                    self._set_status("Assignment wizard finished.")
            elif key in ("s", "S"):
                self._handle_settings()
            elif key in ("?", "h", "H"):
                _show_help(self.stdscr)


def _prompt_game_name(
    stdscr: curses.window,
    title: str,
    subtitle: str,
    initial: str = "",
) -> str | None:
    candidate = initial
    while True:
        raw = _prompt_text(stdscr, title, subtitle, "Game Name:", initial=candidate)
        if not raw:
            return None
        try:
            return validate_game_name(raw)
        except ValueError as exc:
            _show_message(stdscr, "Invalid Game Name", str(exc), is_error=True)
            candidate = raw


def _show_missing_mods_dialog(
    stdscr: curses.window,
    game_name: str,
    missing: list[ModEntry],
    backup_path: Path,
) -> bool:
    """Display missing mods found when adding an existing game config.

    Returns True if user wants to download missing GameBanana mods (when any exist).
    """
    gb_count = sum(1 for m in missing if m.source is not None)
    scroll = 0
    while True:
        stdscr.erase()
        height, width = stdscr.getmaxyx()
        _safe_addstr(
            stdscr,
            1,
            2,
            f"Missing Mods Detected for '{game_name}' ({len(missing)} item(s))",
            _pair(PAIR_ALWAYS, curses.A_BOLD),
        )
        _safe_addstr(stdscr, 2, 2, "─" * max(10, width - 4), _pair(PAIR_DIM, curses.A_DIM))
        _safe_addstr(
            stdscr,
            3,
            2,
            f"Backup saved: {backup_path}",
            _pair(PAIR_DIM, curses.A_DIM),
        )

        list_top = 5
        list_height = max(2, height - 8)
        for idx in range(scroll, min(len(missing), scroll + list_height)):
            y = list_top + (idx - scroll)
            m = missing[idx]
            tag = "[GameBanana]" if m.source else "[Local / non-GB]"
            attr = _pair(PAIR_ENABLED) if m.source else _pair(PAIR_ERROR)
            _safe_addstr(stdscr, y, 2, f"- {m.mod_id}  {tag}", attr)

        if gb_count > 0:
            prompt = f"Download {gb_count} missing GameBanana mod(s) now? [y] Yes / [n] Skip (non-GB missing mods will be pruned)"
        else:
            prompt = "No GameBanana links on missing mods (remaining missing entries will be pruned). Press Enter to continue..."
        _safe_addstr(stdscr, height - 2, 2, prompt, _pair(PAIR_HEADER, curses.A_BOLD))
        stdscr.refresh()

        key = _read_key(stdscr)
        if key == curses.KEY_RESIZE:
            continue
        if key in (curses.KEY_UP, "k"):
            scroll = max(0, scroll - 1)
        elif key in (curses.KEY_DOWN, "j"):
            if len(missing) > list_height:
                scroll = min(len(missing) - list_height, scroll + 1)
        elif gb_count > 0:
            if key in ("y", "Y", "ENTER"):
                return True
            if key in ("n", "N", "ESC", "q", "Q"):
                return False
        else:
            if key in ("ENTER", "ESC", "q", "Q", " "):
                return False


def _recover_missing_mods(
    stdscr: curses.window,
    common: CommonConfig,
    new_state: AppState,
    game_name: str,
    backup_path: Path,
) -> tuple[int, int, int]:
    """Sync existing mods, show missing mods, download available GB mods, prune unavailable/missing.

    Returns (restored_gb_count, pruned_unavailable_gb_count, pruned_other_count).
    """
    missing = find_missing_mods(new_state)
    snapshots = {m.mod_id: (m.category, m.enabled, m.source) for m in missing}

    # Link all mods that already exist on disk right away.
    sync_symlinks(new_state)

    if not missing:
        return 0, 0, 0

    # Restore snapshotted flags in memory until recovery finishes.
    for mid, (cat, en, src) in snapshots.items():
        if mid in new_state.mods:
            new_state.mods[mid].category = cat
            new_state.mods[mid].enabled = en
            new_state.mods[mid].source = src

    download_gb = _show_missing_mods_dialog(stdscr, game_name, missing, backup_path)
    gb_missing = [m for m in missing if m.source is not None]
    restored = 0
    pruned_unavailable = 0

    if download_gb and gb_missing:
        extractors = ensure_extractors(common)
        _draw_busy(
            stdscr,
            f"Recovering '{game_name}'",
            f"Checking {len(gb_missing)} missing GameBanana mod(s)...",
        )
        infos: dict[str, GBModInfo] = {}
        with ThreadPoolExecutor(max_workers=min(6, len(gb_missing))) as pool:
            fmap = {}
            for m in gb_missing:
                assert m.source is not None
                fmap[pool.submit(fetch_mod_info, m.source.mod_id)] = m
            for fut in as_completed(fmap):
                m = fmap[fut]
                try:
                    info = fut.result()
                    if not info.files:
                        new_state.mods.pop(m.mod_id, None)
                        pruned_unavailable += 1
                    else:
                        infos[m.mod_id] = info
                except GameBananaUnavailableError:
                    new_state.mods.pop(m.mod_id, None)
                    pruned_unavailable += 1
                except GameBananaError:
                    pass

        jobs: list[_DownloadJob] = []
        job_mod_ids: dict[int, str] = {}
        for m in gb_missing:
            info = infos.get(m.mod_id)
            if info is None or m.source is None:
                continue
            chosen_file = next(
                (f for f in info.files if f.file_id == m.source.file_id),
                next((f for f in info.files if not f.archived), info.files[0]),
            )
            idx = len(jobs)
            jobs.append(
                _DownloadJob(
                    idx=idx,
                    info=info,
                    gb_file=chosen_file,
                    author=m.author,
                    mod_name=m.name,
                    replace_existing=False,
                )
            )
            job_mod_ids[idx] = m.mod_id

        if jobs:
            status_map: dict[int, str] = {j.idx: "Queued..." for j in jobs}
            status_lock = threading.Lock()
            result_queue: queue.Queue[_DownloadOutcome] = queue.Queue()

            def _worker(job: _DownloadJob) -> None:
                tmp_dir = Path(tempfile.mkdtemp(prefix="tmod_rec_"))
                archive_path = tmp_dir / job.gb_file.filename
                staged_mod = tmp_dir / "staged" / job.mod_name
                last_update = [0.0]

                def _progress(read_bytes: int, total_bytes: int) -> None:
                    now = time.monotonic()
                    if now - last_update[0] < 0.12 and (total_bytes <= 0 or read_bytes < total_bytes):
                        return
                    last_update[0] = now
                    msg = (
                        f"Downloading {int(read_bytes * 100 / total_bytes)}%"
                        if total_bytes > 0
                        else f"Downloading {_format_size(read_bytes)}"
                    )
                    with status_lock:
                        status_map[job.idx] = msg

                try:
                    download_file(job.gb_file.download_url, archive_path, progress_cb=_progress)
                    with status_lock:
                        status_map[job.idx] = "Extracting..."
                    extract_archive_to_dir(archive_path, staged_mod, extractors)
                    with status_lock:
                        status_map[job.idx] = "Ready"
                    result_queue.put(_DownloadOutcome(job=job, tmp_dir=tmp_dir, staged_mod=staged_mod))
                except GameBananaUnavailableError as exc:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    result_queue.put(
                        _DownloadOutcome(job=job, tmp_dir=None, staged_mod=None, error=f"UNAVAILABLE:{exc}")
                    )
                except (GameBananaError, ArchiveError, OSError) as exc:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    result_queue.put(
                        _DownloadOutcome(job=job, tmp_dir=None, staged_mod=None, error=str(exc))
                    )

            done_count = 0
            with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as pool:
                for job in jobs:
                    pool.submit(_worker, job)
                while done_count < len(jobs):
                    outcome: _DownloadOutcome | None = None
                    while outcome is None:
                        with status_lock:
                            snap = dict(status_map)
                        _draw_parallel_progress(stdscr, jobs, snap, done_count)
                        try:
                            outcome = result_queue.get(timeout=0.1)
                        except queue.Empty:
                            continue
                    done_count += 1
                    job = outcome.job
                    orig_mid = job_mod_ids[job.idx]
                    if outcome.error.startswith("UNAVAILABLE:"):
                        new_state.mods.pop(orig_mid, None)
                        pruned_unavailable += 1
                        continue
                    if outcome.error or outcome.staged_mod is None:
                        continue
                    cat, was_enabled, _ = snapshots[orig_mid]
                    source = ModSource(
                        provider="gamebanana",
                        url=job.info.profile_url,
                        mod_id=job.info.mod_id,
                        file_id=job.gb_file.file_id,
                        file_name=job.gb_file.filename,
                        file_ts=job.gb_file.date_added,
                        mod_ts=max(job.info.date_updated, job.info.date_modified),
                        md5=job.gb_file.md5,
                    )
                    try:
                        entry, _, _ = install_staged_mod(
                            new_state,
                            outcome.staged_mod,
                            job.author,
                            job.mod_name,
                            source=source,
                            replace_existing=False,
                            preserve_assignment=True,
                        )
                        entry.category = cat
                        entry.enabled = was_enabled
                        restored += 1
                    finally:
                        if outcome.tmp_dir is not None:
                            shutil.rmtree(outcome.tmp_dir, ignore_errors=True)

    # Prune remaining missing entries (non-GB or unrecovered); info stays preserved in backup_path.
    remaining_missing = find_missing_mods(new_state)
    pruned_other = len(remaining_missing)
    for m in remaining_missing:
        new_state.mods.pop(m.mod_id, None)

    return restored, pruned_unavailable, pruned_other


def _add_game_flow(
    stdscr: curses.window,
    common: CommonConfig,
    config_dir: Path | None,
) -> tuple[str, AppState, Path, str] | None:
    game_name = _prompt_game_name(
        stdscr,
        "Add Game",
        "Enter a name for the game (tracked in config.json; data stored in <mods_store>/mods_data.json):",
    )
    if not game_name:
        return None
    existing = common.canonical_game_name(game_name)
    if existing is not None:
        _show_message(
            stdscr,
            "Already Managed",
            f"Game '{existing}' is already managed. Refusing to add duplicate.",
            is_error=True,
        )
        return None

    store_str = run_store_path_setup(stdscr, allow_cancel=True)
    if not store_str:
        return None
    conflict = common.game_for_store(store_str)
    if conflict is not None:
        _show_message(
            stdscr,
            "Store Path Already Used",
            f"That Mods Store is already managed under game '{conflict}'.",
            is_error=True,
        )
        return None

    gpath = game_data_path(store_str)
    if is_valid_game_json(gpath):
        new_state = load_state(gpath, mods_store=store_str) or AppState(mods_store=store_str)
        new_mods_dir = run_loader_path_setup(stdscr, new_state.mods_dir, allow_cancel=True)
        if not new_mods_dir:
            return None
        new_state.mods_dir = new_mods_dir
        backup_path = backup_game_json(game_name, gpath, config_dir)

        restored, pruned_unavail, pruned_other = _recover_missing_mods(
            stdscr, common, new_state, game_name, backup_path
        )
        added, _ = discover_and_merge(new_state)
        pending = unassigned_mods(new_state)
        if pending and (not new_state.init_completed or added):
            assigned_ids = run_assignment_wizard(stdscr, new_state, gpath)
            if assigned_ids:
                review_new_mods(stdscr, new_state, assigned_ids, gpath)
        sync_symlinks(new_state)

        common.register_game(game_name, store_str)
        save_common_config(common, config_dir)
        save_state(new_state, gpath)

        parts = [f"Added '{game_name}' from {gpath.name}"]
        if restored:
            parts.append(f"{restored} GB mod(s) downloaded")
        if pruned_unavail:
            parts.append(f"{pruned_unavail} unavailable GB pruned")
        if pruned_other:
            parts.append(f"{pruned_other} missing pruned")
        msg = ", ".join(parts) + "."
        if restored or pruned_unavail or pruned_other:
            _show_message(stdscr, f"Added '{game_name}'", f"{msg}\nBackup: {backup_path}")
        return game_name, new_state, gpath, msg

    new_state = AppState(mods_store=store_str)
    if gpath.exists():
        _show_message(
            stdscr,
            "Invalid Existing mods_data.json",
            f"{gpath} is not valid. Running fresh setup.",
            is_error=True,
        )
    new_mods_dir = run_loader_path_setup(stdscr, allow_cancel=True)
    if not new_mods_dir:
        return None
    new_state.mods_dir = new_mods_dir

    common.register_game(game_name, store_str)
    save_common_config(common, config_dir)

    discover_and_merge(new_state)
    if unassigned_mods(new_state):
        assigned_ids = run_assignment_wizard(stdscr, new_state, gpath)
        if assigned_ids:
            review_new_mods(stdscr, new_state, assigned_ids, gpath)
    sync_symlinks(new_state)
    save_state(new_state, gpath)
    return game_name, new_state, gpath, f"Added new game '{game_name}'."


def launch_tui(
    *,
    config_dir: Path | None = None,
    standalone_config_path: Path | None = None,
    initial_game: str | None = None,
    force_setup: bool = False,
) -> None:
    """Initialize locale/curses and run multi-game (or standalone) mod manager TUI."""
    locale.setlocale(locale.LC_ALL, "")

    def _app(stdscr: curses.window) -> None:
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(25)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.keypad(True)
        _init_colors()

        if standalone_config_path is not None:
            state = load_state(standalone_config_path) or AppState()
            common = CommonConfig()
            ensure_extractors(common)
            if force_setup or not state.has_valid_paths:
                if not run_path_setup(stdscr, state, allow_cancel=False):
                    return
                save_state(state, standalone_config_path, include_store=True)
            added, removed = discover_and_merge(state)
            pending = unassigned_mods(state)
            if pending and (not state.init_completed or added):
                assigned_ids = run_assignment_wizard(
                    stdscr, state, standalone_config_path, include_store=True
                )
                if assigned_ids:
                    review_new_mods(
                        stdscr, state, assigned_ids, standalone_config_path, include_store=True
                    )
            sync = sync_symlinks(state)
            save_state(state, standalone_config_path, include_store=True)
            tui = MainTUI(
                stdscr,
                state,
                standalone_config_path,
                common=common,
                game_name="",
                config_dir=None,
                multi_game_enabled=False,
            )
            if sync.warnings:
                tui._set_status("; ".join(sync.warnings), warn=True)
            elif added or removed:
                tui._set_status(f"Synced library (+{len(added)} / -{len(removed)}).")
            tui.run()
            return

        effective_dir = config_dir or default_config_dir()
        common = load_common_config(effective_dir)
        active_game = ""
        state: AppState | None = None
        game_path: Path | None = None

        if common is None:
            cfg_file = common_config_path(effective_dir)
            if is_legacy_config_file(cfg_file):
                gname = _prompt_game_name(
                    stdscr,
                    "Migrate Existing config.json",
                    "Legacy config.json found! Enter a game name (moves game data to <mods_store>/mods_data.json):",
                    initial="default",
                )
                if not gname:
                    return
                common, state, game_path = migrate_legacy_config(cfg_file, gname, effective_dir)
                active_game = gname
            else:
                common = CommonConfig()
                added_res = _add_game_flow(stdscr, common, effective_dir)
                if added_res is None:
                    return
                active_game, state, game_path, _ = added_res

        assert common is not None
        managed = common.managed_games()
        if not managed:
            added_res = _add_game_flow(stdscr, common, effective_dir)
            if added_res is None:
                return
            active_game, state, game_path, _ = added_res
            managed = common.managed_games()

        if not active_game:
            if initial_game:
                canonical = common.canonical_game_name(initial_game)
                if canonical is None:
                    _show_message(
                        stdscr,
                        "Unknown Game",
                        f"Game '{initial_game}' is not in managed games ({', '.join(managed)}).",
                        is_error=True,
                    )
                    return
                active_game = canonical
            elif common.last_game and common.has_managed_game(common.last_game):
                active_game = common.canonical_game_name(common.last_game) or managed[0]
            else:
                active_game = managed[0]

            common.last_game = active_game
            store_str = common.store_for_game(active_game) or ""
            if store_str and Path(store_str).expanduser().is_dir():
                game_path = game_data_path(store_str)
                state = load_state(game_path, mods_store=store_str) or AppState(
                    mods_store=store_str
                )
            else:
                state = AppState(mods_store=store_str)
                game_path = None

        assert state is not None
        ensure_extractors(common)
        save_common_config(common, effective_dir)

        if force_setup or not state.has_valid_paths or game_path is None:
            prev_store = state.mods_store
            if not run_path_setup(stdscr, state, allow_cancel=False):
                return
            if state.mods_store != prev_store:
                common.games[active_game] = state.mods_store
                save_common_config(common, effective_dir)
            game_path = game_data_path(state.mods_store)
            save_state(state, game_path)

        # Scan and sync ONLY the active managed game on launch.
        added, removed = discover_and_merge(state)
        pending = unassigned_mods(state)
        if pending and (not state.init_completed or added):
            assigned_ids = run_assignment_wizard(stdscr, state, game_path)
            if assigned_ids:
                review_new_mods(stdscr, state, assigned_ids, game_path)
        sync = sync_symlinks(state)
        save_state(state, game_path)

        tui = MainTUI(
            stdscr,
            state,
            game_path,
            common=common,
            game_name=active_game,
            config_dir=effective_dir,
            multi_game_enabled=True,
        )
        if sync.warnings:
            tui._set_status("; ".join(sync.warnings), warn=True)
        elif added or removed:
            tui._set_status(f"Synced '{active_game}' (+{len(added)} / -{len(removed)}).")
        tui.run()

    curses.wrapper(_app)
