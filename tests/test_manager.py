"""Unit tests for mod_manager core models and symlink management."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from mod_manager.manager import (
    assign_mod,
    discover_and_merge,
    scan_store,
    sync_symlinks,
    toggle_mod,
)
from mod_manager.models import ALWAYS_ON, AppState, load_state, save_state
from mod_manager.tui import MainTUI, _complete_dir_path


class ModManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = self.root / "mods_store"
        self.mods_dir = self.root / "Mods"
        self.store.mkdir()
        self.mods_dir.mkdir()

        # Create sample store structure: author/mod
        (self.store / "author1" / "raiden_summer").mkdir(parents=True)
        (self.store / "author2" / "raiden_kimono").mkdir(parents=True)
        (self.store / "author1" / "hud_fix").mkdir(parents=True)
        # Hidden dir and loose file should be ignored
        (self.store / ".git").mkdir()
        (self.store / "author1" / ".DS_Store").write_text("x", encoding="utf-8")
        (self.store / "readme.txt").write_text("x", encoding="utf-8")

        self.state = AppState(
            mods_store=str(self.store),
            mods_dir=str(self.mods_dir),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_scan_store_ignores_hidden_and_files(self) -> None:
        found = scan_store(self.store)
        self.assertEqual(
            found,
            [
                ("author1", "hud_fix"),
                ("author1", "raiden_summer"),
                ("author2", "raiden_kimono"),
            ],
        )

    def test_character_exclusivity_and_toggle(self) -> None:
        discover_and_merge(self.state)
        assign_mod(self.state, "author1/raiden_summer", "Raiden")
        assign_mod(self.state, "author2/raiden_kimono", "Raiden")

        # Neither enabled initially
        self.assertFalse((self.mods_dir / "author1__raiden_summer").exists())
        self.assertFalse((self.mods_dir / "author2__raiden_kimono").exists())

        # Enable first mod
        res1 = toggle_mod(self.state, "author1/raiden_summer")
        self.assertTrue(res1.enabled)
        self.assertEqual(res1.disabled_others, [])
        link1 = self.mods_dir / "author1__raiden_summer"
        self.assertTrue(link1.is_symlink())
        self.assertEqual(link1.resolve(), (self.store / "author1" / "raiden_summer").resolve())

        # Enabling second mod for same character disables first and removes its symlink
        res2 = toggle_mod(self.state, "author2/raiden_kimono")
        self.assertTrue(res2.enabled)
        self.assertEqual(res2.disabled_others, ["author1/raiden_summer"])
        self.assertFalse(self.state.mods["author1/raiden_summer"].enabled)
        self.assertFalse(link1.exists())
        link2 = self.mods_dir / "author2__raiden_kimono"
        self.assertTrue(link2.is_symlink())

        # Toggling active mod off leaves 0 enabled for character
        res3 = toggle_mod(self.state, "author2/raiden_kimono")
        self.assertFalse(res3.enabled)
        self.assertFalse(link2.exists())

    def test_always_on_auto_enabled_and_toggleable(self) -> None:
        discover_and_merge(self.state)
        assign_mod(self.state, "author1/hud_fix", ALWAYS_ON)

        self.assertTrue(self.state.mods["author1/hud_fix"].enabled)
        link = self.mods_dir / "author1__hud_fix"
        self.assertTrue(link.is_symlink())

        # User can still manually toggle it off and back on
        res_off = toggle_mod(self.state, "author1/hud_fix")
        self.assertFalse(res_off.enabled)
        self.assertFalse(link.exists())

        res_on = toggle_mod(self.state, "author1/hud_fix")
        self.assertTrue(res_on.enabled)
        self.assertTrue(link.is_symlink())

    def test_unmanaged_files_and_symlinks_untouched(self) -> None:
        unmanaged_dir = self.mods_dir / "manual_mod"
        unmanaged_dir.mkdir()
        external_target = self.root / "external_mod"
        external_target.mkdir()
        external_link = self.mods_dir / "external_link"
        external_link.symlink_to(external_target)

        # Colliding unmanaged directory matching author__mod name
        collision = self.mods_dir / "author1__raiden_summer"
        collision.mkdir()

        discover_and_merge(self.state)
        assign_mod(self.state, "author1/raiden_summer", "Raiden")
        res = toggle_mod(self.state, "author1/raiden_summer")

        # Collision prevented enabling without touching unmanaged folder
        self.assertFalse(res.enabled)
        self.assertTrue(res.warnings)
        self.assertTrue(collision.is_dir() and not collision.is_symlink())
        self.assertTrue(unmanaged_dir.is_dir())
        self.assertTrue(external_link.is_symlink())

    def test_removed_mod_cleans_stale_symlink(self) -> None:
        discover_and_merge(self.state)
        assign_mod(self.state, "author1/hud_fix", ALWAYS_ON)
        link = self.mods_dir / "author1__hud_fix"
        self.assertTrue(link.is_symlink())

        # Delete mod from store externally
        (self.store / "author1" / "hud_fix").rmdir()
        added, removed = discover_and_merge(self.state)
        self.assertEqual(added, [])
        self.assertEqual(removed, ["author1/hud_fix"])

        sync_symlinks(self.state)
        self.assertFalse(link.is_symlink())
        self.assertFalse(link.exists())

    def test_persistence_roundtrip(self) -> None:
        discover_and_merge(self.state)
        assign_mod(self.state, "author1/hud_fix", ALWAYS_ON)
        assign_mod(self.state, "author1/raiden_summer", "Raiden")
        self.assertFalse(self.state.init_completed)
        assign_mod(self.state, "author2/raiden_kimono", "Raiden")
        toggle_mod(self.state, "author1/raiden_summer")

        cfg = self.root / "config.json"
        save_state(self.state, cfg)
        reloaded = load_state(cfg)
        assert reloaded is not None

        self.assertEqual(reloaded.mods_store, str(self.store))
        self.assertEqual(reloaded.mods_dir, str(self.mods_dir))
        self.assertTrue(reloaded.init_completed)
        self.assertEqual(reloaded.known_characters(), ["Raiden"])
        self.assertTrue(reloaded.mods["author1/hud_fix"].enabled)
        self.assertTrue(reloaded.mods["author1/raiden_summer"].enabled)
        self.assertFalse(reloaded.mods["author2/raiden_kimono"].enabled)
        self.assertEqual(reloaded.mods["author1/raiden_summer"].category, "Raiden")

    def test_tui_row_building_and_dir_completion(self) -> None:
        discover_and_merge(self.state)
        assign_mod(self.state, "author1/hud_fix", ALWAYS_ON)
        assign_mod(self.state, "author1/raiden_summer", "Raiden")
        assign_mod(self.state, "author2/raiden_kimono", "Raiden")

        tui = MainTUI(stdscr=None, state=self.state, config_path=None)  # type: ignore[arg-type]
        char_rows = tui._build_rows()
        group_labels = [r.label for r in char_rows if r.kind == "group"]
        self.assertEqual(group_labels, ["★ Always On", "Raiden"])

        tui.view_mode = "author"
        author_rows = tui._build_rows()
        author_labels = [r.label for r in author_rows if r.kind == "group"]
        self.assertEqual(author_labels, ["author1", "author2"])

        tui.filter_text = "kimono"
        filtered_mods = [r.mod_id for r in tui._build_rows() if r.kind == "mod"]
        self.assertEqual(filtered_mods, ["author2/raiden_kimono"])

        completed, matches = _complete_dir_path(f"{self.store}/auth")
        self.assertEqual(matches, ["author1", "author2"])
        self.assertEqual(completed, f"{self.store}/author")


if __name__ == "__main__":
    unittest.main()
