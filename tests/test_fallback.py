"""Exercise the normal collector, reports and resume with synthetic Kakao responses."""
import csv
import hashlib
import io
from datetime import datetime
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from recovery import (API_URL, V2_MEDIA, CloudClient, HTTPError, LoginExpired, PauseRecovery,
                      RecoveryError, download_item, execute)
from test_recovery import StubResponse, valid_jpeg

CDN = "https://media.kakaocdn.net/"
JPEG = valid_jpeg()


class Fixture:
    def __init__(self):
        self.items, self.details, self.files = [], {}, {}
        self.calls, self.lookups = [], []

    def update_cookies(self, cookies):
        pass

    def list_page(self, kind, joined, offset=None):
        items = self.items if kind == "MEDIA" and joined else []
        return items, len(items), False

    def item_detail(self, kind, file_id):
        self.lookups.append(file_id)
        return self.details.get(file_id, {})

    def get(self, url, stream):
        self.calls.append(url)
        value = self.files.get(url)
        if isinstance(value, Exception):
            raise value
        if value is None:
            raise HTTPError(404)
        return StubResponse(*value)


class DownloadFallbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cloud = Fixture()

    def run_app(self, **kwargs):
        with patch("recovery.CloudClient", return_value=self.cloud):
            return execute(self.root, None, [], "test", threading.Event(), lambda *args: None, **kwargs)

    def rows(self):
        with (self.root / "_recovery/manifest.csv").open(encoding="utf-8-sig", newline="") as file:
            return list(csv.DictReader(file))

    def test_disappearing_item_keeps_history_separate_and_can_return(self):
        item = {"id": "1", "urlHq": CDN+"one", "chatName": "가족", "originalFilename": "여행.jpg"}
        self.cloud.items = [item]
        self.cloud.files[CDN+"one"] = (JPEG, "image/jpeg")
        self.run_app()
        original = self.rows()[0]["파일경로"]
        self.cloud.items = []
        empty = self.run_app()
        self.assertEqual(empty["outcome"], "needs_review")
        self.assertEqual(empty["statuses"], {})
        self.assertEqual(empty["previous_only"], 1)
        row, = self.rows()
        self.assertEqual(row["결과"], "이전 기록")
        self.assertEqual(row["파일경로"], "")
        self.assertEqual(row["이전 저장 위치(미확인)"], original)
        self.assertEqual(row["대화방"], "가족")
        self.assertEqual(Path(original).read_bytes(), JPEG)
        self.cloud.items = [item]
        again = self.run_app()
        self.assertEqual(again["previous_only"], 0)
        self.assertEqual(again["already_saved"], 1)
        self.assertEqual(again["statuses"], {"done": 1})
        self.assertEqual(self.cloud.calls, [CDN+"one"])

    def test_cancel_during_local_check_does_not_count_or_forget_old_file(self):
        from recovery import Interrupted
        self.cloud.items = [{"id": "1", "urlHq": CDN+"one"}]
        self.cloud.files[CDN+"one"] = (JPEG, "image/jpeg")
        self.run_app()
        stop = threading.Event()

        def cancel(kind, message, progress):
            if kind == "verify":
                stop.set()

        with patch("recovery.CloudClient", return_value=self.cloud), self.assertRaises(Interrupted):
            execute(self.root, None, [], "test", stop, cancel)
        row, = self.rows()
        self.assertEqual(row["결과"], "미완료")
        self.assertEqual(row["파일경로"], "")
        self.assertEqual(self.run_app()["already_saved"], 1)
        self.assertEqual(self.cloud.calls, [CDN+"one"])

    def test_empty_account_and_incomplete_sample_explain_scope(self):
        from app import App
        empty = self.run_app()
        self.assertEqual(empty["outcome"], "needs_review")
        self.assertIn("계정", App.result_message(empty))
        self.cloud.items = [{"id": "1", "urlHq": CDN+"one"}, {}]
        self.cloud.files[CDN+"one"] = (JPEG, "image/jpeg")
        sample = self.run_app(sample_limit=10)
        self.assertEqual(sample["sample_statuses"], {"done": 1})
        self.assertIn("사진·동영상 목록", App.result_message(sample))

    def test_final_zero_total_does_not_hide_missing_items(self):
        def page(kind, joined, offset=None):
            if kind == "MEDIA" and joined and not offset:
                return [{"id": "1", "drawerId": "1", "urlHq": CDN+"one"}], 3, True
            return [], 0, False
        self.cloud.files[CDN+"one"] = (JPEG, "image/jpeg")
        with patch.object(self.cloud, "list_page", side_effect=page):
            report = self.run_app()
        self.assertEqual(report["statuses"], {"done": 1})
        self.assertEqual(report["scope_issues"], ["MEDIA:joined=true"])
        self.assertEqual(report["outcome"], "needs_review")

    def test_pause_after_video_poster_records_it_before_next_request(self):
        self.cloud.items = [{"id": "1", "contentType": "VIDEO", "urlHq": CDN+"poster",
                             "urlNormal": CDN+"limited"}]
        self.cloud.files = {CDN+"poster": (JPEG, "image/jpeg"), CDN+"limited": PauseRecovery("요청 제한")}
        with self.assertRaises(PauseRecovery):
            self.run_app()
        row, = self.rows()
        self.assertEqual(row["결과"], "미리보기")
        self.assertEqual(Path(row["파일경로"]).read_bytes(), JPEG)
        self.cloud.items = [{"id": "1"}]
        self.assertEqual(self.run_app()["statuses"], {"preview": 1})

    def test_locked_csv_preserves_previous_report_and_resume_uses_saved_bytes(self):
        self.run_app()
        folder = self.root / "_recovery"
        previous = (folder / "summary.json").read_bytes()
        self.cloud.items = [{"id": "1", "urlHq": CDN+"one", "chatName": "=1+1"}]
        self.cloud.files[CDN+"one"] = (JPEG, "image/jpeg")
        import os
        replace = os.replace

        def locked(src, dst):
            if Path(dst).name == "manifest.csv":
                raise PermissionError()
            return replace(src, dst)

        with patch("recovery.os.replace", side_effect=locked), self.assertRaisesRegex(RecoveryError, "manifest.csv"):
            self.run_app()
        self.assertEqual(self.rows(), [])
        self.assertEqual((folder / "summary.json").read_bytes(), previous)
        self.assertEqual(self.run_app()["statuses"], {"done": 1})
        self.assertEqual(self.cloud.calls, [CDN+"one"])
        self.assertEqual(self.rows()[0]["대화방"], "'=1+1")
        self.assertIn("=1+1", Path(self.rows()[0]["파일경로"]).name)

    def test_resume_and_upgrade_without_losing_preview_or_retrying_done(self):
        full = CDN + "new?sig=keep%2Bthis&x=2"
        thumb = CDN + "small?size=120"
        note = {"id": "123", "url": CDN + "old", "thumbnailUrl": thumb, "contentType": "VIDEO"}
        self.cloud.items = [note, {"id": "good", "urlHq": CDN + "good"}]
        self.cloud.files.update({thumb: (JPEG, "image/jpeg"), CDN + "good": (JPEG, "image/jpeg")})
        first = self.run_app()
        self.assertEqual(first["statuses"], {"preview": 1, "done": 1})
        self.assertEqual(first["unresolved_count"], 1)
        self.assertEqual(first["outcome"], "needs_review")
        saved = next((self.root / "previews").glob("*.jpg"))
        self.assertEqual(saved.read_bytes(), JPEG)
        self.assertIn(str(saved), (self.root / "_recovery/manifest.csv").read_text())
        self.cloud.items[0] = {"id": "123", "contentType": "VIDEO"}
        self.assertEqual(self.run_app()["statuses"], first["statuses"])
        self.assertEqual(self.cloud.calls.count(thumb), 1)
        self.cloud.details["123"] = {"id": "123", "urlHq": full}
        video = b"\x00\x00\x00\x0cftypisom\x00\x00\x00\x09moovX\x00\x00\x00\x09mdatY"
        self.cloud.files[full] = (video, "video/mp4")
        last = self.run_app()
        self.assertEqual(last["statuses"], {"done": 2})
        self.assertEqual(last["outcome"], "collected_checked_scopes")
        self.assertEqual(next((self.root / "videos").glob("*.mp4")).read_bytes(), video)
        self.assertEqual(saved.read_bytes(), JPEG)
        self.assertEqual(self.cloud.calls.count(CDN + "good"), 1)

    def test_windows_archive_reuses_matching_bytes_and_preserves_changed_copy(self):
        url = CDN + "copy"
        self.cloud.items = [{"id": "42", "urlHq": url}]
        self.cloud.files[url] = (JPEG, "image/jpeg")
        self.run_app()
        saved = next((self.root / "photos").glob("*.jpg"))
        db = sqlite3.connect(self.root / "_recovery/state.sqlite3")
        with db:
            db.execute("UPDATE items SET path=?", (r"D:\보관\photos" + "\\" + saved.name,))
        db.close()
        self.assertEqual(self.run_app()["statuses"], {"done": 1})
        self.assertEqual(self.cloud.calls, [url])
        self.assertIn(str(saved), (self.root / "_recovery/manifest.csv").read_text(encoding="utf-8"))
        changed = bytes(len(JPEG))
        saved.write_bytes(changed)
        self.assertEqual(self.run_app()["statuses"], {"done": 1})
        self.assertEqual(self.cloud.calls, [url, url])
        self.assertEqual(saved.read_bytes(), changed)
        self.assertEqual(next(saved.parent.glob("*__2.jpg")).read_bytes(), JPEG)

    def test_photo_extension_and_capture_time_follow_bytes_without_reencoding(self):
        output = io.BytesIO()
        tags = Image.Exif()
        tags[0x8769] = {36867: "2016:05:02 01:02:03", 36881: "+09:00"}
        Image.new("RGB", (4, 4)).save(output, "JPEG", exif=tags)
        url = CDN + "photo"
        self.cloud.items = [{"id": "42", "originalFilename": "여행.png", "urlHq": url,
                             "createdAt": 1700000000000}]
        self.cloud.files[url] = (output.getvalue(), "image/jpeg")
        self.assertEqual(self.run_app()["statuses"], {"done": 1})
        saved = next((self.root / "photos").glob("*.jpg"))
        self.assertEqual(saved.read_bytes(), output.getvalue())
        self.assertEqual(saved.stat().st_mtime, datetime.fromisoformat("2016-05-02T01:02:03+09:00").timestamp())
        self.assertEqual(self.rows()[0]["EXIF 촬영시각"], "2016-05-02T01:02:03+09:00")
        self.assertIn("여행.png", (self.root / "_recovery/manifest.csv").read_text(encoding="utf-8"))

    def test_detail_only_video_uses_its_real_filename_and_recognizes_a_poster(self):
        self.cloud.items = [{"id": "42"}]
        self.cloud.details["42"] = {"id":"42", "contentType":"VIDEO", "originalFilename":"소풍.mp4", "urlHq":CDN+"poster"}
        self.cloud.files[CDN+"poster"] = (JPEG, "image/jpeg")
        self.assertEqual(self.run_app()["statuses"], {"preview": 1})
        self.assertTrue((self.root/"previews"/"소풍__MEDIA_42.jpg").exists())

    def test_interrupted_transfer_is_retried_on_the_same_signed_address(self):
        full = CDN + "movie?sig=123"
        self.cloud.items = [{"id":"one", "urlHq":full}]
        short = StubResponse(JPEG[:30])
        short.headers["Content-Length"] = str(len(JPEG))
        with patch.object(self.cloud, "get", side_effect=[short, StubResponse(JPEG)]) as get:
            self.assertEqual(self.run_app()["statuses"], {"done": 1})
        self.assertEqual([call.args[0] for call in get.call_args_list], [full, full])
        self.assertEqual(len(list(self.root.rglob("*.part"))), 0)

    def test_quality_order_and_signed_links(self):
        self.cloud.items = [{"id": "a", "urlHq": CDN+"hq?signature=x", "urlNormal": CDN+"normal",
                             "url": CDN+"old", "thumbnailUrl": CDN+"thumb"}]
        self.cloud.files[CDN+"normal"] = (JPEG, "image/jpeg")
        self.assertEqual(self.run_app()["statuses"], {"done": 1})
        self.assertEqual(self.cloud.calls, [CDN+"hq?signature=x", CDN+"normal"])
        self.assertEqual(self.cloud.lookups, [])

    def test_invalid_preview_and_missing_original_continue(self):
        self.cloud.items = [{"id": "bad", "thumbnailUrl": CDN+"bad"},
                            {"id": "no-url"}, {"id": "ok", "urlHq": CDN+"ok"}]
        self.cloud.files.update({CDN+"bad": (b"\xff\xd8\xff", "image/jpeg"), CDN+"ok": (JPEG, "image/jpeg")})
        self.assertEqual(self.run_app()["statuses"], {"done": 1, "failed": 2})
        self.assertEqual(list((self.root/"previews").glob("*")), [])

    def test_still_frame_returned_for_video_is_a_preview(self):
        item = {"id": "v", "extension": "mp4", "urlHq": CDN+"poster"}
        self.cloud.files[CDN+"poster"] = (JPEG, "image/jpeg")
        result = download_item(self.cloud, self.root, "MEDIA", "v", item, threading.Event())
        self.assertEqual(result.status, "preview")
        self.assertEqual(Path(result.path).parent.name, "previews")
        self.assertEqual(Path(result.path).suffix, ".jpg")

    def test_same_url_as_thumbnail_is_never_advertised_as_full_file(self):
        self.cloud.items = [{"id": "dup", "url": CDN+"same", "thumbnailUrl": CDN+"same"}]
        self.cloud.files[CDN+"same"] = (JPEG, "image/jpeg")
        self.assertEqual(self.run_app()["statuses"], {"preview": 1})
        self.assertEqual(self.cloud.calls, [CDN+"same"])

    def test_size_mismatch_and_untracked_file_are_preserved(self):
        name = "가족사진"*35 + ".jpg"
        item = {"id": "item", "originalFilename": name, "size": len(JPEG)+100, "urlHq": CDN+"hq"}
        self.cloud.files[CDN+"hq"] = (JPEG, "image/jpeg")
        first = download_item(self.cloud, self.root, "MEDIA", "item", item, threading.Event())
        self.assertEqual(first.status, "review")
        Path(first.path).write_bytes(b"archived")
        item["size"] = len(JPEG)
        second = download_item(self.cloud, self.root, "MEDIA", "item", item, threading.Event())
        self.assertEqual(second.status, "done")
        self.assertEqual(Path(first.path).read_bytes(), b"archived")
        self.assertEqual(hashlib.sha256(JPEG).hexdigest(), second.sha256)

    def test_traffic_limit_stops_before_fallback(self):
        self.cloud.items = [{"id": "a", "urlHq": CDN+"hq", "thumbnailUrl": CDN+"small"}]
        self.cloud.files[CDN+"hq"] = PauseRecovery("요청 제한")
        with self.assertRaises(PauseRecovery):
            self.run_app()
        self.assertEqual(self.cloud.lookups, [])
        self.assertEqual(self.cloud.calls, [CDN+"hq"])
        report = json.loads((self.root/"_recovery/summary.json").read_text())
        self.assertEqual(report["statuses"], {"pending": 1})

    def test_bad_list_record_does_not_hide_valid_records(self):
        self.cloud.items = [{"id": "1", "thumbnailUrl": CDN+"a"}, {}, {"id": "2", "thumbnailUrl": CDN+"a"}]
        self.cloud.files[CDN+"a"] = (JPEG, "image/jpeg")
        report = self.run_app()
        self.assertEqual(report["statuses"], {"preview": 2})
        self.assertEqual(report["scope_issues"], ["MEDIA:joined=true"])

    def test_stale_detail_and_cdnhost_are_validated(self):
        client = CloudClient([], "test", threading.Event())
        with patch.object(client, "get", return_value=JsonResponse({"id":"different", "urlHq":CDN+"hq"})):
            with self.assertRaises(RecoveryError):
                client.item_detail("MEDIA", "x/y")
        item = {"id": "a", "urlHq": "https://elsewhere.example/1", "thumbnailUrl": CDN+"a"}
        self.cloud.files[CDN+"a"] = (JPEG, "image/jpeg")
        self.assertEqual(download_item(self.cloud, self.root, "MEDIA", "a", item, threading.Event()).status, "preview")
        self.assertEqual(self.cloud.calls, [CDN+"a"])

    def test_denied_file_view_still_saves_media(self):
        self.cloud.items = [{"id":"ok", "urlHq": CDN+"a"}]
        self.cloud.files[CDN+"a"] = (JPEG, "image/jpeg")
        original = self.cloud.list_page
        def denied(kind, joined, offset=None):
            if kind == "FILE":
                raise LoginExpired()
            return original(kind, joined, offset)
        self.cloud.list_page = denied
        report = self.run_app()
        self.assertEqual(report["statuses"], {"done": 1})
        self.assertEqual(len(report["scope_issues"]), 2)


class JsonResponse:
    def __init__(self, data): self.data = data
    def json(self): return self.data
    def __enter__(self): return self
    def __exit__(self, *args): pass


class CloudRequestsTests(unittest.TestCase):
    def test_legacy_route_fallback_is_scoped_and_offset_is_preserved(self):
        client = CloudClient([], "test", threading.Event())
        page = JsonResponse({"items": [], "totalCount": 0, "hasMore": False})
        with patch.object(client, "get", side_effect=[HTTPError(404), page, page, page]) as get:
            client.list_page("MEDIA", True)
            client.list_page("MEDIA", True, "cursor")
            client.list_page("FILE", True)
        self.assertEqual([c.args[0] for c in get.call_args_list], [V2_MEDIA+"/list", API_URL, API_URL, V2_MEDIA+"/list"])
        self.assertEqual(get.call_args_list[2].kwargs["params"]["offset"], "cursor")
        self.assertEqual(get.call_args_list[3].kwargs["params"]["from"], "0")

    def test_unrecognized_first_page_tries_the_known_older_response(self):
        client = CloudClient([], "test", threading.Event())
        legacy = JsonResponse({"mediaFiles":[{"id":"a"}], "hasMore":False})
        with patch.object(client, "get", side_effect=[JsonResponse({"unknown":[]}), legacy]) as get:
            self.assertEqual(client.list_page("MEDIA", True)[0], [{"id":"a"}])
        self.assertEqual(get.call_count, 2)

    def test_no_switch_of_endpoint_on_login_or_midpage_error(self):
        for offset, error in ((None, LoginExpired()), ("page2", HTTPError(404))):
            client = CloudClient([], "test", threading.Event())
            with patch.object(client, "get", side_effect=error) as get:
                with self.assertRaises(type(error)):
                    client.list_page("MEDIA", True, offset)
                self.assertEqual(get.call_count, 1)

    def test_offsite_redirect_rejected_before_following(self):
        client = CloudClient([], "test", threading.Event())
        response = Mock(is_redirect=True, url=CDN+"one", headers={"Location": "https://example.org/no"})
        with patch.object(client, "session") as session:
            session.return_value.get.return_value = response
            with self.assertRaises(RecoveryError):
                client.get(CDN+"one", stream=True)
            self.assertEqual(session.return_value.get.call_count, 1)
            self.assertFalse(session.return_value.get.call_args.kwargs["allow_redirects"])


class ArchiveConsistencyTests(unittest.TestCase):
    def test_room_names_use_exact_ids_and_one_lookup_per_collection(self):
        client = CloudClient([], "fixture", threading.Event())
        page = JsonResponse({"items": [{"hashedChatId": "abc", "title": "가족 여행"},
                                       {"chatType": "LeaveChat", "hashedChatId": "other", "title": "나간 방"}]})
        records = [{"hashedChatId": "abc"}, {"hashedChatId": "other"}]
        with patch.object(client, "get", return_value=page) as get:
            client.fill_room_names("MEDIA", records)
            client.fill_room_names("MEDIA", [{"hashedChatId": "abc"}])
        self.assertEqual(get.call_count, 1)
        self.assertEqual(records[0]["chatName"], "가족 여행")
        self.assertNotIn("chatName", records[1])

    def test_detail_name_survives_next_scan_and_sample_is_filterable(self):
        cloud = Fixture()
        cloud.items = [{"id": "one"}, {"id": "two"}]
        cloud.details = {key: {"id": key, "originalFilename": "여행.jpg", "chatName": "가족",
                               "urlHq": CDN + key} for key in ("one", "two")}
        cloud.files = {CDN + key: (JPEG, "image/jpeg") for key in cloud.details}
        with tempfile.TemporaryDirectory() as tmp, patch("recovery.CloudClient", return_value=cloud):
            root = Path(tmp)
            args = (root, None, [], "fixture", threading.Event(), lambda *a: None)
            report = execute(*args, sample_limit=1)
            self.assertEqual(report["sample_statuses"], {"done": 1})
            manifest = root / "_recovery" / "manifest.csv"
            with manifest.open(encoding="utf-8-sig") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(sum(row["이번 시험 대상"] == "예" for row in rows), 1)
            execute(*args)
            with manifest.open(encoding="utf-8-sig") as handle:
                for row in csv.DictReader(handle):
                    self.assertEqual(row["원래이름"], "여행.jpg")
                    self.assertEqual(row["대화방"], "가족")
                    self.assertTrue(Path(row["파일경로"]).is_file())

    def test_interrupted_scan_cannot_claim_old_success(self):
        cloud = Fixture()
        cloud.items = [{"id":"one", "urlHq": CDN+"one"}]
        cloud.files[CDN+"one"] = (JPEG, "image/jpeg")
        with tempfile.TemporaryDirectory() as tmp, patch("recovery.CloudClient", return_value=cloud):
            root = Path(tmp)
            args = (root, None, [], "fixture", threading.Event(), lambda *a: None)
            execute(*args)
            original = cloud.list_page
            def interrupted(kind, joined, offset=None):
                if not joined:
                    raise PauseRecovery("요청 제한")
                return original(kind, joined, offset)
            with patch.object(cloud, "list_page", side_effect=interrupted):
                with self.assertRaises(PauseRecovery):
                    execute(*args)
            report = json.loads((root/"_recovery/summary.json").read_text())
            self.assertTrue(report["interrupted"])
            self.assertEqual(report["statuses"], {"pending": 1})
            self.assertEqual(execute(*args)["statuses"], {"done": 1})
            self.assertEqual(len(cloud.calls), 1)
