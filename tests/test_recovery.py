import hashlib
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path

from PIL import Image
from unittest.mock import patch

from recovery import (Store, RecoveryError, Result, allowed_download_host,
                      classify_target, display_kakao_time, download_item,
                      media_signature, scan_scope, valid_items, execute, choose_sample)


def valid_jpeg() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (4, 4), (10, 20, 30)).save(output, "JPEG")
    return output.getvalue()


class StubResponse:
    def __init__(self, body, content_type="image/jpeg"):
        self.body = body
        self.status_code = 200
        self.headers = {"Content-Length": str(len(body)), "Content-Type": content_type}
        self.url = "https://drawer-cdn.kakao.com/example"
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def iter_content(self, chunk_size):
        yield self.body[:5]
        yield self.body[5:]


class StubDownloader:
    def __init__(self, body, content_type="image/jpeg"):
        self.body, self.content_type = body, content_type
    def item_detail(self, kind, file_id):
        raise RecoveryError("개별 정보 없음")
    def get(self, url, stream):
        return StubResponse(self.body, self.content_type)


class StubPages:
    def __init__(self):
        self.calls = []
    def list_page(self, kind, joined, offset):
        self.calls.append(offset)
        if offset is None:
            return ([{"id": str(i), "drawerId": str(i), "url": "https://drawer-cdn.kakao.com/x"} for i in range(1, 101)], 102, True)
        if offset == "100":
            return ([{"id": "101", "drawerId": "101", "url": "https://drawer-cdn.kakao.com/x"},
                     {"id": "102", "drawerId": "102", "url": "https://drawer-cdn.kakao.com/x"}], 102, False)
        raise AssertionError(offset)


class RecoveryTests(unittest.TestCase):
    def test_signatures_and_auth_document(self):
        self.assertEqual(media_signature(b"\xff\xd8\xffhello"), "image/jpeg")
        self.assertEqual(media_signature(b"\x89PNG\r\n\x1a\nhello"), "image/png")
        self.assertEqual(media_signature(b"\x00\x00\x00\x18ftypheic"), "image/heif")
        self.assertEqual(media_signature(b"<html>Error"), "")
        self.assertTrue(allowed_download_host("https://drawer-cdn.kakao.com/x"))
        self.assertFalse(allowed_download_host("https://kakao.com.attacker.example/x"))
        self.assertFalse(allowed_download_host("http://drawer-api.kakao.com/x"))

    def test_strict_empty_list_and_total(self):
        self.assertEqual(valid_items({"items": [], "totalCount": "100", "hasMore": "false"}), ([], 100, False))
        with self.assertRaises(RecoveryError):
            valid_items({"redirect": "/accounts/login"})
        self.assertEqual(valid_items({"items": [{"id": 3}, "invalid"]})[0], [{"id": 3}, {}])
        with self.assertRaises(RecoveryError):
            valid_items({"items": []})  # Empty without a reliable total/end marker.
        self.assertEqual(valid_items({"items": [], "totalCount": 0}), ([], 0, None))

    def test_scan_handles_page_boundary_and_source_union(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                pages = StubPages()
                emit = lambda *args: None
                scan_scope(pages, store, "MEDIA", True, "test", emit, threading.Event())
                scan_scope(pages, store, "MEDIA", False, "test", emit, threading.Event())
                report = store.summary("test")
                self.assertEqual(report["media_items"], 102)
                self.assertEqual(len(report["scopes"]), 2)
                self.assertTrue(all(scope["state"] == "complete" for scope in report["scopes"]))
                self.assertEqual(pages.calls, [None, "100", None, "100"])
                self.assertEqual(len(store.pending("test")), 102)
            finally:
                store.close()

    def test_interrupted_page_and_partial_no_false_complete(self):
        class LoopPage:
            def list_page(self, kind, joined, offset):
                return ([{"id": "1", "drawerId": "99", "url": "https://drawer-cdn.kakao.com/x"}], 100, True)
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                scan_scope(LoopPage(), store, "MEDIA", True, "r", lambda *a: None, threading.Event())
                report = store.summary("r")
                self.assertEqual(report["scopes"][0]["state"], "incomplete")
                self.assertEqual(report["media_items"], 1)
            finally:
                store.close()

    def test_download_keeps_bytes_and_hash(self):
        original = valid_jpeg()
        item = {"id": "abc1", "name": "family.jpg", "url": "https://drawer-cdn.kakao.com/x", "createdAt": "1600000000000"}
        with tempfile.TemporaryDirectory() as tmp:
            result = download_item(StubDownloader(original), Path(tmp), "MEDIA", "abc1", item, threading.Event())
            self.assertEqual(result.status, "done")
            self.assertEqual(Path(result.path).read_bytes(), original)
            self.assertEqual(result.sha256, hashlib.sha256(original).hexdigest())
            self.assertFalse(Path(result.path + ".part").exists())
            self.assertFalse(any(f.name.endswith(".part") for f in Path(tmp).rglob("*")))

    def test_bad_payload_and_small_valid_jpeg(self):
        item = {"id": "abc2", "url": "https://drawer-cdn.kakao.com/x", "extension": "jpg"}
        with tempfile.TemporaryDirectory() as tmp:
            result = download_item(StubDownloader(b"<html>no</html>", "text/html"), Path(tmp), "MEDIA", "abc2", item, threading.Event())
            self.assertEqual(result.status, "failed")
            self.assertFalse(any(f.suffix == ".jpg" for f in Path(tmp).rglob("*")))
            incomplete = download_item(StubDownloader(b"\xff\xd8\xff"), Path(tmp), "MEDIA", "abc2", item, threading.Event())
            self.assertEqual(incomplete.status, "review")
            self.assertTrue(Path(incomplete.path).is_file())
            result2 = download_item(StubDownloader(valid_jpeg()), Path(tmp), "MEDIA", "abc3", item, threading.Event())
            self.assertEqual(result2.status, "done")
            self.assertEqual(result2.size, len(valid_jpeg()))

    def test_unknown_image_kept_for_review_and_retried(self):
        item = {"id": "unknown", "url": "https://drawer-cdn.kakao.com/x", "extension": "heic"}
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                store.record_page("MEDIA", "MEDIA:joined=true", [item], "r")
                result = download_item(StubDownloader(b"\x00\x00odd binary", "application/octet-stream"), Path(tmp), "MEDIA", "unknown", item, threading.Event())
                self.assertEqual(result.status, "review")
                store.save_result(result)
                self.assertEqual(len(store.pending("r")), 1)
                self.assertEqual(store.export("r")["statuses"], {"review": 1})
            finally:
                store.close()

    def test_sample_then_full_run_without_redownloading(self):
        class FakeCloudClient:
            fetched = 0
            def __init__(self, cookies, ua, stop):
                pass
            def update_cookies(self, cookies):
                pass
            def list_page(self, kind, joined, offset):
                if kind == "FILE":
                    return [], 0, False
                return ([{"id": str(i), "drawerId": str(i), "url": "https://drawer-cdn.kakao.com/example",
                          "name": "photo.jpg"} for i in range(12)], 12, False)
            def get(self, url, stream):
                type(self).fetched += 1
                return StubResponse(valid_jpeg())
        with tempfile.TemporaryDirectory() as tmp, patch("recovery.CloudClient", FakeCloudClient):
            folder = Path(tmp)
            flags = threading.Event()
            report1 = execute(folder, 100, [], "test", flags, lambda *a: None, sample_limit=10)
            self.assertEqual(report1["sample_limit"], 10)
            self.assertEqual(report1["outcome"], "sample")
            self.assertEqual(report1["statuses"].get("done"), 10)
            self.assertEqual(report1["statuses"].get("pending"), 2)
            report2 = execute(folder, 100, [], "test", flags, lambda *a: None)
            self.assertEqual(report2["statuses"], {"done": 12})
            self.assertEqual(report2["outcome"], "needs_review")
            self.assertTrue(report2["web_reference_gap"])
            self.assertEqual(FakeCloudClient.fetched, 12)
            self.assertEqual(len(list((folder / "photos").glob("*.jpg"))), 12)

    def test_missing_file_is_retried_and_source_date_not_capture_date(self):
        item = {"id": "a", "url": "https://drawer-cdn.kakao.com/x", "createdAt": 1600000000000}
        self.assertTrue(display_kakao_time(item).startswith("2020-"))
        self.assertEqual(display_kakao_time({"createdAt": "bad"}), "")
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                store.record_page("MEDIA", "MEDIA:joined=true", [item], "r")
                f = Path(tmp) / "photo.jpg"
                data = valid_jpeg()
                f.write_bytes(data)
                store.save_result(Result("MEDIA", "a", "done", str(f), len(data), hashlib.sha256(data).hexdigest(), "image/jpeg"))
                self.assertEqual(store.pending("r"), [])
                f.write_bytes(bytes(len(data)))  # Same size, different bytes
                self.assertEqual(len(store.pending("r")), 1)
                self.assertEqual(store.summary("r")["statuses"], {"pending": 1})
                f.unlink()
                self.assertEqual(len(store.pending("r")), 1)
            finally:
                store.close()

    def test_sample_covers_old_new_video_and_sent_file(self):
        items = [("MEDIA", f"p{i}", {"createdAt": i * 1000, "extension": "jpg"}) for i in range(20)]
        items += [("MEDIA", "video", {"createdAt": 1500, "extension": "mp4"})]
        items += [("FILE", "f1", {"createdAt": 8000, "extension": "heic"})]
        sample = choose_sample(items, 10)
        self.assertEqual(len(sample), 10)
        chosen = {(k, fid) for k, fid, _ in sample}
        for pair in (("MEDIA", "p0"), ("MEDIA", "p19"), ("MEDIA", "video"), ("FILE", "f1")):
            self.assertIn(pair, chosen)

    def test_scope_failure_is_not_reported_as_success(self):
        class PartiallyBrokenPages:
            def list_page(self, kind, joined, offset):
                if kind == "MEDIA" and joined:
                    return ([{"id": "p1", "drawerId": "19", "url": "https://drawer-cdn.kakao.com/x"}], 1, False)
                raise RecoveryError("server format changed")
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                for kind in ("MEDIA", "FILE"):
                    for joined in (True, False):
                        scan_scope(PartiallyBrokenPages(), store, kind, joined, "r", lambda *a: None, threading.Event())
                report = store.export("r", expected_count=1)
                self.assertEqual(report["outcome"], "needs_review")
                self.assertEqual(len(report["scope_issues"]), 3)
            finally:
                store.close()

    def test_scope_missing_in_an_interrupted_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                report = store.export("r", expected_count=100)
                self.assertEqual(report["outcome"], "needs_review")
                self.assertEqual(len(report["scope_issues"]), 4)
            finally:
                store.close()


    def test_last_collected_result_survives_incomplete_followup(self):
        """A failed new scan must not erase the preceding scoped completion."""
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            try:
                item = {"id": "a", "drawerId": "a", "url": "https://drawer-cdn.kakao.com/a"}
                store.record_page("MEDIA", "MEDIA:joined=true", [item], "run-one")
                for kind in ("MEDIA", "FILE"):
                    for joined in ("true", "false"):
                        store.record_scope(f"{kind}:joined={joined}", "run-one", "complete", 0, 0)
                saved_file = Path(tmp) / "saved.jpg"
                saved_file.write_bytes(b"original")
                store.save_result(Result("MEDIA", "a", "done", str(saved_file), 8,
                                         hashlib.sha256(b"original").hexdigest()))
                first = store.export("run-one")
                self.assertEqual(first["outcome"], "collected_checked_scopes")
                store.record_scope("MEDIA:joined=true", "run-two", "incomplete", 0, None, "network error")
                second = store.export("run-two")
                self.assertEqual(second["outcome"], "needs_review")
                history = json.loads((Path(tmp) / "_recovery" / "last_collected_summary.json").read_text())
                current = json.loads((Path(tmp) / "_recovery" / "summary.json").read_text())
                self.assertEqual(history["run_id"], "run-one")
                self.assertEqual(current["run_id"], "run-two")
                self.assertTrue((Path(tmp) / "_recovery" / "last_collected_manifest.csv").exists())
            finally:
                store.close()



    def test_expired_first_page_does_not_block_later_recovery(self):
        """Many unavailable old photos should not hide newer, downloadable photos."""
        class PageClient:
            def __init__(self, cookies, user_agent, stop):
                pass
            def update_cookies(self, cookies):
                pass
            def list_page(self, kind, joined, offset):
                if kind == "FILE":
                    return [], 0, False
                return ([{"id": str(i), "drawerId": str(i), "url": "https://drawer-cdn.kakao.com/example"}
                         for i in range(38)], 38, False)
        def fake_download(client, root, kind, file_id, item, stop, previous=None, save_partial=None, saved_preview=None, store=None):
            if int(file_id) < 36:
                return Result(kind, file_id, "failed", error="RecoveryError: HTTP 404")
            return Result(kind, file_id, "done", path=str(root / (file_id + ".jpg")), size=0,
                          sha256="dummy")
        with tempfile.TemporaryDirectory() as tmp, \
             patch("recovery.CloudClient", PageClient), \
             patch("recovery.download_item", fake_download):
            report = execute(Path(tmp), None, [], "UA", threading.Event(), lambda *a: None)
            self.assertEqual(report["statuses"].get("failed"), 36)
            self.assertEqual(report["statuses"].get("done"), 2)
            self.assertEqual(report["outcome"], "needs_review")

    def test_global_login_response_stops_bulk_download(self):
        """A whole batch redirected to sign-in must pause the download."""
        class PageClient:
            def __init__(self, cookies, user_agent, stop):
                pass
            def update_cookies(self, cookies):
                pass
            def list_page(self, kind, joined, offset):
                if kind == "FILE":
                    return [], 0, False
                return ([{"id": str(i), "drawerId": str(i), "url": "https://drawer-cdn.kakao.com/example"}
                         for i in range(36)], 36, False)
        def fake_download(client, root, kind, file_id, item, stop, previous=None, save_partial=None, saved_preview=None, store=None):
            return Result(kind, file_id, "failed", error="카카오 로그인 화면으로 이동했습니다.", service_failure=True)
        with tempfile.TemporaryDirectory() as tmp, \
             patch("recovery.CloudClient", PageClient), \
             patch("recovery.download_item", fake_download):
            with self.assertRaises(RecoveryError):
                execute(Path(tmp), None, [], "UA", threading.Event(), lambda *a: None)
            report = json.loads((Path(tmp) / "_recovery" / "summary.json").read_text())
            self.assertEqual(report["statuses"], {"failed": 6, "pending": 30})
            self.assertEqual(report["outcome"], "needs_review")

if __name__ == "__main__":
    unittest.main()
