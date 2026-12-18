"""Curses-based terminal user interface for mod_manager."""

from __future__ import annotations

import curses
from dataclasses import dataclass
import locale
from pathlib import Path
from typing import Literal

from .manager import (
    assign_mod,
    discover_and_merge,
    sync_symlinks,
    toggle_mod,
    unassigned_mods,
)
from .models import ALWAYS_ON, AppState, ModEntry, save_state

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


def _complete_dir_path(raw: str) -> tuple[str, list[str]]:
    """Return (completed_path, matching_directory_names) for Tab completion."""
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

    matches = sorted(
        p.name
        for p in parent.iterdir()
        if p.is_dir() and p.name.startswith(prefix) and not (prefix == "" and p.name.startswith("."))
    )
    if not matches:
        return raw, []

    if len(matches) == 1:
        chosen = matches[0]
        base_prefix = raw[: len(raw) - len(prefix)]
        return f"{base_prefix}{chosen}/", matches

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
            new_buf, matches = _complete_dir_path(buf)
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


def run_path_setup(stdscr: curses.window, state: AppState, allow_cancel: bool = False) -> bool:
    """Prompt the user for mods_store and mods_dir paths. Returns True if saved."""
    store_input = state.mods_store
    while True:
        val = _prompt_text(
            stdscr,
            "Mod Manager — Folder Setup (1/2)",
            "Enter the folder where mods are stored (organized as <store>/<author>/<mod>).",
            "Mods Store Folder:",
            initial=store_input,
            allow_tab_dir_complete=True,
        )
        if val is None:
            if allow_cancel:
                return False
            return False
        store_path = Path(val).expanduser()
        if not store_path.is_dir():
            if _prompt_yes_no(
                stdscr,
                "Directory Not Found",
                f"Store folder does not exist: {store_path}. Try a different path?",
            ):
                store_input = val
                continue
            return False
        store_input = str(store_path.resolve())
        break

    mods_input = state.mods_dir
    while True:
        val = _prompt_text(
            stdscr,
            "Mod Manager — Folder Setup (2/2)",
            "Enter the mod loader's Mods folder where active mods should be symlinked.",
            "Loader Mods Folder:",
            initial=mods_input,
            allow_tab_dir_complete=True,
        )
        if val is None:
            return False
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
        mods_input = str(mods_path.resolve())
        break

    state.mods_store = store_input
    state.mods_dir = mods_input
    return True


def prompt_assign_mod(
    stdscr: curses.window,
    state: AppState,
    mod: ModEntry,
    progress_label: str = "",
    wizard_mode: bool = False,
) -> Literal["assigned", "skipped", "quit", "cancelled"]:
    """Interactive picker to assign a mod to an existing character, new character, or Always On."""
    filter_text = ""
    cursor = 0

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
        else:
            list_top = 7

        if filter_text:
            _safe_addstr(
                stdscr,
                list_top,
                2,
                f"Filter characters: {filter_text}",
                _pair(PAIR_ALWAYS),
            )
            list_top += 2
        else:
            _safe_addstr(
                stdscr,
                list_top,
                2,
                "Choose a category (type to filter existing characters):",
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
            footer = "↑/↓: Move | Enter: Select | Ctrl+N: New Char | Ctrl+S: Skip | Esc/Ctrl+Q: Save & Exit Wizard"
        else:
            footer = "↑/↓: Move | Enter: Select | Ctrl+N: New Char | Esc: Cancel"
        _safe_addstr(stdscr, height - 2, 2, footer, _pair(PAIR_DIM, curses.A_DIM))
        stdscr.refresh()

        key = _read_key(stdscr)
        if key == curses.KEY_RESIZE:
            continue
        if key in (curses.KEY_UP,):
            cursor = max(0, cursor - 1)
        elif key in (curses.KEY_DOWN,):
            cursor = min(len(options) - 1, cursor + 1)
        elif key == curses.KEY_PPAGE:
            cursor = max(0, cursor - list_height)
        elif key == curses.KEY_NPAGE:
            cursor = min(len(options) - 1, cursor + list_height)
        elif key == "ESC":
            if filter_text:
                filter_text = ""
                cursor = 0
            else:
                return "quit" if wizard_mode else "cancelled"
        elif key == "\x11" and wizard_mode:  # Ctrl+Q
            return "quit"
        elif key == "\x13" and wizard_mode:  # Ctrl+S
            return "skipped"
        elif key == "\x0e":  # Ctrl+N
            new_name = _prompt_text(
                stdscr,
                "New Character",
                f"Create a character for {mod.mod_id}:",
                "Character Name:",
            )
            if new_name:
                assign_mod(state, mod.mod_id, new_name)
                return "assigned"
        elif key == "BACKSPACE":
            if filter_text:
                filter_text = filter_text[:-1]
                cursor = 0
        elif key == "ENTER":
            kind, label = options[cursor]
            if kind == "always":
                assign_mod(state, mod.mod_id, ALWAYS_ON)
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
                    assign_mod(state, mod.mod_id, new_name)
                    return "assigned"
            else:
                assign_mod(state, mod.mod_id, label)
                return "assigned"
        elif isinstance(key, str) and key.isprintable():
            filter_text += key
            # Jump cursor to first matching character if any
            cursor = 2 if len(options) > 2 else 0


def run_assignment_wizard(
    stdscr: curses.window,
    state: AppState,
    config_path: Path | None,
) -> None:
    """Assign all currently unassigned mods interactively."""
    pending = unassigned_mods(state)
    total = len(pending)
    for idx, mod in enumerate(pending, start=1):
        outcome = prompt_assign_mod(
            stdscr,
            state,
            mod,
            progress_label=f"{idx}/{total}",
            wizard_mode=True,
        )
        save_state(state, config_path)
        if outcome == "quit":
            break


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
            ("Tab or v", "Switch between By Character and By Author view"),
            ("/", "Filter mods by name, author, or character"),
            ("Esc", "Clear active filter"),
        ]),
        ("Library & Config", [
            ("r", "Rescan store folder for new or removed mods"),
            ("w", "Run assignment wizard for any unassigned mods"),
            ("s", "Edit Mods Store & Loader Mods folder paths"),
            ("q", "Quit"),
        ]),
    ]

    stdscr.erase()
    height, width = stdscr.getmaxyx()
    _safe_addstr(stdscr, 1, 2, "Mod Manager — Keybindings", _pair(PAIR_HEADER, curses.A_BOLD))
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


class MainTUI:
    """Main interactive TUI browser for managing mods."""

    def __init__(
        self,
        stdscr: curses.window,
        state: AppState,
        config_path: Path | None,
    ) -> None:
        self.stdscr = stdscr
        self.state = state
        self.config_path = config_path
        self.view_mode: ViewMode = "character"
        self.filter_text: str = ""
        self.collapsed_groups: set[str] = set()
        self.cursor: int = 0
        self.scroll: int = 0
        self.status_msg: str = "Ready."
        self.status_is_warn: bool = False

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

        title = f"Mod Manager  [{view_label}]"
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
                    if self.view_mode == "character":
                        meta = f"by {mod.author}"
                    else:
                        if mod.is_always_on:
                            meta = "[Always On]"
                        elif mod.is_unassigned:
                            meta = "[Unassigned]"
                        else:
                            meta = f"[{mod.category}]"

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
                        if self.view_mode == "author" and mod.is_always_on:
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

        footer = "Space/Enter: Toggle | Tab: View | a: Assign | /: Filter | r: Rescan | s: Paths | ?: Help | q: Quit"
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
        save_state(self.state, self.config_path)

        if added:
            run_assignment_wizard(self.stdscr, self.state, self.config_path)
            sync = sync_symlinks(self.state)
            save_state(self.state, self.config_path)

        parts = []
        if added:
            parts.append(f"{len(added)} new")
        if removed:
            parts.append(f"{len(removed)} removed")
        if sync.warnings:
            self._set_status("; ".join(sync.warnings), warn=True)
        elif parts:
            self._set_status("Rescan complete: " + ", ".join(parts) + ".")
        else:
            self._set_status("Rescan complete: no changes.")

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
            elif key in ("r", "R"):
                self._handle_rescan()
            elif key in ("w", "W"):
                pending = unassigned_mods(self.state)
                if not pending:
                    self._set_status("All mods are already assigned.")
                else:
                    run_assignment_wizard(self.stdscr, self.state, self.config_path)
                    sync_symlinks(self.state)
                    save_state(self.state, self.config_path)
                    self._set_status("Assignment wizard finished.")
            elif key in ("s", "S"):
                if run_path_setup(self.stdscr, self.state, allow_cancel=True):
                    discover_and_merge(self.state)
                    sync_symlinks(self.state)
                    save_state(self.state, self.config_path)
                    self._set_status("Updated folder paths and synced.")
            elif key in ("?", "h", "H"):
                _show_help(self.stdscr)


def launch_tui(state: AppState, config_path: Path | None, force_setup: bool = False) -> None:
    """Initialize locale/curses and run setup, assignment wizard, and main TUI."""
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

        if force_setup or not state.has_valid_paths:
            if not run_path_setup(stdscr, state, allow_cancel=False):
                return
            save_state(state, config_path)

        added, removed = discover_and_merge(state)
        pending = unassigned_mods(state)
        if pending and (not state.init_completed or added):
            run_assignment_wizard(stdscr, state, config_path)

        sync = sync_symlinks(state)
        save_state(state, config_path)

        tui = MainTUI(stdscr, state, config_path)
        if sync.warnings:
            tui._set_status("; ".join(sync.warnings), warn=True)
        elif added or removed:
            tui._set_status(f"Synced library (+{len(added)} / -{len(removed)}).")
        tui.run()

    curses.wrapper(_app)
