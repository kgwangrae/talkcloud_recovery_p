import hashlib
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import recovery
from test_fallback import CDN, JPEG, Fixture
from test_recovery import StubResponse


def box(tag, body):
    return (8 + len(body)).to_bytes(4, "big") + tag + body


MOVIE = box(b"ftyp", b"isom" + bytes(8)) + box(b"moov", b"metadata") + box(b"mdat", bytes(128))


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cloud = Fixture()
        self.url = CDN + "file?key=private"
        self.item = {"id": "1", "url": self.url, "name": "movie.mp4"}
        self.cloud.items = [self.item]
        self.cloud.files[self.url] = (MOVIE, "video/mp4")

    def collect(self):
        with patch("recovery.CloudClient", return_value=self.cloud):
            return recovery.execute(self.root, None, [], "test", threading.Event(), lambda *a: None)["statuses"]

    def test_cut_movie_with_matching_http_length_then_repair(self):
        self.cloud.files[self.url] = (MOVIE[:-1], "video/mp4")
        self.assertEqual(self.collect(), {"review": 1})
        self.cloud.files[self.url] = (MOVIE, "video/mp4")
        self.assertEqual(self.collect(), {"done": 1})
        self.assertEqual(self.collect(), {"done": 1})
        self.assertEqual(len(self.cloud.calls), 2)
        self.assertEqual({p.read_bytes() for p in self.root.rglob("*.mp4")}, {MOVIE[:-1], MOVIE})

    def test_old_success_with_matching_local_hash_is_rechecked(self):
        self.collect()
        path = next(self.root.rglob("*.mp4"))
        data = MOVIE[:-12]
        path.write_bytes(data)
        db = sqlite3.connect(self.root / "_recovery/state.sqlite3")
        with db:
            db.execute("DROP TABLE copies")  # Earlier versions only recorded the local hash.
            db.execute("UPDATE items SET size=?,sha256=?", (len(data), hashlib.sha256(data).hexdigest()))
        db.close()
        self.assertEqual(self.collect(), {"done": 1})
        self.assertEqual(len(self.cloud.calls), 2)
        self.assertEqual(path.read_bytes(), data)

    def test_new_size_information_invalidates_success(self):
        self.collect()
        self.item["size"] = len(MOVIE) - 1
        self.assertEqual(self.collect(), {"review": 1})

    def test_partial_status_even_without_range_header(self):
        response = StubResponse(JPEG)
        response.status_code = 206
        self.item["name"] = "photo.jpg"
        with patch.object(self.cloud, "get", return_value=response):
            self.assertEqual(self.collect(), {"failed": 1})
        self.assertFalse(list(self.root.rglob("*.jpg")))

    def test_stop_mid_stream_then_restart(self):
        stop = threading.Event()
        response = StubResponse(MOVIE)
        def chunks(chunk_size):
            yield MOVIE[:50]
            stop.set()
            yield MOVIE[50:]
        response.iter_content = chunks
        with patch.object(self.cloud, "get", return_value=response):
            result = recovery.download_item(self.cloud, self.root, "MEDIA", "1", self.item, stop)
        self.assertEqual(result.status, "pending")
        self.assertFalse(list(self.root.rglob("*.part")))
        self.assertEqual(self.collect(), {"done": 1})
        self.assertEqual(next(self.root.rglob("*.mp4")).read_bytes(), MOVIE)

    def test_review_and_poster_survive_pause_and_later_success(self):
        import csv
        self.cloud.files[self.url] = (MOVIE[:-8], "video/mp4")
        self.item.update(urlHq=self.url, urlNormal=CDN + "poster", url=CDN + "blocked?x")
        self.cloud.files[CDN + "poster"] = (JPEG, "image/jpeg")
        self.cloud.files[self.item["url"]] = recovery.PauseRecovery("요청 제한")
        with self.assertRaises(recovery.PauseRecovery):
            self.collect()
        manifest = self.root / "_recovery/manifest.csv"
        with manifest.open(encoding="utf-8-sig") as file:
            row = next(csv.DictReader(file))
        self.assertEqual(row["결과"], "확인 필요")
        self.assertEqual(Path(row["파일경로"]).parent.name, "needs_review")
        self.cloud.files[self.url] = (MOVIE, "video/mp4")
        self.assertEqual(self.collect(), {"done": 1})
        with manifest.open(encoding="utf-8-sig") as file:
            row = next(csv.DictReader(file))
        older = row["다른 저장 기록(상대경로, 미확인)"].splitlines()
        self.assertEqual({(self.root / p).read_bytes() for p in older}, {JPEG, MOVIE[:-8]})
        self.assertNotIn("key=private", manifest.read_text(encoding="utf-8-sig"))

    def test_missing_length_does_not_certify_an_opaque_attachment(self):
        response = StubResponse(b"part", "application/octet-stream")
        del response.headers["Content-Length"]
        self.item["name"] = "document.bin"
        with patch.object(self.cloud, "get", return_value=response):
            result = recovery.download_item(self.cloud, self.root, "FILE", "1", self.item, threading.Event())
        self.assertEqual(result.status, "review")
        self.assertEqual(Path(result.path).read_bytes(), b"part")

    def test_png_missing_final_checksum(self):
        import io
        from PIL import Image
        data = io.BytesIO()
        Image.new("RGB", (5, 5)).save(data, "PNG")
        self.item["name"] = "photo.png"
        self.cloud.files[self.url] = (data.getvalue()[:-1], "image/png")
        self.assertEqual(self.collect(), {"review": 1})
        self.cloud.files[self.url] = (data.getvalue(), "image/png")
        self.assertEqual(self.collect(), {"done": 1})

    def test_extended_and_open_ended_boxes(self):
        video = (box(b"ftyp", b"isom") + bytes.fromhex("00000001") + b"moov"
                 + (20).to_bytes(8, "big") + b"info" + bytes(4) + b"mdat" + b"data")
        self.cloud.files[self.url] = (video, "video/mp4")
        self.assertEqual(self.collect(), {"done": 1})

    def test_no_hard_links_and_interruption_between_publish_and_record(self):
        import errno
        with patch("recovery.os.link", side_effect=OSError(errno.ENOTSUP, "unsupported")):
            with patch.object(recovery.Store, "save_result", side_effect=RuntimeError("interrupted")):
                with self.assertRaises(RuntimeError):
                    self.collect()
            self.assertEqual(self.collect(), {"done": 1})
        self.assertEqual([p.read_bytes() for p in self.root.rglob("*.mp4")], [MOVIE])

    def test_disk_write_failure_does_not_publish_or_record_success(self):
        import errno
        with patch("recovery.os.fsync", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(recovery.PauseRecovery):
                self.collect()
        self.assertFalse(list(self.root.rglob("*.mp4")))
        self.assertFalse(list(self.root.rglob("*.part")))
        self.assertEqual(self.collect(), {"done": 1})

    def test_new_video_label_prevents_skipping_an_old_still(self):
        self.item["name"] = "photo.jpg"
        self.cloud.files[self.url] = (JPEG, "image/jpeg")
        self.assertEqual(self.collect(), {"done": 1})
        self.item["contentType"] = "VIDEO"
        self.cloud.files[self.url] = (MOVIE, "video/mp4")
        self.assertEqual(self.collect(), {"done": 1})
        self.assertEqual(next(self.root.rglob("*.mp4")).read_bytes(), MOVIE)
        self.assertEqual(next(self.root.rglob("*.jpg")).read_bytes(), JPEG)

    def test_animated_gif_cut_between_complete_frames_then_repair(self):
        import io
        from PIL import Image

        stream = io.BytesIO()
        first = Image.new("RGB", (16, 16), "blue")
        first.save(stream, "GIF", save_all=True, append_images=[Image.new("RGB", (16, 16), "red")],
                   duration=100)
        full = stream.getvalue()
        frame_control = b"!\xf9"
        cut = full[:full.index(frame_control, full.index(frame_control) + 1)]
        self.item["name"] = "사진.gif"
        self.cloud.files[self.url] = (cut, "image/gif")
        self.assertEqual(self.collect(), {"review": 1})
        self.cloud.files[self.url] = (full, "image/gif")
        self.assertEqual(self.collect(), {"done": 1})
        self.assertEqual({p.read_bytes() for p in self.root.rglob("*.gif")}, {cut, full})

    def test_sent_video_replaced_by_still_is_kept_for_review(self):
        self.cloud.files[self.url] = (JPEG, "image/jpeg")
        result = recovery.download_item(self.cloud, self.root, "FILE", "1", self.item, threading.Event())
        self.assertEqual(result.status, "review")
        self.assertEqual(Path(result.path).parent.name, "needs_review")
        self.assertEqual(Path(result.path).suffix, ".jpg")
        self.assertEqual(Path(result.path).read_bytes(), JPEG)

    def test_matroska_checks_declared_segment_extent_and_keeps_streaming_segments(self):
        # The one-byte EBML size 0xff denotes an unknown length, 0x84 denotes 4.
        header = b"\x1a\x45\xdf\xa3\x84webm"
        segment = b"\x18\x53\x80\x67"
        self.item["name"] = "movie.webm"
        for size, data, status in [(b"\x84", b"test", "done"), (b"\xff", b"test", "done"),
                                   (b"\x84", b"te", "review"), (b"\x40", b"", "review")]:
            with self.subTest(size=size, data=data):
                self.cloud.files[self.url] = (header + segment + size + data, "video/webm")
                result = recovery.download_item(self.cloud, self.root, "MEDIA", "1", self.item, threading.Event())
                self.assertEqual(result.status, status)
                self.assertEqual(Path(result.path).suffix, ".webm")

    def test_avi_cut_in_second_riff_section_uses_its_own_length(self):
        def riff(kind, payload):
            chunk = kind + payload
            return b"RIFF" + len(chunk).to_bytes(4, "little") + chunk

        full = riff(b"AVI ", b"info") + riff(b"AVIX", b"data")
        self.cloud.files[self.url] = (full[:-1], "video/avi")
        self.assertEqual(self.collect(), {"review": 1})
        self.cloud.files[self.url] = (full, "video/avi")
        self.assertEqual(self.collect(), {"done": 1})
        self.assertEqual(next((self.root / "videos").glob("*.avi")).read_bytes(), full)

    def test_recorded_transfer_size_disagrees_with_stored_bytes(self):
        self.assertEqual(self.collect(), {"done": 1})
        db = sqlite3.connect(self.root / "_recovery/state.sqlite3")
        with db:
            db.execute("UPDATE copies SET transfer_size=transfer_size+1")
        db.close()
        self.assertEqual(self.collect(), {"done": 1})
        self.assertEqual(self.collect(), {"done": 1})
        self.assertEqual(self.cloud.calls, [self.url, self.url])
