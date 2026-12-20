"""Restart the collector after a process exit that skips Python cleanup handlers."""
import csv
import ctypes
import errno
import multiprocessing
import os
import shutil
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import recovery
from test_fallback import CDN, Fixture
from test_integrity import box
from test_recovery import StubResponse


MOVIE = box(b"ftyp", b"isom" + bytes(8)) + box(b"moov", b"metadata") + box(b"mdat", bytes(512 * 1024))
ITEM = {"id": "one", "name": "movie.mp4", "urlHq": CDN + "movie"}
CRASH = 31


def collect(root, cloud):
    with patch("recovery.CloudClient", return_value=cloud):
        return recovery.execute(root, None, [], "test", threading.Event(), lambda *args: None)


def crash_transfer(root, when):
    cloud = Fixture()
    cloud.items = [ITEM]
    cloud.files[ITEM["urlHq"]] = (MOVIE, "video/mp4")
    with ExitStack() as patches:
        if when == "during":
            def interrupted_chunks(chunk_size):
                yield MOVIE[:len(MOVIE) // 2]
                os._exit(CRASH)
            response = StubResponse(MOVIE, "video/mp4")
            response.iter_content = interrupted_chunks
            patches.enter_context(patch.object(cloud, "get", return_value=response))
        elif when == "verified":
            cloud.items = [{"id": "one"}]
            cloud.details["one"] = {**ITEM, "chatName": "가족방"}
            patches.enter_context(patch("recovery.os.link", side_effect=lambda *args: os._exit(CRASH)))
        elif when == "published":
            # No hard links on some removable volumes. The temp file will be gone.
            patches.enter_context(patch("recovery.os.link", side_effect=OSError(errno.ENOTSUP, "no links")))
            patches.enter_context(patch.object(recovery.Store, "save_result", side_effect=lambda *args: os._exit(CRASH)))
        collect(root, cloud)


class CrashResumeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "archive"
        self.root.mkdir()
        self.cloud = Fixture()
        self.cloud.items = [ITEM]

    def crash(self, when):
        child = multiprocessing.get_context("spawn").Process(target=crash_transfer, args=(self.root, when))
        child.start()
        try:
            child.join(12)
            self.assertEqual(child.exitcode, CRASH)
        finally:
            if child.is_alive():
                child.kill()
                child.join()

    def test_partial_download_is_discarded_and_restarted(self):
        self.crash("during")
        partial, = self.root.rglob("*.part")
        self.assertEqual(partial.stat().st_size, len(MOVIE) // 2)
        unrelated = partial.with_name("my-own.part")
        unrelated.write_bytes(b"keep")
        self.cloud.files[ITEM["urlHq"]] = (MOVIE, "video/mp4")
        self.assertEqual(collect(self.root, self.cloud)["statuses"], {"done": 1})
        self.assertFalse(partial.exists())
        self.assertEqual(unrelated.read_bytes(), b"keep")
        self.assertEqual(next(self.root.rglob("*.mp4")).read_bytes(), MOVIE)

    def test_verified_temp_survives_move_and_expired_link(self):
        self.crash("verified")
        shutil.move(self.root, self.root.with_name("moved"))
        self.root = self.root.with_name("moved")
        self.assertEqual(collect(self.root, self.cloud)["statuses"], {"done": 1})
        self.assertEqual(self.cloud.calls, [])
        self.assertFalse(list(self.root.rglob("*.part")))
        self.assertEqual(next(self.root.rglob("*.mp4")).read_bytes(), MOVIE)
        with (self.root / "_recovery/manifest.csv").open(encoding="utf-8-sig") as file:
            row, = csv.DictReader(file)
        self.assertEqual(row["대화방"], "가족방")

    def test_published_copy_with_name_collision_survives_expired_link(self):
        original = recovery.classify_target(self.root, "MEDIA", "one", ITEM)
        original.parent.mkdir()
        original.write_bytes(b"already here")
        self.crash("published")
        self.assertEqual(collect(self.root, self.cloud)["statuses"], {"done": 1})
        self.assertEqual(self.cloud.calls, [])
        self.assertEqual(original.read_bytes(), b"already here")
        self.assertEqual(sorted(p.stat().st_size for p in self.root.rglob("*.mp4")), [12, len(MOVIE)])

    def test_changed_published_copy_does_not_count_on_restart(self):
        self.crash("published")
        saved, = self.root.rglob("*.mp4")
        saved.write_bytes(MOVIE[:-1] + b"x")
        self.assertEqual(collect(self.root, self.cloud)["statuses"], {"failed": 1})
        self.assertEqual(saved.read_bytes(), MOVIE[:-1] + b"x")

    def test_write_failure_after_validation_can_finish_offline(self):
        self.cloud.files[ITEM["urlHq"]] = (MOVIE, "video/mp4")
        with patch("recovery.os.link", side_effect=OSError(errno.ENOSPC, "full")), self.assertRaises(recovery.PauseRecovery) as error:
            collect(self.root, self.cloud)
        self.assertEqual(error.exception.report["statuses"], {"pending": 1})
        self.assertFalse(list(self.root.rglob("*.mp4")))
        self.cloud.files.clear()
        self.cloud.calls.clear()
        self.assertEqual(collect(self.root, self.cloud)["statuses"], {"done": 1})
        self.assertEqual(self.cloud.calls, [])
        self.assertEqual(next(self.root.rglob("*.mp4")).read_bytes(), MOVIE)

    def test_file_removed_from_cloud_remains_locatable_as_previous(self):
        self.crash("published")
        self.cloud.items = []
        report = collect(self.root, self.cloud)
        self.assertEqual(report["statuses"], {})
        with (self.root / "_recovery/manifest.csv").open(encoding="utf-8-sig") as file:
            row, = csv.DictReader(file)
        self.assertEqual(row["결과"], "이전 기록")
        self.assertEqual(Path(row["이전 저장 위치(미확인)"]).read_bytes(), MOVIE)

    def test_temporary_read_error_preserves_verified_temp_for_next_run(self):
        self.crash("verified")
        part, = self.root.rglob("*.part")
        open_path = Path.open

        def unreadable(path, *args, **kwargs):
            if path == part:
                raise PermissionError("temporarily unavailable")
            return open_path(path, *args, **kwargs)

        with patch.object(Path, "open", unreadable), self.assertRaises(recovery.PauseRecovery):
            collect(self.root, self.cloud)
        self.assertTrue(part.exists())
        self.assertEqual(collect(self.root, self.cloud)["statuses"], {"done": 1})
        self.assertEqual(self.cloud.calls, [])

    def test_mac_exclusive_rename_preserves_name_collisions(self):
        part = self.root / "source.part"
        dest = self.root / "movie.mp4"
        libc = Mock()
        with patch.object(recovery.sys, "platform", "darwin"), patch.object(ctypes, "CDLL", return_value=libc), patch.object(recovery.os, "name", "posix"):
            libc.renamex_np.return_value = 0
            self.assertTrue(recovery.rename_exclusive(part, dest))
            libc.renamex_np.assert_called_once_with(os.fsencode(part), os.fsencode(dest), 4)
            libc.renamex_np.return_value = -1
            with patch.object(ctypes, "get_errno", return_value=errno.EEXIST), self.assertRaises(FileExistsError):
                recovery.rename_exclusive(part, dest)
            with patch.object(ctypes, "get_errno", return_value=errno.ENOTSUP):
                self.assertFalse(recovery.rename_exclusive(part, dest))

    def test_unreadable_database_keeps_user_files_and_explains_action(self):
        records = self.root / "_recovery"
        records.mkdir()
        (records / "state.sqlite3").write_bytes(b"this is not a database")
        pics = self.root / "photos"
        pics.mkdir()
        saved = pics / "keep.jpg"
        saved.write_bytes(b"existing file")
        with self.assertRaisesRegex(recovery.RecoveryError, "다른 저장 폴더"):
            collect(self.root, self.cloud)
        self.assertEqual(saved.read_bytes(), b"existing file")
        self.assertFalse(self.cloud.calls)
