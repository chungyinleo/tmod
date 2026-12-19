# tmod (Linux TUI)

A zero-dependency Python (`curses`) terminal user interface for managing folder-based game mods (such as 3DMigoto / XXMI) on Linux using symlinks.

This is entirely vibe-coded, and not tested extensively myself yet. Backup mods folder before using it.

## Features

- **Folder Setup**: Prompts on first run for your **Mods Store** directory (`<store>/<author>/<mod>/`) and your mod loader's **Mods** directory, with `Tab` directory completion.
- **Multi-Game Support**: Manage multiple games (`m` to switch or add games), opening directly to the last used game. Shared settings (`games`, `last_game`, `last_import_path`, `last_import_author`, `extractors`) live in `~/.config/tmod/config.json`, while each game's loader `mods_dir`, characters, and mods live inside that game's store at `<mods_store>/mods_data.json`. Existing legacy single-game `config.json` files are migrated automatically on launch.
- **First-Launch & New-Mod Assignment Wizard**: Assign each mod to an existing character (auto-matched from folder/archive name), create a new character, or mark it **Always On** (not tied to a character). After adding/assigning new mods, a confirmation review screen lets you toggle them by character (enforcing 1 active mod per character, `a` to toggle all) before any symlinks or existing active mods are changed.
- **Per-Character Exclusivity**: Only one mod per character can be enabled at a time—enabling another mod for the same character automatically disables and unlinks the previous one.
- **Safe Flat Symlinks**: Active mods are symlinked as `<Mods>/<author>__<mod>` so mods from different authors never collide, while unmanaged files or folders in `<Mods>` are left untouched.
- **Dual Views**: Switch anytime between **By Character** and **By Author** views (`Tab` or `v`), filter with `/`, and rescan for newly added or removed mods with `r`.
- **GameBanana Downloads & Updates**: Paste one or many GameBanana mod URLs (`d`, `Enter` for a new line, `Enter` twice to start), download & extract in parallel using detected extractors (`7zz`, `unar`, `7z`, `7za`, `unrar`, `unzip`, stored in config on first launch), assign characters in completion order, organize under `<mods_store>/<author>/<mod>`, and check for updates (`u` / `U`).
- **Local Import**: Import local archives or mod folders (`i`) from a remembered source path (e.g., Patreon/Mega/Drive downloads), pick or create an author, and assign characters with auto-matching.
- **Backups**: Colliding or updated mods are backed up safely to `<mods_store>/.backups/<author>/<mod>__<timestamp>` and only cleaned when explicitly requested via `b`.

## Running

No third-party dependencies are required (Python 3.10+ standard library only).

Run directly from the repository:

```bash
python3 -m tmod
```

Or install as a CLI tool (`tmod`):

```bash
uv tool install .
# or
pip install --user .
```

### Options

```text
--config-dir DIR  Directory storing config.json
--game NAME       Open a specific managed game on startup
--config PATH     Use a standalone single-file config JSON (single-game mode)
--setup           Re-run the folder path setup prompt on startup
--version         Show version and exit
```

## Keybindings

| Key | Action |
| --- | --- |
| `↑` / `↓` or `j` / `k` | Move cursor |
| `PgUp` / `PgDn`, `g` / `G` | Scroll page / jump top or bottom |
| `[` / `]` | Jump to previous / next group |
| `Space` or `Enter` | Toggle mod on/off (or collapse/expand group) |
| `Tab` or `v` | Switch between **By Character** and **By Author** |
| `a` | Assign / reassign mod to character or Always On |
| `e` | Rename / merge current Character or Author group |
| `x` | Remove selected mod from store (moves to `.backups`) |
| `d` | Download one or many mods in parallel from GameBanana URLs |
| `i` | Import local archive(s) or mod folder(s) (remembers last path) |
| `u` / `U` | Check selected mod / all tracked mods for updates |
| `b` | View, restore (`r`), and clean backups in `.backups` |
| `/` | Filter mods by name, author, or character |
| `Esc` | Clear active filter |
| `r` | Rescan Mods Store for new or removed mods |
| `m` | Switch game or add a new game config |
| `w` | Run assignment wizard for unassigned mods |
| `s` | Settings (folder paths & archive extractors) |
| `?` or `h` | Show help |
| `q` | Quit |

## License

Copyright (C) 2026 leo.ng

This project is licensed under the **GNU General Public License v3.0 or later (GPL-3.0-or-later)** — any derivative works distributed must also remain open source under the same license. See [LICENSE](LICENSE) for full terms.
