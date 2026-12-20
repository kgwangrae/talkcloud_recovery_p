"""Read-only, resumable extraction of files still available in Kakao TalkCloud.

This uses an *unofficial* web endpoint. All network requests made here are GET.
Browser login lives in browser_login.py; this module has no browser dependency.
"""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, contextmanager
import base64
import csv
import errno
import shutil
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
import re
import sqlite3
import stat
import struct
import sys
import tempfile
import threading
import time
import uuid

from PIL import Image, UnidentifiedImageError
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

import requests

API_URL = "https://drawer-api.kakao.com/mediaFile/list"
V2_MEDIA = "https://drawer-api.kakao.com/v2/mediaFile"
FETCH_COUNT = 100
RETRYABLE = {408, 500, 502, 503, 504}
RETRY_DELAYS = (1, 2, 4)
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif", ".tif", ".tiff", ".avif"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".webm"}


class RecoveryError(Exception):
    report: dict | None = None


class ServiceError(RecoveryError):
    """Repeated connection or service failures can affect the whole queue."""


class HTTPError(RecoveryError):
    def __init__(self, code: int):
        self.code = code
        reason = {
            401: "로그인 확인이 필요합니다.",
            403: "카카오에서 이 요청을 허용하지 않았습니다.",
            404: "이 주소에서 자료를 찾지 못했습니다.",
            410: "이 주소로는 더 이상 받을 수 없습니다.",
        }.get(code, "카카오 서버에서 요청을 처리하지 못했습니다.")
        super().__init__(f"{reason} (HTTP {code})")


def service_failure_for(exc: RecoveryError) -> bool:
    return isinstance(exc, ServiceError) or (isinstance(exc, HTTPError) and exc.code in RETRYABLE)


class IncompleteTransfer(RecoveryError):
    pass


class PauseRecovery(RecoveryError):
    """Stop all workers after a rate limit or local storage failure."""


class LoginExpired(RecoveryError):
    pass


class Interrupted(RecoveryError):
    pass


@dataclass
class Result:
    kind: str
    file_id: str
    status: str
    path: str = ""
    size: int = 0
    sha256: str = ""
    detected_type: str = ""
    error: str = ""
    service_failure: bool = False
    transfer_size: int | None = None
    capture: str = ""


def media_signature(prefix: bytes) -> str:
    """Identify common image/video signatures; do not guess from file size."""
    if prefix.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if prefix[:4] in (b"GIF8",):
        return "image/gif"
    if prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP":
        return "image/webp"
    if prefix.startswith(b"RIFF") and prefix[8:12] == b"AVI ":
        return "video/x-msvideo"
    if prefix[:2] == b"BM":
        return "image/bmp"
    if prefix[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    if len(prefix) >= 12 and prefix[4:8] == b"ftyp":
        brand = prefix[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"):
            return "image/heif"
        if brand in (b"avif", b"avis"):
            return "image/avif"
        return "video/mp4-or-mov"
    if prefix.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm-or-mkv"
    if prefix.startswith(b"\x1a\x0a\xdc\xab"):
        return "video/other"
    return ""


def listed_size(item: dict) -> int | None:
    value = str(item.get("size", ""))
    if not value.isdecimal():
        return None
    return int(value) or None


def check_boxes(path: Path, video: bool) -> str:
    """Walk top-level ISO boxes by offset, including extended and to-EOF sizes."""
    end = path.stat().st_size
    offset = 0
    payloads = set()
    with path.open("rb") as file:
        while offset < end:
            file.seek(offset)
            header = file.read(16)
            size = int.from_bytes(header[:4], "big")
            header_size = 8
            if size == 1:
                header_size = 16
                size = int.from_bytes(header[8:16], "big")
            elif size == 0:
                size = end - offset
            if len(header) < header_size or not header_size <= size <= end - offset:
                return "파일 내부에 기록된 구간 길이가 실제 내용과 맞지 않습니다."
            if size > header_size and header[4:8] in (b"moov", b"mdat", b"meta"):
                payloads.add(header[4:8])
            offset += size
    if not video and not payloads.intersection({b"meta", b"moov"}):
        return "사진 정보를 찾지 못했습니다."
    if video and not {b"moov", b"mdat"} <= payloads:
        return "동영상 정보 또는 영상 데이터 구간을 찾지 못했습니다."
    return ""


def check_saved_image(path: Path, detected: str) -> str:
    if detected not in IMAGE_SUFFIX:
        return ""
    try:
        if detected == "image/png":
            with Image.open(path) as picture:
                picture.verify()
            # Pillow stops at the IEND tag, before its checksum.
            with path.open("rb") as file:
                file.seek(-12, os.SEEK_END)
                if file.read(12) != b"\x00\x00\x00\x00IEND\xaeB\x60\x82":
                    return "PNG 파일의 끝을 확인하지 못했습니다."
        with Image.open(path) as picture:
            picture.load()
            for frame in range(1, getattr(picture, "n_frames", 1)):
                picture.seek(frame)
                picture.load()
    except UnidentifiedImageError:
        if detected in ("image/heif", "image/avif"):
            # Pillow support depends on the installed codecs.
            return ""
        return "사진 형식을 읽지 못했습니다."
    except (OSError, ValueError, SyntaxError, EOFError, IndexError, TypeError, OverflowError,
            struct.error, Image.DecompressionBombError):
        return "사진을 끝까지 읽지 못했습니다."
    return ""


def check_envelope(path: Path, kind: str, detected: str, suffix: str) -> str:
    """Cheap format checks also used when revisiting older successful downloads."""
    if kind == "FILE" and ((suffix in VIDEO_EXT and detected.startswith("image/"))
                           or (suffix in IMAGE_EXT and detected.startswith("video/"))):
        return "파일 이름에 표시된 종류와 받은 내용이 다릅니다."
    if detected == "image/gif":
        # Pillow can read a complete first frame even if the next frame never arrived.
        with path.open("rb") as file:
            file.seek(max(0, path.stat().st_size - 2))
            if file.read(2) != b"\x00;":
                return "GIF 파일의 끝을 확인하지 못했습니다."
    if detected == "video/webm-or-mkv":
        # RFC 8794 / 9559. Skip the EBML header and check the Segment's declared
        # extent without reading video frames. Streaming Segments may omit their size.
        end = path.stat().st_size
        with path.open("rb") as file:
            for tag in (b"\x1a\x45\xdf\xa3", b"\x18\x53\x80\x67"):
                if file.read(4) != tag:
                    return "동영상 정보를 끝까지 읽지 못했습니다."
                first = file.read(1)
                if not first or not first[0]:
                    return "동영상의 구간 길이를 읽지 못했습니다."
                width = 9 - first[0].bit_length()
                rest = file.read(width - 1)
                mask = (1 << (7 * width)) - 1
                size = int.from_bytes(first + rest, "big") & mask
                if len(rest) != width - 1 or file.tell() >= end:
                    return "동영상의 구간이 중간에 끊겼습니다."
                if size == mask and tag == b"\x18\x53\x80\x67":
                    break
                if size == 0 or size == mask or size > end - file.tell():
                    return "동영상의 구간 길이가 실제 내용과 맞지 않습니다."
                file.seek(size, os.SEEK_CUR)
    if detected == "video/x-msvideo":
        # Large OpenDML AVI files can have additional RIFF/AVIX sections.
        end = path.stat().st_size
        with path.open("rb") as file:
            while file.read(4) == b"RIFF":
                raw_size = file.read(4)
                size = int.from_bytes(raw_size, "little")
                if len(raw_size) != 4 or size <= 4 or size > end - file.tell():
                    return "동영상의 구간 길이가 실제 내용과 맞지 않습니다."
                file.seek(size + size % 2, os.SEEK_CUR)
    return ""


def check_content(path: Path, kind: str, detected: str, suffix: str) -> str:
    problem = check_envelope(path, kind, detected, suffix)
    if problem:
        return problem
    if detected in ("video/mp4-or-mov", "image/heif", "image/avif"):
        problem = check_boxes(path, detected.startswith("video/"))
        if problem:
            return problem
    if detected == "image/webp":
        with path.open("rb") as file:
            if int.from_bytes(file.read(8)[4:8], "little") + 8 > path.stat().st_size:
                return "파일 내부에 기록된 길이보다 짧습니다."
    if kind == "FILE" and not detected and suffix in IMAGE_EXT | VIDEO_EXT:
        return "확장자에 해당하는 사진·동영상 형식을 확인하지 못했습니다."
    if kind == "MEDIA" and not detected:
        return "파일 형식을 확인하지 못했습니다."
    return check_saved_image(path, detected)


def size_problem(item, size, transfer_size, detected):
    if transfer_size is not None and transfer_size != size:
        return "서버 응답과 대조한 크기가 저장된 파일의 크기와 다릅니다."
    advertised = listed_size(item)
    if advertised and advertised != size:
        return f"보관함 표시 {advertised:,}바이트와 저장본 {size:,}바이트가 다릅니다."
    if not advertised and transfer_size is None and detected not in {
        "image/jpeg", "image/png", "image/gif", "image/webp", "image/bmp", "image/tiff",
    }:
        return "전체 크기를 대조할 정보가 없습니다."
    return ""


def capture_time(path: Path, detected: str) -> datetime | None:
    if detected in IMAGE_SUFFIX:
        try:
            with Image.open(path) as picture:
                tags = picture.getexif()
                exif = tags.get_ifd(0x8769)
                capture = datetime.strptime(exif.get(36867) or tags.get(36867), "%Y:%m:%d %H:%M:%S")
                offset = exif.get(36881) or tags.get(36881)
                return datetime.fromisoformat(capture.isoformat() + offset) if offset else capture
        except (KeyError, OSError, SyntaxError, ValueError, TypeError, OverflowError, IndexError,
                EOFError, struct.error, Image.DecompressionBombError):
            pass
    return None


def saved_file_matches(path: str, size: int, sha256: str, stop=None, *, pause_on_io=False) -> bool:
    """Skip previously collected files only when their hash still matches."""
    if not path or not sha256 or size <= 0:
        return False
    try:
        file = Path(path)
        entry = file.stat()
        if not stat.S_ISREG(entry.st_mode) or entry.st_size != size:
            return False
        digest = hashlib.sha256()
        with file.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                if stop is not None and stop.is_set():
                    raise Interrupted("파일 확인을 중단했습니다.")
                digest.update(block)
        return digest.hexdigest() == sha256
    except FileNotFoundError:
        return False
    except OSError as exc:
        if pause_on_io:
            raise PauseRecovery("저장한 파일을 읽지 못했습니다. 장치 연결과 읽기 권한을 확인한 뒤 "
                                "같은 폴더에서 ‘전체 가져오기’를 누르세요.") from exc
        return False


def allowed_download_host(url: str) -> bool:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        trusted = any(host == domain or host.endswith("." + domain)
                      for domain in ("kakao.com", "kakaocdn.net", "daumcdn.net"))
        return (trusted and parts.scheme == "https" and not parts.username and not parts.password
                and parts.port in (None, 443) and not parts.fragment
                and not re.search(r"[\\\x00-\x20\x7f]", url))
    except ValueError:
        return False


def safe_name(name: str, max_chars: int = 135) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or ""))
    name = name.strip(" .") or "file"
    if name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{x}" for x in range(1, 10)), *(f"LPT{x}" for x in range(1, 10))}:
        name = "_" + name
    return name[:max_chars].rstrip(" .") or "file"


def csv_value(value):
    # Chat titles and filenames may be supplied by other people. Keep the raw text in SQLite.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def source_stamp(item: dict) -> str:
    value = item.get("createdAt")
    if value is None:
        return ""
    return str(value)


def display_kakao_time(item: dict) -> str:
    """Display server-provided time in KST without calling it capture time."""
    raw = item.get("createdAt")
    try:
        value = float(raw)
        if value <= 0:
            return ""
        if value > 10_000_000_000:
            value /= 1000
        return datetime.fromtimestamp(value, tz=timezone(timedelta(hours=9))).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def valid_items(payload: object) -> tuple[list[dict], int | None, bool | None]:
    if not isinstance(payload, dict):
        raise RecoveryError("목록 응답이 객체 형식이 아닙니다.")
    if "items" not in payload and "mediaFiles" not in payload:
        raise RecoveryError("목록 응답 형식이 바뀌었습니다(items/mediaFiles 없음).")
    first = payload.get("items")
    second = payload.get("mediaFiles")
    raw = (first if first else second) if isinstance(second, list) else first
    if not isinstance(raw, list):
        raise RecoveryError("목록이 배열 형식이 아닙니다.")
    # Keep page positions, including a missing final cursor. One malformed
    # record must not prevent saving its neighbours.
    raw = [i if isinstance(i, dict) else {} for i in raw]
    total = payload.get("totalCount")
    try:
        total = int(total) if total is not None else None
    except (ValueError, TypeError):
        total = None
    more = payload.get("hasMore")
    if isinstance(more, str):
        more = {"true": True, "false": False}.get(more.lower())
    more = bool(more) if more in (True, False) else None
    if not raw and total is None and more is None:
        # An empty array alone cannot prove that the account has no media.
        raise RecoveryError("빈 목록의 개수·종료 정보를 확인하지 못했습니다. 로그인 또는 웹 요청을 확인하세요.")
    return raw, total, more


def item_key(item: dict) -> str:
    value = item.get("id") or item.get("drawerId")
    if not isinstance(value, (str, int)) or isinstance(value, bool) or not str(value).strip():
        raise RecoveryError("고유 ID가 없는 항목이 발견됐습니다.")
    return str(value)


# Keep descriptive fields learned from a detail view across scans. Download
# addresses and availability flags must always come from the current scan.
DESCRIPTIVE_FIELDS = ("originalFilename", "originalFileName", "fileName", "name",
                      "chatName", "hashedChatId", "createdAt", "contentType", "extension")


REPORT_STATE = "report.state"
SAVE_FOLDERS = ("photos", "videos", "previews", "sent_as_files", "needs_review")


@contextmanager
def report_writer(directory: Path):
    """Lock just this archive. Closing releases the lock even after a crash.

    A nonempty file means the CSV and summary have not both been published.
    Never remove the file while another process might be opening the same lock.
    """
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / REPORT_STATE, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b") as marker:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(marker.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RecoveryError("이 폴더에 동시에 저장할 수 없습니다. 다른 창에서 진행 중인 작업이 끝난 뒤 "
                                "다시 시도하세요. 다른 작업이 없다면 저장 위치와 쓰기 권한을 확인하세요.") from exc
        marker.seek(0)
        marker.write(b"1")
        marker.flush()
        yield marker


def next_step(status: str, sample_excluded: bool) -> str:
    if status == "pending":
        return ("시험 대상에서 제외됐습니다. " if sample_excluded else "") + "같은 폴더에서 ‘전체 가져오기’를 누르세요."
    return {
        "review": "‘파일경로’의 파일을 열어 보세요. 내용이 빠졌다면 카카오 웹에서 따로 저장하세요.",
        "preview": "더 큰 사진이나 동영상이 필요하면 카카오 웹에서 같은 항목을 열어 보세요.",
        "failed": "카카오 웹에서 같은 항목을 열어 보세요. 일시적인 오류라면 같은 폴더에서 ‘전체 가져오기’를 다시 누르세요.",
        "previous": "전에 받았다면 ‘이전 저장 위치’를 확인하세요. 목록에서 빠진 이유는 알 수 없습니다.",
    }.get(status, "")


class Store:
    """One local SQLite database; no credentials are stored."""

    def __init__(self, root: Path):
        self.root = root
        self.alternatives = {}
        self.dir = root / "_recovery"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.dir / "state.sqlite3")
        try:
            self.initialize_schema()
        except sqlite3.Error:
            self.db.close()
            raise

    def initialize_schema(self):
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS items (
            kind TEXT NOT NULL, file_id TEXT NOT NULL, metadata TEXT NOT NULL,
            views TEXT NOT NULL, last_run TEXT NOT NULL, status TEXT NOT NULL,
            path TEXT NOT NULL DEFAULT '', size INTEGER NOT NULL DEFAULT 0,
            sha256 TEXT NOT NULL DEFAULT '', detected_type TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '', updated REAL NOT NULL,
            PRIMARY KEY (kind,file_id))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS scopes (
            name TEXT PRIMARY KEY, run_id TEXT NOT NULL, state TEXT NOT NULL,
            discovered INTEGER NOT NULL, total_reported INTEGER,
            error TEXT NOT NULL DEFAULT '')""")
        # Relative paths survive archive moves. Only the current, hash-matched
        # copy counts toward completion. Other copies are historical locations.
        self.db.execute("""CREATE TABLE IF NOT EXISTS copies (
            kind TEXT, file_id TEXT, relative_path TEXT, sha256 TEXT,
            transfer_size INTEGER, capture TEXT, status TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(kind,file_id,relative_path))""")
        if "status" not in {column[1] for column in self.db.execute("PRAGMA table_info(copies)")}:
            self.db.execute("ALTER TABLE copies ADD COLUMN status TEXT NOT NULL DEFAULT ''")
        # One transfer at a time under the archive lock. An empty receipt
        # identifies an unfinished download; a filled one describes verified bytes.
        self.db.execute("""CREATE TABLE IF NOT EXISTS active_transfer (
            slot INTEGER PRIMARY KEY CHECK(slot=1), part TEXT NOT NULL, receipt TEXT)""")
        self.db.commit()

    def begin_transfer(self, part: Path) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO active_transfer VALUES(1,?,NULL)",
                            (part.relative_to(self.root).as_posix(),))

    def publish(self, part: Path, result: Result, *, metadata=None, cleanup=None) -> None:
        def before_publish(candidate):
            receipt = asdict(result)
            receipt["path"] = candidate.relative_to(self.root).as_posix()
            with self.db:
                self.db.execute("UPDATE active_transfer SET receipt=? WHERE slot=1",
                                (json.dumps(receipt, ensure_ascii=False),))
                if metadata is not None:
                    self.db.execute("UPDATE items SET metadata=? WHERE kind=? AND file_id=?",
                                    (json.dumps(metadata, ensure_ascii=False), result.kind, result.file_id))
            if cleanup is not None:
                cleanup.pop_all()  # The archive now owns the verified temp across failures.

        try:
            dest = publish_file(part, Path(result.path), result.size, result.sha256, before_publish)
            result.path = str(dest)
            part.unlink(missing_ok=True)
        except OSError as exc:
            raise PauseRecovery("받은 파일을 저장 위치에 놓지 못했습니다. 저장 장치 연결과 쓰기 권한, "
                                "여유 공간을 확인한 뒤 같은 폴더에서 ‘전체 가져오기’를 누르세요.") from exc

    def resume_transfer(self, stop) -> None:
        row = self.db.execute("SELECT part,receipt FROM active_transfer WHERE slot=1").fetchone()
        if not row:
            return
        part = self.local_path(row[0])
        if part.suffix != ".part" or part.parent.name not in SAVE_FOLDERS:
            raise RecoveryError("중단된 작업의 임시 파일 위치를 확인하지 못했습니다.")
        if not row[1]:
            part.unlink(missing_ok=True)
        else:
            result = Result(**json.loads(row[1]))
            result.path = str(self.local_path(result.path))
            verified = saved_file_matches(result.path, result.size, result.sha256, stop, pause_on_io=True)
            if verified:
                part.unlink(missing_ok=True)
            elif saved_file_matches(str(part), result.size, result.sha256, stop, pause_on_io=True):
                self.publish(part, result)
                verified = True
            if verified:
                prior = self.db.execute("SELECT status FROM items WHERE kind=? AND file_id=?",
                                        (result.kind, result.file_id)).fetchone()
                priority = {"done": 3, "review": 2, "preview": 1}
                if prior and priority[result.status] >= priority.get(prior[0], 0):
                    self.save_result(result)
                    return
                self.remember(result)
            # If both copies changed, leave the files intact for the owner.
        with self.db:
            self.db.execute("DELETE FROM active_transfer")

    def remember(self, result: Result) -> None:
        if result.path:
            relative = Path(result.path).relative_to(self.root).as_posix()
            self.db.execute("""INSERT OR REPLACE INTO copies VALUES(?,?,?,?,?,?,?)""",
                            (result.kind, result.file_id, relative, result.sha256,
                             result.transfer_size, result.capture, result.status))

    def close(self) -> None:
        self.db.close()

    def record_page(self, kind: str, view: str, items: list[dict], run_id: str) -> None:
        now = time.time()
        for item in items:
            file_id = item_key(item)
            previous = self.db.execute("SELECT views,last_run,metadata FROM items WHERE kind=? AND file_id=?",
                                       (kind, file_id)).fetchone()
            if previous:
                earlier = json.loads(previous[2])
                known_size = listed_size(earlier)
                if previous[1] != run_id:
                    earlier = {key: earlier[key] for key in DESCRIPTIVE_FIELDS if key in earlier}
                item = {**earlier, **{k: v for k, v in item.items() if v is not None and v != ""}}
                if known_size and not listed_size(item):
                    item["size"] = known_size
            views = set(json.loads(previous[0])) if previous and previous[1] == run_id else set()
            views.add(view)
            # Retain status and saved file; replace only the latest metadata / source views.
            self.db.execute("""INSERT INTO items(kind,file_id,metadata,views,last_run,status,updated)
                VALUES(?,?,?,?,?,'pending',?) ON CONFLICT(kind,file_id) DO UPDATE SET
                metadata=excluded.metadata,views=excluded.views,last_run=excluded.last_run,updated=excluded.updated""",
                (kind, file_id, json.dumps(item, ensure_ascii=False), json.dumps(sorted(views)), run_id, now))
        self.db.commit()

    def record_scope(self, view: str, run_id: str, state: str, discovered: int,
                     total: int | None, error: str = "") -> None:
        self.db.execute("""INSERT INTO scopes VALUES(?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET
            run_id=excluded.run_id,state=excluded.state,discovered=excluded.discovered,
            total_reported=excluded.total_reported,error=excluded.error""",
            (view, run_id, state, discovered, total, error[:500]))
        self.db.commit()

    def local_path(self, path: str) -> Path:
        recorded = Path(path.replace("\\", "/"))
        folder = recorded.parent.name
        if folder in SAVE_FOLDERS:
            return self.root / folder / recorded.name
        return self.root / recorded.name

    def copy_info(self, result: Result):
        return self.db.execute("""SELECT transfer_size,capture,status FROM copies
            WHERE kind=? AND file_id=? AND relative_path=? AND sha256=?""",
            (result.kind, result.file_id, Path(result.path).relative_to(self.root).as_posix(),
             result.sha256)).fetchone()

    def check_copy(self, result: Result, item: dict, stop, *, recheck_format: bool) -> bool:
        path = Path(result.path)
        if not saved_file_matches(result.path, result.size, result.sha256, stop):
            return False
        try:
            if recheck_format:
                with path.open("rb") as file:
                    result.detected_type = media_signature(file.read(256))
                if not result.capture:
                    taken = capture_time(path, result.detected_type)
                    result.capture = taken.isoformat() if taken else ""
            check = check_content if recheck_format else check_envelope
            suffix = path.suffix.lower()
            if result.kind == "FILE":
                suffix = classify_target(self.root, result.kind, result.file_id, item).suffix
                if suffix == ".bin":
                    suffix = path.suffix.lower()
            problem = check(path, result.kind, result.detected_type, suffix)
        except OSError:
            return False
        if result.status == "done" or (result.status == "review" and not result.error):
            if (result.kind == "MEDIA" and result.detected_type.startswith("image/")
                    and classify_target(self.root, result.kind, result.file_id, item).parent.name == "videos"):
                problem = "보관함에는 동영상으로 표시되지만 저장된 파일은 사진입니다."
            problem = problem or size_problem(item, result.size, result.transfer_size, result.detected_type)
        elif result.status == "preview" and result.detected_type not in IMAGE_SUFFIX:
            problem = "미리보기 사진을 확인하지 못했습니다."
        if problem:
            result.status, result.error = "review", problem
        return True

    def verified_copy(self, result: Result, item: dict, stop) -> Result | None:
        # Always check the local copy, even if the original drive is still mounted.
        candidate = self.local_path(result.path)
        moved = str(candidate) != result.path
        result.path = str(candidate)
        info = self.copy_info(result)
        if info:
            result.transfer_size, result.capture = info[:2]
        original_status = result.status
        if not self.check_copy(result, item, stop, recheck_format=not info):
            if not info and candidate != self.root and result.sha256:
                self.remember(result)
            self.db.execute("""UPDATE items SET status='pending',path='',size=0,sha256='',
                               detected_type='',error='기존 파일을 확인하지 못했습니다.'
                               WHERE kind=? AND file_id=?""", (result.kind, result.file_id))
            return None
        if moved or not info or original_status != result.status:
            self.save_result(result)
        elif not info[2]:
            # Migrate earlier copy records in the verification transaction.
            self.remember(result)
        return result

    def recorded_alternatives(self, kind, file_id, item, stop, current, checked_path):
        # A file can return to its recorded location after a failed attempt, or
        # its original can return after the app has fallen back to a preview.
        preview = current if current and current.status == "preview" else None
        primary = current if current and current.status == "review" else None
        rows = self.db.execute("""SELECT relative_path,sha256,transfer_size,capture,status FROM copies
            WHERE kind=? AND file_id=? ORDER BY rowid DESC""", (kind, file_id))
        for relative, digest, length, capture, status in rows:
            path = self.local_path(relative)
            if path == checked_path:
                continue
            if not status:
                # Older records distinguished copies by their destination directory.
                status = {"photos": "done", "videos": "done", "sent_as_files": "done",
                          "previews": "preview", "needs_review": "review"}.get(path.parent.name)
            if not status or (status == "preview" and preview) or (status == "review" and primary):
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            result = Result(kind, file_id, status, str(path), size, digest, transfer_size=length, capture=capture)
            if not self.check_copy(result, item, stop, recheck_format=True):
                continue
            if result.status == "done":
                return result, None
            if result.status == "review" and not primary:
                result.error = result.error or "전에 저장한 파일의 내용을 확인해 주세요."
                primary = result
            if result.status == "preview":
                preview = result
        return (primary, preview) if primary else (preview, None)

    def pending(self, run_id: str, stop=None, emit=None) -> list[tuple[str, str, dict]]:
        # A failed attempt belongs to the run that made it. A later sample or
        # interrupted run may never reach that item.
        self.db.execute("""UPDATE items SET status='pending',error='지난 시도에서 실패했습니다. ' || error
                           WHERE last_run=? AND status='failed'""", (run_id,))
        self.db.commit()
        self.alternatives.clear()
        rows = self.db.execute("""SELECT kind,file_id,metadata,status,path,size,sha256,detected_type,error FROM items
             WHERE last_run=? ORDER BY CASE kind WHEN 'MEDIA' THEN 0 ELSE 1 END, file_id""", (run_id,)).fetchall()
        pending = []
        for index, (kind, file_id, meta, state, *saved) in enumerate(rows):
            if emit and (index % 20 == 0 or index + 1 == len(rows)):
                emit("verify", "저장 폴더의 파일을 목록과 대조하고 있습니다.", (index, len(rows)))
            if stop is not None and stop.is_set():
                raise Interrupted("파일 확인을 중단했습니다.")
            metadata = json.loads(meta)
            current = None
            checked_path = None
            if state in ("done", "review", "preview"):
                checked_path = self.local_path(saved[0]) if saved[0] else None
                current = self.verified_copy(Result(kind, file_id, state, *saved), metadata, stop)
                if current and current.status == "done":
                    continue
            primary, preview = self.recorded_alternatives(kind, file_id, metadata, stop, current, checked_path)
            if primary:
                if primary is not current:
                    self.save_result(primary)
                if primary.status == "done":
                    continue
                self.alternatives[(kind, file_id)] = (primary, preview)
            pending.append((kind, file_id, metadata))
        self.db.commit()
        return pending

    def save_partial(self, result: Result, metadata: dict, primary: Result) -> None:
        # Keep a second copy discoverable without replacing the primary result
        # if the next request is interrupted or rate-limited.
        if result is not primary:
            self.remember(result)
        self.save_result(primary, metadata)

    def save_result(self, result: Result, metadata: dict | None = None) -> None:
        self.remember(result)
        if metadata is not None:
            self.db.execute("UPDATE items SET metadata=? WHERE kind=? AND file_id=?",
                            (json.dumps(metadata, ensure_ascii=False), result.kind, result.file_id))
        self.db.execute("""UPDATE items SET status=?, path=?, size=?, sha256=?,
           detected_type=?,error=?,updated=? WHERE kind=? AND file_id=?""",
           (result.status, result.path, result.size, result.sha256, result.detected_type,
            result.error[:1000], time.time(), result.kind, result.file_id))
        self.db.execute("DELETE FROM active_transfer")
        self.db.commit()

    def summary(self, run_id: str) -> dict:
        count_by_type = {kind: self.db.execute(
            "SELECT COUNT(*) FROM items WHERE last_run=? AND kind=?", (run_id, kind)).fetchone()[0]
            for kind in ("MEDIA", "FILE")}
        status = {row[0]: row[1] for row in self.db.execute(
            "SELECT status,COUNT(*) FROM items WHERE last_run=? GROUP BY status", (run_id,))}
        scopes = [dict(name=n, state=s, discovered=d, reported_total=t, error=e)
                  for n, s, d, t, e in self.db.execute(
                      "SELECT name,state,discovered,total_reported,error FROM scopes WHERE run_id=? ORDER BY name", (run_id,))]
        return {"run_id": run_id, "media_items": count_by_type["MEDIA"],
                "file_items": count_by_type["FILE"], "statuses": status,
                "scopes": scopes, "cloud_direct_upload": "not_checked"}

    def export(self, run_id: str, expected_count: int | None = None, sample_limit: int | None = None, sample_keys=(),
               interrupted=False, checked=True, already_saved=0, reason="") -> dict:
        summary = self.summary(run_id)
        summary["web_display_count_reference"] = expected_count
        summary["interrupted"] = interrupted
        summary["reason"] = reason
        summary["reported_at"] = datetime.now().astimezone().isoformat(timespec="minutes")
        summary["already_saved"] = already_saved
        summary["checked"] = checked
        if not checked:
            # Do not re-read a whole disk after cancellation. Keep database evidence
            # for the next run, and report this scan as unverified.
            summary["statuses"] = {"pending": sum(summary["statuses"].values())}
        summary["sample_limit"] = sample_limit
        if sample_limit is not None:
            counts = {}
            for key in sample_keys:
                state, = self.db.execute("SELECT status FROM items WHERE kind=? AND file_id=?", key).fetchone()
                counts[state] = counts.get(state, 0) + 1
            summary["sample_statuses"] = counts
            if checked:
                summary["outside_sample"] = max(0, sum(summary["statuses"].values()) - already_saved - len(sample_keys))
        # 'done' means stored bytes, not a guaranteed camera original.
        expected_scopes = {f"{kind}:joined={flag}" for kind in ("MEDIA", "FILE") for flag in ("true", "false")}
        recorded_scopes = {scope["name"] for scope in summary["scopes"]}
        scope_issues = [scope["name"] for scope in summary["scopes"] if scope["state"] != "complete"]
        scope_issues.extend(sorted(expected_scopes - recorded_scopes))
        unresolved = sum(summary["statuses"].get(key, 0) for key in ("failed", "pending", "review", "preview"))
        reference_gap = expected_count is not None and summary["media_items"] < expected_count
        previous_count, = self.db.execute("SELECT COUNT(*) FROM items WHERE last_run<>?", (run_id,)).fetchone()
        summary["previous_only"] = previous_count
        if interrupted:
            summary["outcome"] = "needs_review"
        elif sample_limit is not None:
            summary["outcome"] = "sample"
        elif scope_issues or unresolved or reference_gap or previous_count or not summary["statuses"]:
            summary["outcome"] = "needs_review"
        else:
            summary["outcome"] = "collected_checked_scopes"
        summary["scope_issues"] = scope_issues
        summary["unresolved_count"] = unresolved
        summary["web_reference_gap"] = bool(reference_gap)
        summary["notes"] = [
            "웹 표시 개수와 API MEDIA 항목의 범위가 같다고 보장하지 않습니다.",
            "직접 업로드한 드라이브의 파일은 이번 버전의 자동 수집 범위가 아닙니다.",
            "파일 원본의 카메라 촬영시각과 카카오 createdAt은 별개입니다.",
            "sample_limit 값이 있으면 시험용 일부 파일만 받았으며 전체 복구가 아닙니다.",
            "저장 완료는 수신된 파일의 보존을 뜻하며 카메라 원본 화질이나 영상 재생까지 보장하지 않습니다.",
        ]
        csv_path = self.dir / "manifest.csv"
        csv_tmp = self.dir / "manifest.csv.tmp"
        with csv_tmp.open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(["결과", "이번 시험 대상", "대화방", "원래이름", "카카오기록시각(KST, 촬영일 아님)",
                             "파일경로", "오류", "할 일", "EXIF 촬영시각", "이전 저장 위치(미확인)",
                             "다른 저장 기록(상대경로, 미확인)", "종류", "항목ID", "조회경로", "상태",
                             "카카오createdAt(원값)", "ContentType", "파일크기", "SHA256", "검사된형식",
                             "보관함 크기(바이트)", "서버 응답과 대조한 크기(바이트)"])
            copies = {}
            for k, fid, rel, digest, length, capture in self.db.execute(
                    "SELECT kind,file_id,relative_path,sha256,transfer_size,capture FROM copies"):
                copies.setdefault((k, fid), {})[rel] = (digest, length, capture)
            labels = {"done": "저장", "review": "확인 필요", "preview": "미리보기", "failed": "실패",
                      "pending": "미완료", "previous": "이전 기록"}
            rows = self.db.execute("""SELECT last_run,kind,file_id,metadata,views,status,path,size,sha256,detected_type,error
                                      FROM items ORDER BY last_run=? DESC,kind,file_id""", (run_id,))
            for last_run, kind, file_id, raw, views, status, path, size, sha256, typ, error in rows:
                old_path = ""
                if last_run != run_id or not checked:
                    old_path = str(self.local_path(path)) if path else ""
                    path, size, sha256, typ = "", "", "", ""
                    if last_run != run_id:
                        status, error = "previous", "이번 목록에서 확인하지 못했습니다."
                    else:
                        status, error = "pending", "확인 전 중단"
                item = json.loads(raw)
                others = copies.get((kind, file_id), {})
                location = path or old_path
                current = others.pop(self.local_path(location).relative_to(self.root).as_posix(), None) if location else None
                length, capture = current[1:] if current and current[0] == sha256 else ("", "")
                selected = (kind, file_id) in sample_keys
                excluded = sample_limit is not None and checked and not selected and not interrupted
                row = [labels.get(status, status), "예" if selected else "",
                       room_label(item), source_name(item), display_kakao_time(item), path, error,
                       next_step(status, excluded), capture, old_path, "\n".join(sorted(others)),
                       kind, file_id, ",".join(json.loads(views)), status, source_stamp(item),
                       item.get("contentType", ""), size, sha256, typ, listed_size(item), length]
                writer.writerow(map(csv_value, row))
        try:
            os.replace(csv_tmp, csv_path)
        except PermissionError as exc:
            raise RecoveryError("결과표를 갱신하지 못했습니다. manifest.csv를 닫고 저장 권한을 확인한 뒤 "
                                "같은 폴더에서 다시 실행하세요. 지난 결과 보기에 이번 작업은 반영되지 않았습니다.") from exc
        text = json.dumps(summary, ensure_ascii=False, indent=2)
        summary_tmp = self.dir / "summary.json.tmp"
        try:
            summary_tmp.write_text(text, encoding="utf-8")
            os.replace(summary_tmp, self.dir / "summary.json")
        except OSError as exc:
            raise RecoveryError("결과 요약을 저장하지 못했습니다. 저장 공간과 쓰기 권한을 확인한 뒤 같은 폴더에서 다시 실행하세요.") from exc
        if summary["outcome"] == "collected_checked_scopes":
            # Preserve the last scoped completion if a later run is interrupted.
            previous_tmp = self.dir / "last_collected_summary.json.tmp"
            previous_tmp.write_text(text, encoding="utf-8")
            os.replace(previous_tmp, self.dir / "last_collected_summary.json")
            previous_csv_tmp = self.dir / "last_collected_manifest.csv.tmp"
            shutil.copyfile(csv_path, previous_csv_tmp)
            os.replace(previous_csv_tmp, self.dir / "last_collected_manifest.csv")
        return summary


def build_cookie_jar(cookies: list[dict]) -> requests.cookies.RequestsCookieJar:
    jar = requests.cookies.RequestsCookieJar()
    for c in cookies:
        domain = str(c.get("domain", "")).lower()
        if not (domain == "kakao.com" or domain.endswith(".kakao.com")):
            continue
        jar.set(str(c["name"]), str(c["value"]), domain=domain, path=c.get("path") or "/")
    return jar


def wait_advice(value: str) -> str:
    """Retry-After is either seconds or an HTTP date. Never echo arbitrary headers."""
    korea = timezone(timedelta(hours=9))
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            seconds = int(value)
            until = datetime.now(korea) + timedelta(seconds=seconds)
            delay = f"최소 {seconds:,}초 기다린 뒤 "
        else:
            until = parsedate_to_datetime(value)
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            until = until.astimezone(korea)
            delay = ""
        return f"{delay}한국시간 {until:%Y-%m-%d %H:%M:%S} 이후에"
    except (ValueError, TypeError, OverflowError, OSError):
        return "잠시 후"


def with_retries(operation, stop, delays=RETRY_DELAYS):
    """One budget per URL, covering both connection and body for downloads."""
    body_retried = False
    for attempt in range(len(delays) + 1):
        if stop.is_set():
            raise Interrupted("사용자가 중단했습니다.")
        try:
            return operation()
        except HTTPError as exc:
            if exc.code not in RETRYABLE or attempt == len(delays):
                raise
        except requests.exceptions.SSLError as exc:
            raise ServiceError("보안 연결을 확인하지 못했습니다. 기기의 날짜와 인터넷 연결을 확인하세요.") from exc
        except IncompleteTransfer as exc:
            # A second full transfer can be expensive for videos.
            if body_retried or attempt == len(delays):
                # An individual bad file must not stop the rest of the archive.
                if isinstance(exc.__cause__, requests.RequestException):
                    raise ServiceError(str(exc)) from exc
                raise
            body_retried = True
        except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ContentDecodingError) as exc:
            if attempt == len(delays):
                raise ServiceError("카카오에 연결하지 못했습니다. 인터넷 연결을 확인하세요.") from exc
        except requests.RequestException as exc:
            raise RecoveryError("이 주소에서 파일이나 목록을 가져오지 못했습니다.") from exc
        if stop.wait(delays[attempt]):
            raise Interrupted("사용자가 중단했습니다.")


class CloudClient:
    def __init__(self, cookies: list[dict], user_agent: str, stop: threading.Event):
        self.cookies = cookies
        self.user_agent = user_agent
        self.stop = stop
        self.local = threading.local()
        self.version = 0
        self.until_ms = int(time.time() * 1000)
        self.legacy_scopes = set()
        self.rooms = {}

    def update_cookies(self, cookies: list[dict]) -> None:
        if cookies != self.cookies:
            self.cookies = cookies
            self.version += 1

    def session(self) -> requests.Session:
        if getattr(self.local, "version", -1) != self.version:
            s = requests.Session()
            s.cookies.update(build_cookie_jar(self.cookies))
            s.headers.update({"User-Agent": self.user_agent,
                              "Accept": "application/json+javascript",
                              "Referer": "https://talkcloud.kakao.com/"})
            old = getattr(self.local, "session", None)
            self.local.session = s
            self.local.version = self.version
            if old:
                old.close()
        return self.local.session

    def get(self, url: str, *, params: dict | None = None, stream: bool = False) -> requests.Response:
        if stream:
            # The caller must retry the whole file, including iter_content().
            return self._get_once(url, params, stream)
        return with_retries(lambda: self._get_once(url, params, stream), self.stop)

    def _get_once(self, url, params, stream):
        target = url
        for hop in range(6):
            if self.stop.is_set():
                raise Interrupted("사용자가 중단했습니다.")
            if not allowed_download_host(target):
                raise RecoveryError("카카오에서 제공한 다운로드 주소를 확인할 수 없습니다.")
            response = self.session().get(
                target, params=params if hop == 0 else None, stream=stream,
                headers={"Accept-Encoding": "identity"} if stream else None,
                timeout=(10, 75), allow_redirects=False)
            delay = response.headers.get("Retry-After", "")
            if response.status_code == 429 or (delay and response.status_code >= 300):
                response.close()
                raise PauseRecovery("카카오에서 대기를 요청해 중단했습니다. " + wait_advice(delay)
                                    + " 같은 폴더에서 ‘전체 가져오기’를 누르세요.")
            if not response.is_redirect:
                break
            target = urljoin(response.url, response.headers["Location"])
            response.close()
            if stream and urlsplit(target).hostname == "accounts.kakao.com":
                raise ServiceError("카카오 로그인 화면으로 이동했습니다.")
            if not stream and urlsplit(target).hostname != "drawer-api.kakao.com":
                raise LoginExpired("카카오 웹에서 다시 로그인한 뒤 이어받으세요.")
        else:
            raise RecoveryError("다운로드 주소가 계속 바뀝니다. 다음 실행에서 다시 시도하세요.")
        if not stream and response.status_code in (401, 403):
            response.close()
            raise LoginExpired("카카오 목록 접근이 거절됐습니다. 로그인 상태를 확인하세요.")
        if response.status_code >= 400:
            response.close()
            raise HTTPError(response.status_code)
        return response

    def list_page(self, kind: str, joined: bool, offset: str | None = None) -> tuple[list[dict], int | None, bool | None]:
        params = {"verticalType": kind, "fetchCount": FETCH_COUNT,
                  "joined": "true" if joined else "false", "direction": "ASC"}
        if offset:
            params["offset"] = offset
        scope = kind, joined
        if scope not in self.legacy_scopes:
            try:
                with self.get(V2_MEDIA + "/list", params={**params, "from": "0", "to": self.until_ms}) as response:
                    try:
                        return valid_items(response.json())
                    except (ValueError, RecoveryError) as exc:
                        if offset is not None:
                            raise RecoveryError("다음 페이지의 목록 형식을 확인하지 못했습니다.") from exc
                        self.legacy_scopes.add(scope)
            except HTTPError as exc:
                if offset is not None or exc.code not in (404, 405, 410):
                    raise
                self.legacy_scopes.add(scope)
        with self.get(API_URL, params=params) as response:
            try:
                return valid_items(response.json())
            except ValueError as exc:
                raise RecoveryError("카카오 목록 응답을 읽지 못했습니다.") from exc

    def fill_room_names(self, kind: str, records: list[dict]) -> None:
        missing = [item for item in records if not item.get("chatName")
                   and isinstance(item.get("hashedChatId"), str) and item["hashedChatId"]]
        if not missing:
            return
        if kind not in self.rooms:
            names = self.rooms[kind] = {}
            try:
                with self.get("https://drawer-api.kakao.com/chat/list", params={"verticalType": kind}) as response:
                    data = response.json()
                rooms = data.get("items") if isinstance(data, dict) else None
                for room in rooms if isinstance(rooms, list) else []:
                    if not isinstance(room, dict) or room.get("chatType") == "LeaveChat":
                        continue
                    key, title = room.get("hashedChatId"), room.get("title")
                    if isinstance(key, str) and isinstance(title, str) and title.strip():
                        names[key] = title.strip()
            except (PauseRecovery, Interrupted):
                raise
            except (RecoveryError, ValueError):
                return
        for item in missing:
            title = self.rooms[kind].get(item["hashedChatId"])
            if title:
                item["chatName"] = title

    def item_detail(self, kind: str, file_id: str) -> dict:
        if not file_id or file_id in (".", ".."):
            raise RecoveryError("개별 파일 정보를 확인하지 못했습니다.")
        with self.get(V2_MEDIA + "/" + quote(file_id, safe="")) as response:
            try:
                data = response.json()
            except ValueError as exc:
                raise RecoveryError("개별 파일 정보를 읽지 못했습니다.") from exc
        if (not isinstance(data, dict) or data.get("id") is None or str(data["id"]) != file_id
                or data.get("verticalType", kind) != kind):
            raise RecoveryError("개별 파일 정보가 목록의 항목과 일치하지 않습니다.")
        return data


def scan_scope(client: CloudClient, store: Store, kind: str, joined: bool,
               run_id: str, emit, stop: threading.Event) -> None:
    view = f"{kind}:joined={'true' if joined else 'false'}"
    seen_ids: set[str] = set()
    seen_offsets: set[str] = set()
    offset = None
    reported_total = None
    skipped = 0
    try:
        while True:
            if stop.is_set():
                raise Interrupted("사용자가 중단했습니다.")
            items, total, more = client.list_page(kind, joined, offset)
            # A final empty page can report zero. Keep the earlier evidence of a gap.
            if total is not None:
                reported_total = max(reported_total or 0, total)
            if not items:
                if more:
                    raise RecoveryError("다음 페이지가 있다는 응답과 빈 목록이 동시에 왔습니다.")
                break
            records = []
            ids = []
            for item in items:
                try:
                    ids.append(item_key(item))
                    records.append(item)
                except RecoveryError:
                    skipped += 1
            if ids and not any(k not in seen_ids for k in ids):
                raise RecoveryError("같은 목록이 반복돼 이후 항목을 확인하지 못했습니다.")
            seen_ids.update(ids)
            if any(item.get("hashedChatId") and not item.get("chatName") for item in records):
                client.fill_room_names(kind, records)
            store.record_page(kind, view, records, run_id)
            label = "사진·동영상" if kind == "MEDIA" else "전송 파일"
            emit("scan", f"{label} 목록 확인 중 · 현재 목록 {len(seen_ids):,}개", None)
            next_offset = str(items[-1].get("drawerId") or "")
            if more is False:
                break
            if not next_offset or next_offset in seen_offsets or next_offset == offset:
                raise RecoveryError("다음 페이지 위치가 없거나 반복됩니다.")
            seen_offsets.add(next_offset)
            offset = next_offset
            # Without hasMore, continue until an empty page; the server might cap page size.
        state = "complete"
        if reported_total is not None and reported_total > len(seen_ids):
            state = "count_gap"  # May include inaccessible items; never silently call it complete.
        error = ""
        if skipped:
            state = "incomplete"
            error = f"파일을 식별할 수 없는 항목 {skipped:,}개"
        store.record_scope(view, run_id, state, len(seen_ids), reported_total, error)
    except (Interrupted, PauseRecovery):
        store.record_scope(view, run_id, "interrupted", len(seen_ids), reported_total)
        raise
    except LoginExpired as exc:
        if not joined or kind == "FILE":
            # Some accounts may not expose this view. Preserve other scopes.
            store.record_scope(view, run_id, "incomplete", len(seen_ids), reported_total, str(exc))
            emit("warning", "일부 목록에 접근할 수 없습니다. 확인 가능한 항목부터 계속합니다.", None)
            return
        store.record_scope(view, run_id, "login_required", len(seen_ids), reported_total)
        raise
    except RecoveryError as exc:
        store.record_scope(view, run_id, "incomplete", len(seen_ids), reported_total, str(exc))
        emit("warning", f"일부 목록을 읽지 못했습니다. {exc}", None)


def room_label(item: dict) -> str:
    name = item.get("chatName")
    if isinstance(name, str) and name.strip():
        return name.strip()
    room = item.get("hashedChatId")
    return "대화방-" + hashlib.sha256(str(room).encode()).hexdigest()[:10] if room else ""


def source_name(item: dict) -> str:
    return str(item.get("originalFilename") or item.get("originalFileName") or item.get("fileName") or item.get("name") or "")


def classify_target(root: Path, kind: str, file_id: str, item: dict) -> Path:
    original = source_name(item)
    extension = Path(original).suffix.lower()
    if not extension:
        extension = "." + str(item.get("extension") or "bin").lstrip(".").lower()
    if len(extension) > 12 or not re.fullmatch(r"\.[a-z0-9]+", extension):
        extension = ".bin"
    name_stem = safe_name(Path(original).stem if original else "kakao", 95)
    safe_id = safe_name(file_id, 48)
    if kind == "FILE":
        folder = "sent_as_files"
    elif extension in VIDEO_EXT or str(item.get("contentType", "")).upper().startswith("VIDEO"):
        folder = "videos"
    else:
        folder = "photos"
    if safe_id != file_id or len(safe_id.encode()) > 60:
        safe_id = hashlib.sha256(file_id.encode()).hexdigest()[:24]
    stamp = display_kakao_time(item)
    labels = [stamp[:10], safe_name(room_label(item), 40) if room_label(item) else "", name_stem]
    name_stem = "_".join(label for label in labels if label)
    name_stem = name_stem.encode()[:135].decode("utf-8", "ignore")
    return root / folder / f"{name_stem}__{kind}_{safe_id}{extension}"


def rename_exclusive(part: Path, dest: Path) -> bool:
    """Move complete bytes without replacing an existing name, when supported."""
    if os.name == "nt":
        os.rename(part, dest)  # Windows fails if dest exists.
        return True
    if sys.platform != "darwin":
        return False
    import ctypes
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renamex_np", None)
    if rename is None:
        return False
    if rename(os.fsencode(part), os.fsencode(dest), 0x4) == 0:  # Darwin RENAME_EXCL
        return True
    code = ctypes.get_errno()
    if code in (errno.ENOTSUP, errno.ENOSYS, errno.EINVAL):
        return False
    raise OSError(code, os.strerror(code), dest)


def publish_file(part: Path, dest: Path, size: int, digest: str, before_publish=None) -> Path:
    """Claim the name exclusively, including on case-insensitive volumes."""
    candidate = dest
    index = 1
    while True:
        if before_publish:
            before_publish(candidate)
        try:
            # Publish complete bytes in one operation where hard links are supported.
            # Removable volumes such as exFAT need the exclusive reservation below.
            try:
                os.link(part, candidate)
                return candidate
            except OSError as exc:
                if exc.errno not in (errno.EPERM, errno.EACCES, errno.ENOSYS, errno.ENOTSUP,
                                     errno.EINVAL, errno.EXDEV):
                    raise
            if rename_exclusive(part, candidate):
                return candidate
            candidate.touch(exist_ok=False)
        except FileExistsError:
            if saved_file_matches(str(candidate), size, digest):
                part.unlink()
                return candidate
            index += 1
            candidate = dest.with_name(f"{dest.stem}__{index}{dest.suffix}")
            continue
        try:
            os.replace(part, candidate)
        except OSError:
            candidate.unlink()
            raise
        return candidate


IMAGE_SUFFIX = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
                "image/webp": ".webp", "image/bmp": ".bmp", "image/tiff": ".tif",
                "image/heif": ".heic", "image/avif": ".avif"}
VIDEO_SUFFIX = {"video/mp4-or-mov": ".mp4", "video/x-msvideo": ".avi", "video/webm-or-mkv": ".mkv"}


def receive_file(client: CloudClient, root: Path, kind: str, file_id: str, item: dict,
                 url: str, stop: threading.Event, preview: bool, store: Store | None = None) -> Result:
    dest = classify_target(root, kind, file_id, item)
    if preview:
        dest = root / "previews" / dest.name
    dest.parent.mkdir(parents=True, exist_ok=True)
    with ExitStack() as cleanup:
        return receive_checked(client, root, kind, file_id, item, url, stop, preview, dest, cleanup, store)


def download_chunks(response):
    # Requests also reports a mid-body read timeout as ConnectionError. Count
    # that as a body failure so a large transfer is restarted at most once.
    try:
        yield from response.iter_content(chunk_size=256 * 1024)
    except requests.exceptions.SSLError:
        raise
    except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ContentDecodingError) as exc:
        raise IncompleteTransfer("파일을 끝까지 받지 못했습니다.") from exc


def check_server_digest(header: str, digest: bytes) -> bool:
    # RFC 9530. Only interpret unambiguous byte-sequence dictionaries. A CDN
    # ETag may be an opaque version identifier, so never treat it as a hash.
    if not header:
        return False
    fields = {}
    for member in header.split(","):
        match = re.fullmatch(r"([a-z][a-z0-9_-]*)=:([A-Za-z0-9+/]*={0,2}):", member.strip())
        if not match or match[1] in fields:
            return False
        fields[match[1]] = match[2]
    expected = fields.get("sha-256")
    if not expected:
        return False
    if expected != base64.b64encode(digest).decode("ascii"):
        raise IncompleteTransfer("받은 내용이 서버의 검사값(SHA-256)과 다릅니다.")
    return True


def receive_checked(client, root, kind, file_id, item, url, stop, preview, dest, cleanup, store):
    sha = hashlib.sha256()
    size = 0
    prefix = b""
    with client.get(url, stream=True) as response:
        if response.status_code != 200 or "Content-Range" in response.headers:
            raise RecoveryError(f"전체 파일 응답을 받지 못했습니다(HTTP {response.status_code}).")
        mime = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        text_file = (kind == "FILE" and not preview and str(item.get("size", "")).isdecimal()
                     and (mime, dest.suffix) in {("text/plain", ".txt"), ("text/html", ".html"),
                                                  ("application/json", ".json"), ("text/json", ".json")})
        if not text_file and mime in {"text/html", "application/json", "text/plain", "text/json"}:
            raise RecoveryError(f"미디어 대신 {mime} 응답이 왔습니다.")
        with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=dest.stem + "_",
                                         suffix=".part", delete=False) as output:
            part = Path(output.name)
            cleanup.callback(part.unlink, missing_ok=True)
            if store:
                store.begin_transfer(part)
            for chunk in download_chunks(response):
                if stop.is_set():
                    raise Interrupted("중단됨")
                if chunk:
                    if len(prefix) < 256:
                        prefix += chunk[:256 - len(prefix)]
                    output.write(chunk)
                    sha.update(chunk)
                    size += len(chunk)
            output.flush()
            os.fsync(output.fileno())
        if not size:
            raise IncompleteTransfer("빈 다운로드 응답")
        if part.stat().st_size != size:
            raise PauseRecovery("디스크에 기록된 크기가 다릅니다. 저장 장치와 여유 공간을 확인하세요.")
        expected = response.headers.get("Content-Length", "")
        coding = response.headers.get("Content-Encoding", "identity").strip().lower()
        identity = coding in ("identity", "")
        if not identity and coding not in ("gzip", "x-gzip", "deflate"):
            raise RecoveryError("응답의 압축 방식을 확인할 수 없습니다. 웹에서 직접 저장하세요.")
        if expected and not expected.isdecimal():
            raise RecoveryError("서버가 알린 전송 크기를 읽을 수 없습니다.")
        length = int(expected) if expected.isdecimal() and identity else None
        if length is not None and length != size:
            raise IncompleteTransfer("받은 크기가 서버에서 알린 전송 크기와 다릅니다.")
        if identity and check_server_digest(response.headers.get("Content-Digest", ""), sha.digest()):
            # Matching bytes also establish the size for a chunked response.
            length = size

    detected = media_signature(prefix)
    if text_file and size != int(item["size"]):
        raise RecoveryError("서버의 텍스트 응답이 전송 파일 정보와 다릅니다.")
    if not text_file and not detected and prefix.lstrip().lower().startswith((b"<!doctype html", b"<html", b'{"error')):
        raise RecoveryError("파일 대신 오류 페이지가 왔습니다.")
    # A video may return a still image. Preserve it as a poster.
    expected_video = kind == "MEDIA" and dest.parent.name == "videos"
    preview = preview or (expected_video and detected.startswith("image/"))
    if preview:
        if detected not in IMAGE_SUFFIX:
            raise RecoveryError("미리보기 주소에서 사진을 받지 못했습니다.")
        if check_content(part, kind, detected, dest.suffix):
            raise RecoveryError("미리보기 사진을 열지 못했습니다.")
        dest = (root / "previews" / dest.name).with_suffix(IMAGE_SUFFIX[detected])
        dest.parent.mkdir(parents=True, exist_ok=True)
        status, problem = "preview", "미리보기만 저장했습니다."
    else:
        problem = (check_content(part, kind, detected, dest.suffix)
                   or size_problem(item, size, length, detected))
        if kind == "MEDIA" and detected.startswith("video/"):
            dest = root / "videos" / dest.name
            if detected in VIDEO_SUFFIX and dest.suffix in IMAGE_EXT | VIDEO_EXT | {".bin"}:
                aliases = {"video/mp4-or-mov": (".mov", ".m4v", ".3gp"),
                           "video/webm-or-mkv": (".webm",)}
                if dest.suffix not in aliases.get(detected, ()):
                    dest = dest.with_suffix(VIDEO_SUFFIX[detected])
            dest.parent.mkdir(parents=True, exist_ok=True)
        if kind == "MEDIA" and detected in IMAGE_SUFFIX:
            aliases = {"image/jpeg": (".jpeg", ".jpe"), "image/tiff": (".tiff",),
                       "image/heif": (".heif", ".hif")}
            if dest.suffix not in aliases.get(detected, ()):
                dest = dest.with_suffix(IMAGE_SUFFIX[detected])
        elif (dest.suffix == ".bin"
              or (kind == "FILE" and dest.suffix in VIDEO_EXT and detected in IMAGE_SUFFIX)
              or (kind == "FILE" and dest.suffix in IMAGE_EXT and detected in VIDEO_SUFFIX)):
            suffix = IMAGE_SUFFIX.get(detected) or VIDEO_SUFFIX.get(detected)
            if suffix:
                dest = dest.with_suffix(suffix)
        status = "review" if problem else "done"
        if problem:
            dest = root / "needs_review" / dest.name
            dest.parent.mkdir(parents=True, exist_ok=True)
    digest = sha.hexdigest()
    capture = capture_time(part, detected)
    stamp = display_kakao_time(item)
    date = capture or (datetime.fromisoformat(stamp) if stamp else None)
    if date:
        try:
            os.utime(part, (time.time(), date.timestamp()))
        except (OSError, ValueError, OverflowError):
            pass
    if stop.is_set():
        raise Interrupted("중단됨")
    result = Result(kind, file_id, status, str(dest), size, digest, detected, problem,
                    transfer_size=length, capture=capture.isoformat() if capture else "")
    if store:
        store.publish(part, result, metadata=item, cleanup=cleanup)
    else:
        result.path = str(publish_file(part, dest, size, digest))
    return result


def download_item(client: CloudClient, root: Path, kind: str, file_id: str, item: dict,
                  stop: threading.Event, previous: Result | None = None, save_partial=None, saved_preview=None,
                  store: Store | None = None) -> Result:
    """Try the listed files, refresh one item on failure, then save its preview."""
    tried = set()
    previews = []
    problem = ""
    service_failure = False
    transfer_problem = ""
    review = previous if previous and previous.status == "review" else None
    poster = previous if previous and previous.status == "preview" else saved_preview

    def receive(url, preview=False):
        nonlocal problem, service_failure, transfer_problem
        try:
            result = with_retries(
                lambda: receive_file(client, root, kind, file_id, item, url, stop, preview, store),
                stop, RETRY_DELAYS[:2],
            )
            service_failure = False
            return result
        except (PauseRecovery, Interrupted, LoginExpired):
            raise
        except RecoveryError as exc:
            service_failure |= service_failure_for(exc)
            if not preview and isinstance(exc, IncompleteTransfer):
                transfer_problem = str(exc)
            problem = str(exc)
            return None

    try:
        for refresh in (False, True):
            if stop.is_set():
                raise Interrupted("중단됨")
            source = item
            if refresh:
                if not item.get("id"):
                    break
                try:
                    source = client.item_detail(kind, file_id)
                    if listed_size(source) and not listed_size(item):
                        item["size"] = source["size"]
                    item.update({k: source[k] for k in DESCRIPTIVE_FIELDS if source.get(k) not in (None, "")})
                except (PauseRecovery, Interrupted):
                    raise
                except RecoveryError as exc:
                    service_failure |= service_failure_for(exc)
                    if not tried and not previews:
                        problem = str(exc)
                    # If the detail view is unavailable the listed preview may still open.
                    break
            thumb = source.get("thumbnailUrl")
            if kind == "MEDIA" and isinstance(thumb, str) and allowed_download_host(thumb) and thumb not in previews:
                previews.insert(0, thumb)
            if any(source.get(flag) is True for flag in ("dimmed", "expired", "isExpired")):
                problem = "보관함에서 다운로드할 수 없는 상태로 표시했습니다."
                continue
            fields = ("urlHq", "urlNormal", "url") if kind == "MEDIA" else ("url",)
            for field in fields:
                url = source.get(field)
                if not isinstance(url, str) or not allowed_download_host(url) or url in previews:
                    continue
                # The older download link uses ?attach. Preserve signed query strings exactly.
                request_url = url + "?attach" if field == "url" and not refresh and "?" not in url else url
                if request_url in tried:
                    continue
                tried.add(request_url)
                result = receive(request_url)
                if result:
                    if result.status == "done":
                        return result
                    if result.status == "preview":
                        problem = "동영상 대신 정지 사진이 왔습니다."
                        poster = result
                        poster.error = problem
                    else:
                        review = result
                    # A later request may stop the run before download_item returns.
                    if save_partial:
                        save_partial(result, item, review or poster)
        original_problem = transfer_problem or problem
        if not original_problem:
            original_problem = ("보관함에서 미리보기 주소만 확인했습니다." if previews
                                else "이번 목록에서 다운로드 주소를 확인하지 못했습니다.")
        if not poster:
            for url in previews:
                if stop.is_set():
                    raise Interrupted("중단됨")
                poster = receive(url, preview=True)
                if poster:
                    if save_partial and review:
                        save_partial(poster, item, review)
                    break
        if poster and not review:
            poster.error = original_problem
        saved = review or poster
        if saved:
            saved.service_failure = service_failure
            return saved
        if previews and problem and problem != original_problem:
            original_problem += f" 미리보기도 받지 못했습니다. {problem}"
        return Result(kind, file_id, "failed", error=original_problem,
                      service_failure=service_failure)
    except Interrupted:
        return review or poster or Result(kind, file_id, "pending")
    except PauseRecovery:
        stop.set()
        raise
    except OSError as exc:
        if exc.errno in (errno.ENOTDIR, errno.EEXIST):
            stop.set()
            raise PauseRecovery("저장할 폴더와 같은 이름의 파일이 있습니다. 저장 폴더에서 해당 파일을 다른 곳에 보관한 뒤 이어받으세요.") from exc
        if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1), errno.EACCES, errno.EPERM, errno.EROFS):
            stop.set()
            raise PauseRecovery("저장 폴더의 여유 공간과 쓰기 권한을 확인한 뒤 이어받으세요.") from exc
        return review or poster or Result(kind, file_id, "failed", error=f"파일 저장 오류 ({type(exc).__name__})")


def choose_sample(targets: list[tuple[str, str, dict]], limit: int) -> list[tuple[str, str, dict]]:
    """Prefer a few old/new photos, videos and sent files in the small test."""
    if len(targets) <= limit:
        return targets

    def stamp(target):
        try:
            return float(target[2].get("createdAt") or 0)
        except (TypeError, ValueError):
            return 0.0

    media = [t for t in targets if t[0] == "MEDIA"]
    videos = [t for t in media if (
        str(t[2].get("contentType") or "").upper().startswith("VIDEO")
        or str(t[2].get("extension") or "").lower().lstrip(".") in {"mp4", "mov", "m4v", "3gp", "webm"}
    )]
    sent_files = [t for t in targets if t[0] == "FILE"]
    selected = []
    selected_ids = set()

    def add(item):
        if item is not None and len(selected) < limit and (item[0], item[1]) not in selected_ids:
            selected.append(item)
            selected_ids.add((item[0], item[1]))

    for group in (media, videos, sent_files):
        if group:
            add(min(group, key=stamp))
            add(max(group, key=stamp))
    for i in range(limit * 3):
        if len(selected) >= limit:
            break
        index = round(i * (len(targets) - 1) / max(1, limit * 3 - 1))
        add(targets[index])
    for item in targets:
        if len(selected) >= limit:
            break
        add(item)
    return selected


def execute(root: Path, expected_count: int | None, cookies: list[dict], user_agent: str,
            stop: threading.Event, emit, cookie_provider=None, sample_limit: int | None = None) -> dict:
    """Scan all known views first, then download; returns an honest coverage report."""
    root = root.expanduser().resolve()
    with report_writer(root / "_recovery") as marker:
        try:
            return collect(root, expected_count, cookies, user_agent, stop, emit, cookie_provider, sample_limit, marker)
        except sqlite3.DatabaseError as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xff
            if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                raise RecoveryError("저장 기록이 손상되어 기존 파일을 대조할 수 없습니다. 받은 파일은 그대로 "
                                    "두세요. 다시 받으려면 다른 저장 폴더를 선택하세요.") from exc
            raise RecoveryError("저장 기록을 읽거나 쓰지 못했습니다. 저장 장치 연결과 여유 공간, "
                                "폴더 권한을 확인한 뒤 같은 폴더에서 다시 시도하세요.") from exc


def collect(root, expected_count, cookies, user_agent, stop, emit, cookie_provider, sample_limit, marker):
    # A short unique run token avoids conflating the current scan with old results.
    run_id = uuid.uuid4().hex
    store = Store(root)
    sample_keys = []
    interrupted = True
    reason = ""
    interruption = None
    checked = False
    already_saved = 0
    client = CloudClient(cookies, user_agent, stop)
    try:
        store.resume_transfer(stop)
        for kind in ("MEDIA", "FILE"):
            for joined in (True, False):
                if cookie_provider:
                    client.update_cookies(cookie_provider())
                scan_scope(client, store, kind, joined, run_id, emit, stop)
        targets = store.pending(run_id, stop, emit)
        if stop.is_set():
            raise Interrupted("파일 확인을 중단했습니다.")
        checked = True
        inventory = store.summary(run_id)
        already_saved = inventory["statuses"].get("done", 0)
        emit("inventory", inventory, None)
        if sample_limit:
            targets = choose_sample(targets, max(1, sample_limit))
            sample_keys = [(kind, fid) for kind, fid, _ in targets]
        estimated_bytes = 0
        estimated_items = 0
        for _, _, item in targets:
            size = listed_size(item)
            if size:
                estimated_bytes += size
                estimated_items += 1
        if estimated_items:
            free_gib = shutil.disk_usage(root).free / 1024 ** 3
            estimated_gib = estimated_bytes / 1024 ** 3
            emit("scan", f"예상 자료 약 {estimated_gib:.1f}GB({estimated_items:,}개 기준) · 남은 공간 {free_gib:.1f}GB. 실제 크기는 다를 수 있습니다.", None)
        if sample_limit:
            emit("download", f"시험용 {len(targets):,}개만 가져옵니다. 확인 후 전체를 진행하세요.", (0, len(targets)))
        else:
            emit("download", f"저장할 항목 {len(targets):,}개 확인 · 다운로드 시작", (0, len(targets)))
        counts = Counter()
        consecutive_errors = 0
        for index, (kind, file_id, item) in enumerate(targets):
            if stop.is_set():
                raise Interrupted("사용자가 중단했습니다.")
            if index % 36 == 0:
                if shutil.disk_usage(root).free < 750 * 1024 * 1024:
                    raise RecoveryError("저장 공간이 750MB 미만입니다. 공간을 확보한 뒤 이어받으세요.")
                if cookie_provider:
                    client.update_cookies(cookie_provider())
            previous, preview = store.alternatives.get((kind, file_id), (None, None))
            result = download_item(client, root, kind, file_id, item, stop, previous, save_partial=store.save_partial,
                                   saved_preview=preview, store=store)
            if result.status != "pending":
                store.save_result(result, item)
            if stop.is_set():
                raise Interrupted("사용자가 중단했습니다.")
            done = index + 1
            counts[result.status] += 1
            emit("download", f"이번 작업  ·  저장 {counts['done']:,}개  ·  미리보기 {counts['preview']:,}개  ·  "
                 f"확인 필요 {counts['review']:,}개  ·  실패 {counts['failed']:,}개", (done, len(targets)))
            # An expired attachment is common. Only repeated connection or service errors warrant a pause.
            if result.service_failure:
                consecutive_errors += 1
                if consecutive_errors >= 6:
                    raise RecoveryError("전송 오류가 반복돼 중단했습니다. 결과표의 ‘오류’와 인터넷 연결을 확인한 뒤 같은 폴더에서 이어받으세요.")
            else:
                consecutive_errors = 0
        interrupted = False
    except RecoveryError as exc:
        interruption = exc
        reason = ("중단한 작업은 같은 폴더에서 ‘전체 가져오기’를 눌러 이어받으세요."
                  if isinstance(exc, Interrupted) else str(exc))
        raise
    finally:
        try:
            summary = store.export(run_id, expected_count, sample_limit, sample_keys,
                                   interrupted=interrupted, checked=checked, already_saved=already_saved, reason=reason)
            marker.truncate(0)
            if interruption is not None:
                interruption.report = summary
        finally:
            store.close()
    return summary
