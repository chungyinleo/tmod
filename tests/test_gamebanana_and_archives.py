"""Unit tests for GameBanana parsing, archive extraction, backups, and updates."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import zipfile

from mod_manager.archive import ArchiveError, archive_stem, detect_extractors, extract_archive_to_dir
from mod_manager.gamebanana import (
    GameBananaError,
    evaluate_mod_update,
    parse_gamebanana_url,
    parse_mod_profile_payload,
    sanitize_folder_name,
)
from mod_manager.manager import (
    assign_mod,
    clean_backups,
    discover_and_merge,
    discover_import_items,
    ensure_extractors,
    install_mod_from_archive,
    install_mod_from_folder,
    install_staged_mod,
    known_authors,
    list_backups,
    scan_store,
    toggle_mod,
)
from mod_manager.models import (
    AppState,
    CommonConfig,
    ModEntry,
    ModSource,
    load_common_config,
    load_state,
    save_common_config,
    save_state,
)
from mod_manager.tui import _prompt_multi_urls, prompt_pick_author


class GameBananaAndArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = self.root / "mods_store"
        self.mods_dir = self.root / "Mods"
        self.store.mkdir()
        self.mods_dir.mkdir()
        self.common = CommonConfig()
        self.state = AppState(mods_store=str(self.store), mods_dir=str(self.mods_dir))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parse_gamebanana_url_and_sanitize(self) -> None:
        self.assertEqual(parse_gamebanana_url("https://gamebanana.com/mods/500000"), 500000)
        self.assertEqual(parse_gamebanana_url("www.gamebanana.com/mods/download/12345"), 12345)
        self.assertEqual(parse_gamebanana_url("https://gamebanana.com/mods/999#FileInfo_1"), 999)
        with self.assertRaises(GameBananaError):
            parse_gamebanana_url("https://nexusmods.com/mods/123")
        with self.assertRaises(GameBananaError):
            parse_gamebanana_url("https://gamebanana.com/tools/123")

        self.assertEqual(sanitize_folder_name("../bad:name/here"), "_bad_name_here")
        self.assertEqual(sanitize_folder_name(".hidden_name"), "hidden_name")
        self.assertEqual(sanitize_folder_name("..."), "unnamed")

    def test_parse_payload_and_update_detection(self) -> None:
        payload = {
            "_idRow": 500000,
            "_sName": "Cool Mod",
            "_aSubmitter": {"_sName": "AuthorA"},
            "_sProfileUrl": "https://gamebanana.com/mods/500000",
            "_tsDateAdded": 1000,
            "_tsDateModified": 1500,
            "_tsDateUpdated": 2000,
            "_aFiles": [
                {
                    "_idRow": 10,
                    "_sFile": "cool_v1.7z",
                    "_nFilesize": 100,
                    "_sDownloadUrl": "https://gamebanana.com/dl/10",
                    "_tsDateAdded": 1000,
                    "_bIsArchived": True,
                    "_sDescription": "Old",
                },
                {
                    "_idRow": 11,
                    "_sFile": "cool_v2.7z",
                    "_nFilesize": 200,
                    "_sDownloadUrl": "https://gamebanana.com/dl/11",
                    "_tsDateAdded": 2000,
                    "_bIsArchived": False,
                    "_sDescription": "Latest",
                },
            ],
        }
        info = parse_mod_profile_payload(payload, 500000)
        self.assertEqual(info.author, "AuthorA")
        self.assertEqual(info.files[0].file_id, 11)  # active first

        old_mod = ModEntry(
            author="AuthorA",
            name="Cool Mod",
            category="Raiden",
            enabled=True,
            source=ModSource(
                provider="gamebanana",
                url=info.profile_url,
                mod_id=500000,
                file_id=10,
                file_name="cool_v1.7z",
                file_ts=1000,
                mod_ts=1000,
            ),
        )
        upd = evaluate_mod_update(old_mod, info)
        self.assertTrue(upd.has_update)
        self.assertEqual([f.file_id for f in upd.newer_files], [11])

        current_mod = ModEntry(
            author="AuthorA",
            name="Cool Mod",
            category="Raiden",
            enabled=True,
            source=ModSource(
                provider="gamebanana",
                url=info.profile_url,
                mod_id=500000,
                file_id=11,
                file_name="cool_v2.7z",
                file_ts=2000,
                mod_ts=2000,
            ),
        )
        up_to_date = evaluate_mod_update(current_mod, info)
        self.assertFalse(up_to_date.has_update)

    def test_extractor_detection_and_config_roundtrip(self) -> None:
        extractors = ensure_extractors(self.common)
        self.assertTrue(self.common.extractors_checked)
        self.assertIn("zip", extractors)
        # Verify 7zz / unar detection when present in environment
        detected = detect_extractors()
        self.assertEqual(extractors, detected)

        save_common_config(self.common, self.root)
        reloaded = load_common_config(self.root)
        assert reloaded is not None
        self.assertTrue(reloaded.extractors_checked)
        self.assertEqual(reloaded.extractors, extractors)

    def test_zip_extraction_no_ini_in_author_dir_and_path_traversal_blocked(self) -> None:
        # Case 1: Archive has loose mod.ini at archive root
        z_loose = self.root / "loose.zip"
        with zipfile.ZipFile(z_loose, "w") as zf:
            zf.writestr("mod.ini", "[TextureOverride]\n")
            zf.writestr("sub/nested.ini", "[Nested]\n")

        dest1 = self.store / "AuthorA" / "LooseMod"
        extract_archive_to_dir(z_loose, dest1, {"zip": "builtin"})
        self.assertTrue((dest1 / "mod.ini").is_file())
        self.assertTrue((dest1 / "sub" / "nested.ini").is_file())
        self.assertEqual(
            [p for p in (self.store / "AuthorA").iterdir() if p.is_file()],
            [],
        )

        # Case 2: Archive has single wrapper directory
        z_wrap = self.root / "wrapped.zip"
        with zipfile.ZipFile(z_wrap, "w") as zf:
            zf.writestr("WrapperFolder/mod.ini", "[Wrapped]\n")

        dest2 = self.store / "AuthorA" / "WrappedMod"
        extract_archive_to_dir(z_wrap, dest2, {"zip": "builtin"})
        self.assertTrue((dest2 / "mod.ini").is_file())
        self.assertFalse((dest2 / "WrapperFolder").exists())

        # Case 3: Path traversal blocked
        z_evil = self.root / "evil.zip"
        with zipfile.ZipFile(z_evil, "w") as zf:
            zf.writestr("../escape.ini", "bad")
        with self.assertRaises(ArchiveError):
            extract_archive_to_dir(z_evil, self.store / "AuthorA" / "EvilMod", {"zip": "builtin"})

    def test_7zz_extraction_if_available(self) -> None:
        extractors = ensure_extractors(self.common)
        cmd_7z = extractors.get("7z")
        if not cmd_7z:
            self.skipTest("No 7z extractor installed")

        src_dir = self.root / "pack_src" / "InnerMod"
        src_dir.mkdir(parents=True)
        (src_dir / "mod.ini").write_text("[Test7z]\n", encoding="utf-8")

        archive_7z = self.root / "sample.7z"
        subprocess.run(
            [cmd_7z, "a", str(archive_7z), str(src_dir)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        dest = self.store / "Author7z" / "Mod7z"
        extract_archive_to_dir(archive_7z, dest, extractors)
        self.assertTrue((dest / "mod.ini").is_file())

    def test_install_update_backup_and_clean(self) -> None:
        ensure_extractors(self.common)
        z_v1 = self.root / "v1.zip"
        with zipfile.ZipFile(z_v1, "w") as zf:
            zf.writestr("mod.ini", "version=1\n")

        src_v1 = ModSource(
            provider="gamebanana",
            url="https://gamebanana.com/mods/100",
            mod_id=100,
            file_id=1,
            file_name="v1.zip",
            file_ts=1000,
            mod_ts=1000,
        )
        entry, backup1, _ = install_mod_from_archive(
            self.state, z_v1, "AuthorA", "MyMod", src_v1
        )
        self.assertIsNone(backup1)
        assign_mod(self.state, entry.mod_id, "Raiden")
        toggle_mod(self.state, entry.mod_id)
        self.assertTrue(self.state.mods[entry.mod_id].enabled)
        self.assertTrue((self.mods_dir / "AuthorA__MyMod").is_symlink())

        # Collision without replace_existing raises FileExistsError
        with self.assertRaises(FileExistsError):
            install_mod_from_archive(self.state, z_v1, "AuthorA", "MyMod", src_v1)

        # Failed extraction during update must NOT touch existing mod or create backup
        bad_zip = self.root / "corrupt.zip"
        bad_zip.write_text("not a zip", encoding="utf-8")
        with self.assertRaises(Exception):
            install_mod_from_archive(
                self.state,
                bad_zip,
                "AuthorA",
                "MyMod",
                src_v1,
                replace_existing=True,
                preserve_assignment=True,
            )
        self.assertEqual(list_backups(self.state), [])
        self.assertEqual(
            (self.store / "AuthorA" / "MyMod" / "mod.ini").read_text(encoding="utf-8"),
            "version=1\n",
        )

        # Successful update backs up v1, preserves character & enabled state, keeps symlink valid
        z_v2 = self.root / "v2.zip"
        with zipfile.ZipFile(z_v2, "w") as zf:
            zf.writestr("mod.ini", "version=2\n")
        src_v2 = ModSource(
            provider="gamebanana",
            url="https://gamebanana.com/mods/100",
            mod_id=100,
            file_id=2,
            file_name="v2.zip",
            file_ts=2000,
            mod_ts=2000,
        )
        updated, backup2, _ = install_mod_from_archive(
            self.state,
            z_v2,
            "AuthorA",
            "MyMod",
            src_v2,
            replace_existing=True,
            preserve_assignment=True,
        )
        self.assertIsNotNone(backup2)
        self.assertEqual(updated.category, "Raiden")
        self.assertTrue(updated.enabled)
        self.assertEqual(updated.source.file_id if updated.source else None, 2)
        self.assertEqual(
            (self.store / "AuthorA" / "MyMod" / "mod.ini").read_text(encoding="utf-8"),
            "version=2\n",
        )
        self.assertTrue((self.mods_dir / "AuthorA__MyMod").is_symlink())

        # .backups is ignored by scan_store / discover_and_merge
        self.assertEqual(scan_store(self.store), [("AuthorA", "MyMod")])
        added, removed = discover_and_merge(self.state)
        self.assertEqual((added, removed), ([], []))

        backups = list_backups(self.state)
        self.assertEqual(len(backups), 1)
        self.assertTrue((backups[0].path / "mod.ini").is_file())

        # Explicit cleanup deletes backups
        removed_count, freed = clean_backups(self.state)
        self.assertEqual(removed_count, 1)
        self.assertGreater(freed, 0)
        self.assertEqual(list_backups(self.state), [])

    def test_install_staged_mod_and_multi_url_prompt(self) -> None:
        staged = self.root / "staged_mod"
        staged.mkdir()
        (staged / "mod.ini").write_text("[Staged]\n", encoding="utf-8")
        src = ModSource(
            provider="gamebanana",
            url="https://gamebanana.com/mods/777",
            mod_id=777,
            file_id=888,
            file_name="staged.zip",
            file_ts=500,
            mod_ts=500,
        )
        entry, backup, _ = install_staged_mod(
            self.state, staged, "AuthorB", "StagedMod", src
        )
        self.assertIsNone(backup)
        self.assertEqual(entry.mod_id, "AuthorB/StagedMod")
        self.assertTrue((self.store / "AuthorB" / "StagedMod" / "mod.ini").is_file())

        # Simulate typing two URLs separated by Enter, then Enter twice to submit
        import curses as _curses

        events: list[object] = (
            list("https://gamebanana.com/mods/1")
            + ["\n"]
            + list("https://gamebanana.com/mods/2")
            + ["\n", "\n"]
        )

        class _FakeWin:
            def __init__(self, seq: list[object]) -> None:
                self._seq = list(seq)
                self._timeout = -1

            def getmaxyx(self) -> tuple[int, int]:
                return (24, 80)

            def erase(self) -> None:
                pass

            def refresh(self) -> None:
                pass

            def addstr(self, *_args, **_kwargs) -> None:
                pass

            def timeout(self, ms: int) -> None:
                self._timeout = ms

            def get_wch(self) -> object:
                if not self._seq:
                    raise _curses.error("no input")
                if self._timeout >= 0:
                    # Simulate interactive pause after second Enter (no buffered paste char)
                    raise _curses.error("timed out")
                return self._seq.pop(0)

        with mock.patch("mod_manager.tui.curses.has_colors", return_value=False):
            urls = _prompt_multi_urls(_FakeWin(events))  # type: ignore[arg-type]
        self.assertEqual(
            urls,
            ["https://gamebanana.com/mods/1", "https://gamebanana.com/mods/2"],
        )

    def test_local_import_discovery_folder_install_and_remembered_path(self) -> None:
        drop = self.root / "downloads"
        drop.mkdir()
        (drop / "notes.txt").write_text("ignore me", encoding="utf-8")
        (drop / ".hidden_dir").mkdir()

        # Archive inside drop folder
        arc = drop / "patreon_raiden.tar.gz"
        self.assertEqual(archive_stem(arc), "patreon_raiden")

        import tarfile

        src_for_tar = self.root / "tar_src" / "InnerMod"
        src_for_tar.mkdir(parents=True)
        (src_for_tar / "mod.ini").write_text("[TarMod]\n", encoding="utf-8")
        with tarfile.open(arc, "w:gz") as tf:
            tf.add(src_for_tar, arcname="InnerMod")

        # Subfolder mod inside drop folder (with nested wrapper)
        sub_mod = drop / "HutaoMod"
        (sub_mod / "HutaoMod").mkdir(parents=True)
        (sub_mod / "HutaoMod" / "mod.ini").write_text("[FolderMod]\n", encoding="utf-8")

        is_single, items = discover_import_items(drop)
        self.assertFalse(is_single)
        self.assertEqual([p.name for p in items], ["HutaoMod", "patreon_raiden.tar.gz"])

        # Direct single mod folder (root contains .ini and no archives)
        direct_mod = self.root / "DirectMod"
        direct_mod.mkdir()
        (direct_mod / "mod.ini").write_text("[Direct]\n", encoding="utf-8")
        is_single2, items2 = discover_import_items(direct_mod)
        self.assertTrue(is_single2)
        self.assertEqual(items2, [direct_mod])

        # Install folder and archive under author
        e1, _, _ = install_mod_from_folder(self.state, sub_mod, "PatreonCreator", "HutaoMod")
        e2, _, _ = install_mod_from_archive(
            self.state, arc, "PatreonCreator", archive_stem(arc), source=None
        )
        self.assertIsNone(e1.source)
        self.assertIsNone(e2.source)
        self.assertTrue((self.store / "PatreonCreator" / "HutaoMod" / "mod.ini").is_file())
        self.assertTrue((self.store / "PatreonCreator" / "patreon_raiden" / "mod.ini").is_file())
        self.assertEqual(known_authors(self.state), ["PatreonCreator"])
        # Source folder in drop remains untouched
        self.assertTrue((sub_mod / "HutaoMod" / "mod.ini").is_file())

        # Remembered import path & author persist in common.json
        self.common.last_import_path = str(drop)
        self.common.last_import_author = "PatreonCreator"
        save_common_config(self.common, self.root)
        reloaded = load_common_config(self.root)
        assert reloaded is not None
        self.assertEqual(reloaded.last_import_path, str(drop))
        self.assertEqual(reloaded.last_import_author, "PatreonCreator")

        # Duplicate archive with same stem (e.g. .zip vs .tar.gz) triggers collision
        dup_zip = drop / "patreon_raiden.zip"
        with zipfile.ZipFile(dup_zip, "w") as zf:
            zf.writestr("mod.ini", "[Dup]\n")
        with self.assertRaises(FileExistsError):
            install_mod_from_archive(
                self.state, dup_zip, "PatreonCreator", archive_stem(dup_zip), source=None
            )

        # prompt_pick_author places cursor on default_author
        (self.store / "AlphaAuthor").mkdir()

        class _EnterWin:
            def getmaxyx(self) -> tuple[int, int]:
                return (24, 80)

            def erase(self) -> None:
                pass

            def refresh(self) -> None:
                pass

            def addstr(self, *_args, **_kwargs) -> None:
                pass

            def get_wch(self) -> str:
                return "\n"

        with mock.patch("mod_manager.tui.curses.has_colors", return_value=False):
            chosen_author = prompt_pick_author(
                _EnterWin(),  # type: ignore[arg-type]
                self.state,
                "next_mod.zip",
                default_author=self.common.last_import_author,
            )
        self.assertEqual(chosen_author, "PatreonCreator")


if __name__ == "__main__":
    unittest.main()
