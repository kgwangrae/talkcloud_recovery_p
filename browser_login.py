"""Open an isolated, visible browser profile and let the account owner log in.

No passwords, session tokens or cookies are written to application logs. The browser
profile is stored outside the Git repository and must be treated as sensitive.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

from recovery import CloudClient, Interrupted, PauseRecovery, RecoveryError

HOME = "https://talkcloud.kakao.com/home"


def profile_dir() -> Path:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "TalkCloudRecovery" / "browser_profile"


class BrowserLogin:
    def __init__(self, stop: threading.Event, emit):
        self.stop = stop
        self.emit = emit
        self.context = None
        self.playwright = None
        self.user_agent = ""

    def __enter__(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RecoveryError("Playwright가 설치되어 있지 않습니다. 실행 안내를 확인하세요.") from exc
        self.playwright = sync_playwright().start()
        directory = profile_dir()
        directory.parent.mkdir(parents=True, exist_ok=True)
        last_error = ""
        # Use a browser already installed on the computer; Playwright Chromium
        # is a fallback for Macs where Safari is the only regular browser.
        for channel in ("chrome", "msedge", None):
            try:
                opts = {"channel": channel} if channel else {}
                self.context = self.playwright.chromium.launch_persistent_context(
                    str(directory), headless=False, chromium_sandbox=True, accept_downloads=False, **opts
                )
                break
            except Exception as exc:
                last_error = str(exc).splitlines()[0]
        if not self.context:
            self.playwright.stop()
            self.playwright = None
            raise RecoveryError(
                "로그인 브라우저를 열 수 없습니다. Chrome을 설치하거나 "
                "'python -m playwright install chromium' 실행 후 다시 시도하세요. "
                + last_error[:180]
            )
        page = self.context.pages[0] if self.context.pages else self.context.new_page()
        self.page = page
        try:
            page.goto(HOME, wait_until="domcontentloaded", timeout=45_000)
        except Exception:
            self.emit("warning", "페이지가 완전히 열리지 않았습니다. 브라우저에서 직접 로그인해 주세요.", None)
        try:
            self.user_agent = str(page.evaluate("navigator.userAgent"))
        except Exception:
            if sys.platform == "darwin":
                self.user_agent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36"
            else:
                self.user_agent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
        return self

    def __exit__(self, *args):
        if self.context:
            try:
                self.context.close()
            except Exception:
                pass
        if self.playwright:
            self.playwright.stop()

    def cookies(self) -> list[dict]:
        try:
            return self.context.cookies()
        except Exception as exc:
            raise RecoveryError("로그인 브라우저가 닫혔습니다. 다시 실행해 주세요.") from exc

    def wait_for_login(self) -> tuple[list[dict], str]:
        self.emit("login", "열린 브라우저에서 저장할 계정으로 로그인해 주세요.", None)
        last_problem = ""
        first_failed_probe = None
        while not self.stop.is_set():
            cookies = self.cookies()
            if any("kakao.com" in c.get("domain", "") for c in cookies):
                probe = CloudClient(cookies, self.user_agent, self.stop)
                try:
                    items, total, more = probe.list_page("MEDIA", True)
                    # A valid empty list can still be an authenticated account.
                    if isinstance(items, list):
                        self.emit("login", "로그인 확인. 보관된 파일 목록을 조사합니다.", None)
                        return cookies, self.user_agent
                except (Interrupted, PauseRecovery):
                    raise
                except RecoveryError as exc:
                    problem = str(exc)
                    url = ""
                    try:
                        url = self.page.url
                    except Exception:
                        pass
                    if url.startswith("https://talkcloud.kakao.com/"):
                        first_failed_probe = first_failed_probe or time.monotonic()
                        if time.monotonic() - first_failed_probe > 45:
                            raise RecoveryError("웹 로그인 뒤에도 목록 API 확인에 실패했습니다. 카카오 웹 요청 방식이 변경됐을 수 있습니다: " + problem)
                    else:
                        first_failed_probe = None
                    if problem != last_problem:
                        self.emit("login", "로그인 확인 중입니다. 브라우저에서 로그인 완료 여부를 확인하세요.", None)
                        last_problem = problem
            # The synchronous Playwright API must continue processing browser events.
            try:
                self.page.wait_for_timeout(2000)
            except Exception as exc:
                raise RecoveryError("브라우저 창이 닫혔거나 연결이 끊어졌습니다.") from exc
        raise Interrupted("사용자가 작업을 중단했습니다.")
