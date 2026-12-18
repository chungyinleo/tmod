# Mod Manager (Linux TUI)

A zero-dependency Python (`curses`) terminal user interface for managing folder-based game mods (such as 3DMigoto / XXMI) on Linux using symlinks.

## Features

- **Folder Setup**: Prompts on first run for your **Mods Store** directory (`<store>/<author>/<mod>/`) and your mod loader's **Mods** directory, with `Tab` directory completion and persistent XDG configuration (`~/.config/mod_manager/config.json`).
- **First-Launch & New-Mod Assignment Wizard**: Assign each mod to an existing character, create a new character, or mark it **Always On** (auto-enabled, not tied to a character).
- **Per-Character Exclusivity**: Only one mod per character can be enabled at a time—enabling another mod for the same character automatically disables and unlinks the previous one.
- **Safe Flat Symlinks**: Active mods are symlinked as `<Mods>/<author>__<mod>` so mods from different authors never collide, while unmanaged files or folders in `<Mods>` are left untouched.
- **Dual Views**: Switch anytime between **By Character** and **By Author** views (`Tab` or `v`), filter with `/`, and rescan for newly added or removed mods with `r`.

## Running

No third-party dependencies are required (Python 3.10+ standard library only).

Run directly from the repository:

```bash
python3 -m mod_manager
```

Or install as a CLI tool (`modman` / `mod-manager`):

```bash
uv tool install .
# or
pip install --user .
```

### Options

```text
--config PATH   Use a custom config JSON file
--setup         Re-run the folder path setup prompt on startup
--version       Show version and exit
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
| `/` | Filter mods by name, author, or character |
| `Esc` | Clear active filter |
| `r` | Rescan Mods Store for new or removed mods |
| `w` | Run assignment wizard for unassigned mods |
| `s` | Edit Mods Store & Loader Mods folder paths |
| `?` or `h` | Show help |
| `q` | Quit |
