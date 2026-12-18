"""Unit tests for multi-game config.json + <mods_store>/mods_data.json, migration, and recovery."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import zipfile

from mod_manager.gamebanana import GBFile, GBModInfo, GameBananaUnavailableError
from mod_manager.manager import find_missing_mods, scan_store, sync_symlinks
from mod_manager.models import (
    AppState,
    CommonConfig,
    ModEntry,
    ModSource,
    backup_game_json,
    common_config_path,
    game_data_path,
    is_legacy_config_file,
    is_valid_game_json,
    load_common_config,
    load_state,
    migrate_legacy_config,
    save_common_config,
    save_state,
)
from mod_manager.tui import _recover_missing_mods


class MultiGameTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_common_config_and_store_mods_data_migration(self) -> None:
        store = self.root / "store_zzz"
        mods_dir = self.root / "mods_zzz"
        (store / "AuthorX" / "Mod1").mkdir(parents=True)
        mods_dir.mkdir()

        legacy_path = common_config_path(self.cfg_dir)
        legacy_payload = {
            "version": 1,
            "mods_store": str(store),
            "mods_dir": str(mods_dir),
            "last_import_path": "/tmp/imports",
            "last_import_author": "AuthorX",
            "init_completed": True,
            "extractors_checked": True,
            "extractors": {"zip": "builtin", "7z": "/usr/bin/7zz"},
            "characters": ["Miyabi"],
            "mods": {
                "AuthorX/Mod1": {
                    "author": "AuthorX",
                    "name": "Mod1",
                    "category": "Miyabi",
                    "enabled": True,
                }
            },
        }
        legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
        self.assertTrue(is_legacy_config_file(legacy_path))
        self.assertIsNone(load_common_config(self.cfg_dir))

        common, state, gpath = migrate_legacy_config(legacy_path, "zzz", self.cfg_dir)
        self.assertFalse(is_legacy_config_file(legacy_path))
        self.assertTrue((self.cfg_dir / "config.json.migrated").is_file())
        self.assertEqual(gpath, game_data_path(store))
        assert gpath is not None and gpath.is_file()

        # Verify config.json holds common fields + games map (with mods_store)
        reloaded_common = load_common_config(self.cfg_dir)
        assert reloaded_common is not None
        self.assertEqual(reloaded_common.games, {"zzz": str(store.resolve())})
        self.assertEqual(reloaded_common.last_game, "zzz")
        self.assertEqual(reloaded_common.last_import_path, "/tmp/imports")
        self.assertEqual(reloaded_common.last_import_author, "AuthorX")
        self.assertEqual(reloaded_common.extractors, {"zip": "builtin", "7z": "/usr/bin/7zz"})

        # Verify <mods_store>/mods_data.json stores mods_dir (not mods_store) and is ignored by scan_store
        raw_game = json.loads(gpath.read_text(encoding="utf-8"))
        self.assertNotIn("mods_store", raw_game)
        self.assertNotIn("extractors", raw_game)
        self.assertNotIn("last_import_path", raw_game)
        self.assertEqual(raw_game["mods_dir"], str(mods_dir))
        self.assertEqual(scan_store(store), [("AuthorX", "Mod1")])

        reloaded_state = load_state(gpath, mods_store=str(store.resolve()))
        assert reloaded_state is not None
        self.assertEqual(reloaded_state.mods_store, str(store.resolve()))
        self.assertEqual(reloaded_state.known_characters(), ["Miyabi"])

    def test_recover_existing_store_mods_data_json(self) -> None:
        store = self.root / "store_genshin"
        mods_dir = self.root / "Mods"
        (store / "AuthorA" / "PresentMod").mkdir(parents=True)
        mods_dir.mkdir()

        common = CommonConfig(
            games={},
            extractors={"zip": "builtin"},
            extractors_checked=True,
        )
        save_common_config(common, self.cfg_dir)

        state = AppState(mods_store=str(store), mods_dir=str(mods_dir), init_completed=True)
        state.mods["AuthorA/PresentMod"] = ModEntry("AuthorA", "PresentMod", "Raiden", True)
        state.mods["AuthorB/RecoverableGB"] = ModEntry(
            "AuthorB",
            "RecoverableGB",
            "Hu Tao",
            True,
            source=ModSource("gamebanana", "https://gamebanana.com/mods/10", 10, 101, "rec.zip", 100, 100),
        )
        state.mods["AuthorC/DeadGB"] = ModEntry(
            "AuthorC",
            "DeadGB",
            "Furina",
            False,
            source=ModSource("gamebanana", "https://gamebanana.com/mods/20", 20, 201, "dead.zip", 100, 100),
        )
        state.mods["AuthorD/MissingLocal"] = ModEntry("AuthorD", "MissingLocal", "Ayaka", False)

        gpath = game_data_path(store)
        save_state(state, gpath)
        self.assertTrue(is_valid_game_json(gpath))

        # Backup is stored under <cfg_dir>/game_backups/<game>/ (not polluting mods_store)
        backup_path = backup_game_json("genshin", gpath, self.cfg_dir)
        self.assertTrue(backup_path.is_file())
        self.assertIn("game_backups", str(backup_path))

        self.assertEqual(
            [m.mod_id for m in find_missing_mods(state)],
            ["AuthorB/RecoverableGB", "AuthorC/DeadGB", "AuthorD/MissingLocal"],
        )

        fake_zip_src = self.root / "dl_payload.zip"
        with zipfile.ZipFile(fake_zip_src, "w") as zf:
            zf.writestr("mod.ini", "[Restored]\n")

        def _fake_fetch(mod_id: int, timeout: float = 15.0) -> GBModInfo:
            if mod_id == 10:
                return GBModInfo(
                    mod_id=10,
                    name="RecoverableGB",
                    author="AuthorB",
                    profile_url="https://gamebanana.com/mods/10",
                    date_added=100,
                    date_modified=100,
                    date_updated=100,
                    files=[
                        GBFile(
                            file_id=101,
                            filename="rec.zip",
                            size_bytes=50,
                            download_url="https://gamebanana.com/dl/101",
                            date_added=100,
                            archived=False,
                        )
                    ],
                )
            raise GameBananaUnavailableError("Mod trashed")

        def _fake_download(url: str, dest_path: Path, progress_cb=None, timeout: float = 120.0) -> Path:
            dest_path.write_bytes(fake_zip_src.read_bytes())
            return dest_path

        with (
            mock.patch("mod_manager.tui._show_missing_mods_dialog", return_value=True),
            mock.patch("mod_manager.tui._draw_busy"),
            mock.patch("mod_manager.tui._draw_parallel_progress"),
            mock.patch("mod_manager.tui.fetch_mod_info", side_effect=_fake_fetch),
            mock.patch("mod_manager.tui.download_file", side_effect=_fake_download),
        ):
            restored, pruned_unavail, pruned_other = _recover_missing_mods(
                stdscr=None,  # type: ignore[arg-type]
                common=common,
                new_state=state,
                game_name="genshin",
                backup_path=backup_path,
            )

        sync_symlinks(state)
        self.assertEqual(restored, 1)
        self.assertEqual(pruned_unavail, 1)
        self.assertEqual(pruned_other, 1)

        self.assertIn("AuthorA/PresentMod", state.mods)
        self.assertIn("AuthorB/RecoverableGB", state.mods)
        self.assertNotIn("AuthorC/DeadGB", state.mods)
        self.assertNotIn("AuthorD/MissingLocal", state.mods)

        self.assertEqual(state.mods["AuthorB/RecoverableGB"].category, "Hu Tao")
        self.assertTrue(state.mods["AuthorB/RecoverableGB"].enabled)
        self.assertTrue((store / "AuthorB" / "RecoverableGB" / "mod.ini").is_file())
        self.assertTrue((mods_dir / "AuthorA__PresentMod").is_symlink())
        self.assertTrue((mods_dir / "AuthorB__RecoverableGB").is_symlink())

        backed_up_state = load_state(backup_path, mods_store=str(store))
        assert backed_up_state is not None
        self.assertIn("AuthorD/MissingLocal", backed_up_state.mods)
        self.assertIn("AuthorC/DeadGB", backed_up_state.mods)


if __name__ == "__main__":
    unittest.main()
