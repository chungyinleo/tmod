"""Unit tests for tmod core models and symlink management."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tmod.manager import (
    AuthorConflictResolution,
    apply_new_mod_selections,
    assign_mod,
    default_staged_enable_set,
    discover_and_merge,
    find_author_merge_conflicts,
    find_character_collision,
    guess_character_for_mod,
    list_backups,
    original_name_from_backup,
    remove_mod_to_backup,
    rename_character,
    rename_or_merge_author,
    restore_backup,
    scan_store,
    sync_symlinks,
    toggle_all_staged_mods,
    toggle_mod,
    toggle_staged_mod,
)
from tmod.models import ALWAYS_ON, AppState, ModEntry, ModSource, load_state, save_state
from tmod.tui import MainTUI, _complete_dir_path, review_new_mods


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

        cfg = self.root / "mods_data.json"
        save_state(self.state, cfg)
        reloaded = load_state(cfg, mods_store=str(self.store))
        assert reloaded is not None

        self.assertEqual(reloaded.mods_store, str(self.store))
        self.assertEqual(reloaded.mods_dir, str(self.mods_dir))
        self.assertTrue(reloaded.init_completed)
        self.assertEqual(reloaded.known_characters(), ["Raiden"])
        self.assertTrue(reloaded.mods["author1/hud_fix"].enabled)
        self.assertTrue(reloaded.mods["author1/raiden_summer"].enabled)
        self.assertFalse(reloaded.mods["author2/raiden_kimono"].enabled)
        self.assertEqual(reloaded.mods["author1/raiden_summer"].category, "Raiden")

        # Standalone mode with include_store=True also persists mods_store
        standalone = self.root / "standalone.json"
        save_state(self.state, standalone, include_store=True)
        reloaded_standalone = load_state(standalone)
        assert reloaded_standalone is not None
        self.assertEqual(reloaded_standalone.mods_store, str(self.store))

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

    def test_rename_and_merge_character(self) -> None:
        discover_and_merge(self.state)
        assign_mod(self.state, "author1/raiden_summer", "raiden")
        assign_mod(self.state, "author2/raiden_kimono", "Ei")
        toggle_mod(self.state, "author1/raiden_summer")
        toggle_mod(self.state, "author2/raiden_kimono")

        # Case-only rename on same character is not a collision
        self.assertIsNone(find_character_collision(self.state, "raiden", "Raiden"))
        res_cap = rename_character(self.state, "raiden", "Raiden")
        self.assertFalse(res_cap.merged)
        self.assertEqual(self.state.mods["author1/raiden_summer"].category, "Raiden")
        self.assertTrue(self.state.mods["author1/raiden_summer"].enabled)
        self.assertIn("Raiden", self.state.known_characters())
        self.assertNotIn("raiden", self.state.known_characters())

        # Merging Ei -> raiden detects existing Raiden and preserves Raiden's active mod
        self.assertEqual(find_character_collision(self.state, "Ei", "raiden"), "Raiden")
        res_merge = rename_character(self.state, "Ei", "raiden")
        self.assertTrue(res_merge.merged)
        self.assertEqual(res_merge.new_name, "Raiden")
        self.assertEqual(res_merge.disabled_mods, ["author2/raiden_kimono"])
        self.assertEqual(self.state.mods["author2/raiden_kimono"].category, "Raiden")
        self.assertFalse(self.state.mods["author2/raiden_kimono"].enabled)
        self.assertTrue(self.state.mods["author1/raiden_summer"].enabled)
        self.assertFalse((self.mods_dir / "author2__raiden_kimono").exists())
        self.assertTrue((self.mods_dir / "author1__raiden_summer").is_symlink())

    def test_rename_author_updates_store_and_symlinks(self) -> None:
        discover_and_merge(self.state)
        assign_mod(self.state, "author1/hud_fix", ALWAYS_ON)
        assign_mod(self.state, "author1/raiden_summer", "Raiden")
        toggle_mod(self.state, "author1/raiden_summer")

        res = rename_or_merge_author(self.state, "author1", "AuthorOne")
        self.assertFalse(res.merged)
        self.assertEqual(res.moved_count, 2)
        self.assertFalse((self.store / "author1").exists())
        self.assertTrue((self.store / "AuthorOne" / "hud_fix").is_dir())
        self.assertTrue((self.store / "AuthorOne" / "raiden_summer").is_dir())

        self.assertNotIn("author1/hud_fix", self.state.mods)
        self.assertTrue(self.state.mods["AuthorOne/hud_fix"].enabled)
        self.assertTrue(self.state.mods["AuthorOne/raiden_summer"].enabled)
        self.assertEqual(self.state.mods["AuthorOne/raiden_summer"].category, "Raiden")

        self.assertFalse((self.mods_dir / "author1__hud_fix").exists())
        self.assertFalse((self.mods_dir / "author1__raiden_summer").exists())
        self.assertTrue((self.mods_dir / "AuthorOne__hud_fix").is_symlink())
        self.assertTrue((self.mods_dir / "AuthorOne__raiden_summer").is_symlink())
        self.assertEqual(
            (self.mods_dir / "AuthorOne__raiden_summer").resolve(),
            (self.store / "AuthorOne" / "raiden_summer").resolve(),
        )

    def test_merge_author_conflict_resolutions(self) -> None:
        # Build three overlapping mods and one non-overlapping mod under author1 -> author2
        for folder in ("shared_rename", "shared_keep_in", "shared_keep_ex", "unique_in"):
            p = self.store / "author1" / folder
            p.mkdir(parents=True)
            (p / "marker.txt").write_text(f"from_author1_{folder}", encoding="utf-8")
        for folder in ("shared_rename", "shared_keep_in", "shared_keep_ex"):
            p = self.store / "author2" / folder
            p.mkdir(parents=True)
            (p / "marker.txt").write_text(f"from_author2_{folder}", encoding="utf-8")

        discover_and_merge(self.state)
        assign_mod(self.state, "author1/shared_rename", ALWAYS_ON)
        assign_mod(self.state, "author1/shared_keep_in", "CharA")
        toggle_mod(self.state, "author1/shared_keep_in")
        assign_mod(self.state, "author1/shared_keep_ex", "CharB")
        toggle_mod(self.state, "author1/shared_keep_ex")
        assign_mod(self.state, "author2/shared_keep_ex", "CharC")
        toggle_mod(self.state, "author2/shared_keep_ex")

        conflicts = find_author_merge_conflicts(self.state, "author1", "author2")
        self.assertEqual(conflicts, ["shared_keep_ex", "shared_keep_in", "shared_rename"])

        resolutions = {
            "shared_rename": AuthorConflictResolution(
                action="rename_incoming", new_name="shared_rename_v2"
            ),
            "shared_keep_in": AuthorConflictResolution(
                action="keep_incoming_backup_existing"
            ),
            "shared_keep_ex": AuthorConflictResolution(
                action="keep_existing_backup_incoming"
            ),
        }
        res = rename_or_merge_author(self.state, "author1", "author2", resolutions=resolutions)
        self.assertTrue(res.merged)
        self.assertEqual(len(res.backed_up), 2)
        self.assertEqual(res.renamed_mods, [("shared_rename", "shared_rename_v2")])

        # unique_in moved cleanly
        self.assertTrue((self.store / "author2" / "unique_in").is_dir())
        # shared_rename moved to shared_rename_v2 and kept symlink updated
        self.assertEqual(
            (self.store / "author2" / "shared_rename_v2" / "marker.txt").read_text(encoding="utf-8"),
            "from_author1_shared_rename",
        )
        self.assertTrue((self.mods_dir / "author2__shared_rename_v2").is_symlink())
        self.assertFalse((self.mods_dir / "author1__shared_rename").exists())

        # shared_keep_in replaced author2's folder with author1's and backed up author2's
        self.assertEqual(
            (self.store / "author2" / "shared_keep_in" / "marker.txt").read_text(encoding="utf-8"),
            "from_author1_shared_keep_in",
        )
        self.assertTrue((self.mods_dir / "author2__shared_keep_in").is_symlink())
        self.assertFalse((self.mods_dir / "author1__shared_keep_in").exists())

        # shared_keep_ex kept author2's folder and backed up author1's (unlinking author1's symlink)
        self.assertEqual(
            (self.store / "author2" / "shared_keep_ex" / "marker.txt").read_text(encoding="utf-8"),
            "from_author2_shared_keep_ex",
        )
        self.assertTrue((self.mods_dir / "author2__shared_keep_ex").is_symlink())
        self.assertFalse((self.mods_dir / "author1__shared_keep_ex").exists())

        backups = list_backups(self.state)
        self.assertEqual(len(backups), 2)

    def test_guess_character_for_mod(self) -> None:
        chars = ["Hu Tao", "Raiden Shogun", "Soldier 11", "Yae Miko"]

        # Full normalized match
        m1 = ModEntry(author="a", name="hutao_summer_dress")
        self.assertEqual(guess_character_for_mod(m1, chars), "Hu Tao")

        # Multi-word character: matching 1 string is enough
        m2 = ModEntry(author="a", name="shogun_kimono_v2")
        self.assertEqual(guess_character_for_mod(m2, chars), "Raiden Shogun")

        # Archive filename match when folder name doesn't mention character
        m3 = ModEntry(
            author="a",
            name="CoolOutfit",
            source=ModSource(
                provider="gamebanana",
                url="https://gamebanana.com/mods/1",
                mod_id=1,
                file_id=2,
                file_name="mikoskin_final.7z",
                file_ts=0,
                mod_ts=0,
            ),
        )
        self.assertEqual(guess_character_for_mod(m3, chars), "Yae Miko")

        # Short token boundary protection: 'Hu' should not match 'Hud_Fix', '11' should not match 'v11'
        m_hud = ModEntry(author="a", name="Hud_Fix_v11")
        self.assertIsNone(guess_character_for_mod(m_hud, chars))

        m_11 = ModEntry(author="a", name="11_BlackOutfit")
        self.assertEqual(guess_character_for_mod(m_11, chars), "Soldier 11")

        # Stops at the first match in characters list order
        m_both = ModEntry(author="a", name="hutao_and_raiden_pack")
        self.assertEqual(guess_character_for_mod(m_both, chars), "Hu Tao")

    def test_new_mod_staged_review_exclusivity_cancel_and_confirm(self) -> None:
        # Existing active mod on Raiden before new mods arrive
        discover_and_merge(self.state)
        assign_mod(self.state, "author1/raiden_summer", "Raiden")
        toggle_mod(self.state, "author1/raiden_summer")
        self.assertTrue((self.mods_dir / "author1__raiden_summer").is_symlink())

        # Add 3 new mods on disk: two for Raiden, one Always On
        (self.store / "author3" / "raiden_new_a").mkdir(parents=True)
        (self.store / "author3" / "raiden_new_b").mkdir(parents=True)
        (self.store / "author3" / "new_hud").mkdir(parents=True)
        added, _ = discover_and_merge(self.state)
        self.assertEqual(
            sorted(added),
            ["author3/new_hud", "author3/raiden_new_a", "author3/raiden_new_b"],
        )

        # Deferred assignment must NOT enable Always On or touch symlinks yet
        assign_mod(
            self.state,
            "author3/new_hud",
            ALWAYS_ON,
            auto_enable_always_on=False,
            sync=False,
        )
        assign_mod(
            self.state,
            "author2/raiden_kimono",
            "Raiden",
            auto_enable_always_on=False,
            sync=False,
        )
        assign_mod(
            self.state,
            "author3/raiden_new_a",
            "Raiden",
            auto_enable_always_on=False,
            sync=False,
        )
        assign_mod(
            self.state,
            "author3/raiden_new_b",
            "Raiden",
            auto_enable_always_on=False,
            sync=False,
        )
        new_ids = [
            "author3/new_hud",
            "author2/raiden_kimono",
            "author3/raiden_new_a",
            "author3/raiden_new_b",
        ]
        self.assertFalse(self.state.mods["author3/new_hud"].enabled)
        self.assertFalse((self.mods_dir / "author3__new_hud").exists())
        self.assertTrue(self.state.mods["author1/raiden_summer"].enabled)

        # Default staged set enables Always On + 1 mod per character
        staged = default_staged_enable_set(self.state, new_ids)
        self.assertIn("author3/new_hud", staged)
        raiden_staged = [m for m in staged if self.state.mods[m].category == "Raiden"]
        self.assertEqual(len(raiden_staged), 1)

        # Switching within Raiden keeps only 1 staged for Raiden
        toggle_staged_mod(self.state, staged, "author3/raiden_new_b")
        raiden_staged2 = [m for m in staged if self.state.mods[m].category == "Raiden"]
        self.assertEqual(raiden_staged2, ["author3/raiden_new_b"])

        # Toggle all off, then back on
        staged = toggle_all_staged_mods(self.state, new_ids, staged)
        self.assertEqual(staged, set())
        staged = toggle_all_staged_mods(self.state, new_ids, staged)
        self.assertIn("author3/new_hud", staged)
        self.assertEqual(
            len([m for m in staged if self.state.mods[m].category == "Raiden"]), 1
        )

        # TUI review: pressing Esc cancels without enabling new mods or disabling existing Raiden mod
        class _SeqWin:
            def __init__(self, seq: list[str]) -> None:
                self._seq = list(seq)

            def getmaxyx(self) -> tuple[int, int]:
                return (24, 100)

            def erase(self) -> None:
                pass

            def refresh(self) -> None:
                pass

            def addstr(self, *_args, **_kwargs) -> None:
                pass

            def get_wch(self) -> str:
                return self._seq.pop(0)

        cfg = self.root / "mods_data.json"
        with mock.patch("tmod.tui.curses.has_colors", return_value=False):
            cancel_res = review_new_mods(_SeqWin(["\x1b"]), self.state, new_ids, cfg)  # type: ignore[arg-type]
        self.assertIsNone(cancel_res)
        self.assertTrue(self.state.mods["author1/raiden_summer"].enabled)
        self.assertTrue((self.mods_dir / "author1__raiden_summer").is_symlink())
        self.assertFalse(self.state.mods["author3/new_hud"].enabled)
        self.assertFalse((self.mods_dir / "author3__new_hud").exists())

        # TUI review: toggle all off ('a'), toggle all back on ('a'), move down to raiden_new_b ('j','j'), Space, Enter
        # Wait: sorted rows are:
        # 0: group Always On, 1: author3/new_hud, 2: group Raiden, 3: author2/raiden_kimono, 4: author3/raiden_new_a, 5: author3/raiden_new_b
        # Initial cursor starts on row 1 (author3/new_hud). Move down 4 -> row 5 (author3/raiden_new_b).
        keys = ["a", "a", "j", "j", "j", "j", " ", "\n"]
        with mock.patch("tmod.tui.curses.has_colors", return_value=False):
            confirm_res = review_new_mods(_SeqWin(keys), self.state, new_ids, cfg)  # type: ignore[arg-type]
        assert confirm_res is not None
        enabled_ids, disabled_others, _ = confirm_res
        self.assertEqual(sorted(enabled_ids), ["author3/new_hud", "author3/raiden_new_b"])
        self.assertEqual(disabled_others, ["author1/raiden_summer"])
        self.assertFalse(self.state.mods["author1/raiden_summer"].enabled)
        self.assertFalse((self.mods_dir / "author1__raiden_summer").exists())
        self.assertTrue((self.mods_dir / "author3__new_hud").is_symlink())
        self.assertTrue((self.mods_dir / "author3__raiden_new_b").is_symlink())
        self.assertFalse((self.mods_dir / "author2__raiden_kimono").exists())

    def test_remove_mod_to_backup_and_tui_confirmation(self) -> None:
        discover_and_merge(self.state)
        assign_mod(self.state, "author1/hud_fix", ALWAYS_ON)
        assign_mod(self.state, "author1/raiden_summer", "Raiden")
        assign_mod(self.state, "author2/raiden_kimono", "SoloChar")
        toggle_mod(self.state, "author2/raiden_kimono")

        cfg = self.root / "mods_data.json"
        save_state(self.state, cfg)
        tui = MainTUI(stdscr=None, state=self.state, config_path=cfg)  # type: ignore[arg-type]
        rows = tui._build_rows()
        kimono_idx = next(i for i, r in enumerate(rows) if r.mod_id == "author2/raiden_kimono")
        tui.cursor = kimono_idx

        # Cancelling leaves mod, symlink, and author dir untouched
        with mock.patch("tmod.tui._prompt_yes_no", return_value=False):
            tui._handle_remove_mod(rows)
        self.assertIn("author2/raiden_kimono", self.state.mods)
        self.assertTrue((self.store / "author2" / "raiden_kimono").is_dir())
        self.assertTrue((self.mods_dir / "author2__raiden_kimono").is_symlink())

        # Confirming moves enabled mod to .backups, unlinks symlink, removes empty author2 dir, keeps character
        with mock.patch("tmod.tui._prompt_yes_no", return_value=True):
            tui._handle_remove_mod(rows)
        self.assertNotIn("author2/raiden_kimono", self.state.mods)
        self.assertFalse((self.store / "author2").exists())
        self.assertFalse((self.mods_dir / "author2__raiden_kimono").exists())
        self.assertIn("SoloChar", self.state.known_characters())
        self.assertEqual(len(list_backups(self.state)), 1)

        # Removing one mod from author1 leaves author1 dir intact with remaining mod
        backup_path, _ = remove_mod_to_backup(self.state, "author1/hud_fix")
        self.assertIsNotNone(backup_path)
        self.assertTrue(backup_path.is_dir())  # type: ignore[union-attr]
        self.assertNotIn("author1/hud_fix", self.state.mods)
        self.assertFalse((self.mods_dir / "author1__hud_fix").exists())
        self.assertTrue((self.store / "author1" / "raiden_summer").is_dir())
        self.assertEqual(len(list_backups(self.state)), 2)
        self.assertEqual(scan_store(self.store), [("author1", "raiden_summer")])

    def test_restore_backup_and_conflict_resolution(self) -> None:
        self.assertEqual(original_name_from_backup("raiden__20261218_195100"), "raiden")
        self.assertEqual(original_name_from_backup("raiden__20261218_195100_2"), "raiden")
        self.assertEqual(original_name_from_backup("plain_mod"), "plain_mod")

        # Create marker file in raiden_summer, remove to backup, then restore cleanly
        mod_dir = self.store / "author1" / "raiden_summer"
        (mod_dir / "marker.txt").write_text("backup_v1", encoding="utf-8")
        discover_and_merge(self.state)
        assign_mod(self.state, "author1/raiden_summer", "Raiden")
        remove_mod_to_backup(self.state, "author1/raiden_summer")
        backups = list_backups(self.state)
        self.assertEqual(len(backups), 1)

        entry, replaced, _ = restore_backup(self.state, backups[0])
        self.assertIsNone(replaced)
        self.assertEqual(entry.mod_id, "author1/raiden_summer")
        self.assertTrue(entry.is_unassigned)
        self.assertEqual((mod_dir / "marker.txt").read_text(encoding="utf-8"), "backup_v1")
        self.assertEqual(list_backups(self.state), [])
        self.assertFalse((self.store / ".backups").exists())

        # Create conflict: remove backup_v1, put v2 at same path and enable it
        remove_mod_to_backup(self.state, "author1/raiden_summer")
        v1_backup = list_backups(self.state)[0]
        mod_dir.mkdir(parents=True)
        (mod_dir / "marker.txt").write_text("current_v2", encoding="utf-8")
        discover_and_merge(self.state)
        assign_mod(self.state, "author1/raiden_summer", "Raiden")
        toggle_mod(self.state, "author1/raiden_summer")

        # Without replace_existing raises FileExistsError
        with self.assertRaises(FileExistsError):
            restore_backup(self.state, v1_backup)

        # With rename target_name restores side-by-side without touching current_v2
        renamed_entry, replaced_none, _ = restore_backup(
            self.state, v1_backup, target_name="raiden_summer_old"
        )
        self.assertIsNone(replaced_none)
        self.assertEqual(renamed_entry.mod_id, "author1/raiden_summer_old")
        self.assertEqual((mod_dir / "marker.txt").read_text(encoding="utf-8"), "current_v2")
        self.assertEqual(
            (self.store / "author1" / "raiden_summer_old" / "marker.txt").read_text(encoding="utf-8"),
            "backup_v1",
        )
        self.assertTrue((self.mods_dir / "author1__raiden_summer").is_symlink())

        # Move raiden_summer_old back to backups and restore with replace_existing=True
        remove_mod_to_backup(self.state, "author1/raiden_summer_old")
        old_backup = list_backups(self.state)[0]
        replaced_entry, replaced_backup, _ = restore_backup(
            self.state, old_backup, target_name="raiden_summer", replace_existing=True
        )
        self.assertIsNotNone(replaced_backup)
        self.assertEqual(replaced_entry.mod_id, "author1/raiden_summer")
        self.assertFalse(replaced_entry.enabled)
        self.assertFalse((self.mods_dir / "author1__raiden_summer").exists())
        self.assertEqual((mod_dir / "marker.txt").read_text(encoding="utf-8"), "backup_v1")
        # Previous current_v2 was moved to .backups
        self.assertEqual(
            (replaced_backup / "marker.txt").read_text(encoding="utf-8"),  # type: ignore[operator]
            "current_v2",
        )


if __name__ == "__main__":
    unittest.main()
