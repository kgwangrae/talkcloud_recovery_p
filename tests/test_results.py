"""Exercise the reports a user sees after switching between sample, full and retry."""
import csv
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import App
import recovery
from test_fallback import CDN, JPEG, Fixture


class ReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "_recovery"
        self.cloud = Fixture()
        self.cloud.items = [{"id": "one", "urlHq": CDN + "one"}]
        self.cloud.files[CDN + "one"] = (JPEG, "image/jpeg")

    def collect(self, limit=None, emit=lambda *a: None):
        with patch("recovery.CloudClient", return_value=self.cloud):
            return recovery.execute(self.root, None, [], "test", threading.Event(), emit, sample_limit=limit)

    def rows(self):
        with (self.folder / "manifest.csv").open(encoding="utf-8-sig") as file:
            return list(csv.DictReader(file))

    def test_sample_does_not_report_old_failure_as_new(self):
        self.cloud.files.clear()
        self.cloud.items.append({"id": "two"})
        self.assertEqual(self.collect()["statuses"], {"failed": 2})
        report = self.collect(1)
        self.assertEqual(report["statuses"], {"pending": 1, "failed": 1})
        skipped = next(row for row in self.rows() if not row["이번 시험 대상"])
        self.assertEqual(skipped["결과"], "미완료")
        self.assertIn("전체 가져오기", skipped["할 일"])
        self.assertIn("전체 가져오기", App.result_message(report))

    def test_no_sample_left_does_not_prompt_another_download(self):
        self.collect()
        report = self.collect(10)
        self.assertIn("이미", App.result_message(report))
        self.assertNotIn("전체 가져오기", App.result_message(report))

    def test_pause_reason_survives_reopening(self):
        self.cloud.files[CDN + "one"] = recovery.PauseRecovery("요청 제한입니다. 나중에 다시 시도하세요.")
        with self.assertRaises(recovery.PauseRecovery):
            self.collect()
        report = json.loads((self.folder / "summary.json").read_text())
        self.assertIn("요청 제한", App.result_message(report))

    def test_missing_primary_recovers_verified_preview_after_link_expires(self):
        self.cloud.items[0]["thumbnailUrl"] = CDN + "thumb"
        self.cloud.files[CDN + "thumb"] = (JPEG, "image/jpeg")
        self.cloud.files[CDN + "one"] = (JPEG[:-32], "image/jpeg")
        self.assertEqual(self.collect()["statuses"], {"review": 1})
        self.collect()
        self.assertEqual(self.cloud.calls.count(CDN + "thumb"), 1)
        Path(self.rows()[0]["파일경로"]).unlink()
        self.cloud.files.clear()
        self.assertEqual(self.collect()["statuses"], {"preview": 1})
        preview = Path(self.rows()[0]["파일경로"])
        preview.write_bytes(bytes(len(JPEG)))
        self.assertEqual(self.collect()["statuses"], {"failed": 1})

    def test_restored_original_replaces_a_preview_without_another_download(self):
        self.cloud.items[0]["thumbnailUrl"] = CDN + "thumb"
        self.cloud.files[CDN + "thumb"] = (JPEG, "image/jpeg")
        self.assertEqual(self.collect()["statuses"], {"done": 1})
        original = Path(self.rows()[0]["파일경로"])
        holding = original.rename(self.root / "hold.jpg")
        del self.cloud.files[CDN + "one"]
        self.assertEqual(self.collect()["statuses"], {"preview": 1})
        original.write_bytes(bytes(len(JPEG)))
        self.assertEqual(self.collect()["statuses"], {"preview": 1})
        holding.replace(original)
        self.cloud.calls.clear()
        report = self.collect()
        self.assertEqual(report["statuses"], {"done": 1})
        self.assertEqual(report["already_saved"], 1)
        self.assertEqual(self.cloud.calls, [])
        self.assertEqual(self.rows()[0]["파일경로"], str(original))
        self.assertIn("previews/", self.rows()[0]["다른 저장 기록(상대경로, 미확인)"])

    def test_older_completed_copy_is_checked_when_upgrading(self):
        data = bytes.fromhex("47494638396101000100800000000000ffffff2c0000000001000100000202440100")
        original = self.root / "photos" / "old.gif"
        original.parent.mkdir()
        original.write_bytes(data)  # A complete GIF frame, without the trailer.
        store = recovery.Store(self.root)
        try:
            store.record_page("MEDIA", "MEDIA:joined=true", self.cloud.items, "earlier")
            store.save_result(recovery.Result("MEDIA", "one", "done", str(original), len(data),
                                              hashlib.sha256(data).hexdigest(), "image/gif",
                                              transfer_size=len(data)))
            store.db.execute("ALTER TABLE copies DROP COLUMN status")
            store.db.commit()
        finally:
            store.close()
        self.cloud.files.clear()
        report = self.collect()
        self.assertEqual(report["statuses"], {"review": 1})
        self.assertEqual(report["already_saved"], 0)
        self.assertEqual(Path(self.rows()[0]["파일경로"]).read_bytes(), data)

    def test_omitted_size_does_not_clear_an_unresolved_mismatch(self):
        self.cloud.items[0]["size"] = len(JPEG) + 1
        self.assertEqual(self.collect()["statuses"], {"review": 1})
        del self.cloud.items[0]["size"]
        self.assertEqual(self.collect()["statuses"], {"review": 1})
        row, = self.rows()
        self.assertEqual(row["보관함 크기(바이트)"], str(len(JPEG) + 1))
        saved = Path(row["파일경로"])
        holding = saved.rename(self.root / "hold.jpg")
        self.cloud.files.clear()
        self.assertEqual(self.collect()["statuses"], {"failed": 1})
        holding.rename(saved)
        self.assertEqual(self.collect()["statuses"], {"review": 1})
        self.assertIn(str(len(JPEG) + 1), self.rows()[0]["오류"])
        self.cloud.files[CDN + "one"] = (JPEG, "image/jpeg")
        self.cloud.items[0]["size"] = len(JPEG)
        self.assertEqual(self.collect()["statuses"], {"done": 1})

    def test_report_pair_failure_cannot_show_stale_success(self):
        self.collect()
        replace = recovery.os.replace
        def fail_summary(src, dst):
            if Path(dst).name == "summary.json":
                raise PermissionError("locked")
            replace(src, dst)
        with patch("recovery.os.replace", side_effect=fail_summary), self.assertRaises((OSError, recovery.RecoveryError)):
            self.collect()
        app = Mock()
        app.folder.get.return_value = str(self.root)
        with patch("app.messagebox") as dialogs:
            App.open_summary(app)
            dialogs.askyesno.assert_not_called()
            dialogs.showwarning.assert_called_once()
        self.assertEqual(self.collect()["statuses"], {"done": 1})
        self.assertEqual(len(self.cloud.calls), 1)

    def test_only_one_writer_per_folder_and_release_after_stop(self):
        def nested(kind, message, progress):
            if kind == "inventory":
                with self.assertRaisesRegex(recovery.RecoveryError, "다른"):
                    self.collect()
        self.collect(emit=nested)
        self.assertEqual(self.collect()["statuses"], {"done": 1})

    def test_preview_explains_why_and_what_to_do(self):
        self.cloud.items[0]["thumbnailUrl"] = CDN + "thumb"
        self.cloud.files = {CDN + "thumb": (JPEG, "image/jpeg")}
        report = self.collect()
        row, = self.rows()
        self.assertIn("404", row["오류"])
        self.assertIn("웹", row["할 일"])
        self.assertIn("미리보기", App.result_message(report))

    def test_moved_archive_points_to_local_previous_copy(self):
        import shutil
        self.collect()
        old = Path(self.rows()[0]["파일경로"])
        moved = self.root / "copy"
        moved.mkdir()
        shutil.copytree(self.folder, moved / "_recovery")
        shutil.copytree(old.parent, moved / old.parent.name)
        self.root = moved
        self.folder = moved / "_recovery"
        self.cloud.items.clear()
        self.collect()
        row, = self.rows()
        self.assertEqual(Path(row["이전 저장 위치(미확인)"]), moved / old.parent.name / old.name)
        self.assertEqual(row["파일경로"], "")

    def test_cancel_before_verification_does_not_display_zero_saved(self):
        self.collect()
        def cancel(kind, message, progress):
            if kind == "verify":
                raise recovery.Interrupted("중단")
        with self.assertRaises(recovery.Interrupted):
            self.collect(emit=cancel)
        report = json.loads((self.folder / "summary.json").read_text())
        message = App.result_message(report)
        self.assertNotIn("저장 0개", message)
        self.assertIn("집계하지", message)
        self.assertIn("전체 가져오기", message)

    def test_abandoned_writer_can_resume_without_manual_unlock(self):
        self.collect()
        with self.assertRaises(RuntimeError):
            with recovery.report_writer(self.folder):
                raise RuntimeError("crash")
        self.assertGreater((self.folder / recovery.REPORT_STATE).stat().st_size, 0)
        self.assertEqual(self.collect()["statuses"], {"done": 1})
        self.assertEqual((self.folder / recovery.REPORT_STATE).stat().st_size, 0)

    def test_full_report_and_sample_screen_match_selected_rows(self):
        self.cloud.items.extend({"id": str(i), "urlHq": CDN + "one"} for i in range(15))
        report = self.collect(10)
        selected = [row for row in self.rows() if row["이번 시험 대상"] == "예"]
        self.assertEqual(len(selected), 10)
        self.assertIn("저장 10개", App.result_message(report, compact=True))
        self.assertIn("6개", App.result_message(report, compact=True))
        report = self.collect()
        self.assertEqual(report["already_saved"], 10)
        self.assertIn("저장 16개", App.result_message(report))
        self.assertTrue(all(Path(row["파일경로"]).is_file() and not row["할 일"] for row in self.rows()))

    def test_unrelated_folder_conflict_does_not_block_photos(self):
        (self.root / "videos").write_bytes(b"existing")
        self.assertEqual(self.collect()["statuses"], {"done": 1})
        self.cloud.items.append({"id": "video", "name": "clip.mp4", "urlHq": CDN + "two"})
        with self.assertRaisesRegex(recovery.PauseRecovery, "폴더와 같은 이름"):
            self.collect()
        self.assertEqual((self.root / "videos").read_bytes(), b"existing")
