"""Minimal desktop UI: account-owner login and resumable downloads."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from browser_login import BrowserLogin, profile_dir
from desktop import prevent_idle_sleep, save_folder
from recovery import Interrupted, RecoveryError, REPORT_STATE, execute


TITLE = "톡클라우드 사진·동영상 가져오기"


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title(TITLE)
        root.geometry("800x570")
        root.minsize(660, 540)
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.thread = None
        self.running = False
        self.displayed_report = None

        root.configure(background="#ffffff")
        style = ttk.Style(root)
        style.theme_use("clam")
        mac = sys.platform == "darwin"
        face = "Apple SD Gothic Neo" if mac else "Malgun Gothic"
        size = 16 if mac else 12
        font = (face, size)
        ink, muted, line, yellow = "#191919", "#595959", "#e5e5e5", "#fee500"
        style.configure("TFrame", background="white")
        style.configure("TLabel", background="white", foreground=ink, font=font)
        style.configure("Sub.TLabel", foreground=muted, font=(face, size - 1))
        style.configure("Title.TLabel", font=(face, 24 if mac else 18, "bold"))
        style.configure("Strong.TLabel", font=(face, size, "bold"))
        style.configure("TEntry", padding=(10, 9), bordercolor=line, lightcolor="white", darkcolor="white")
        style.map("TEntry", foreground=[("disabled", muted)], fieldbackground=[("disabled", "#fafafa")],
                  bordercolor=[("focus", ink)])
        style.configure("TButton", font=font, width=0, padding=(16, 9), relief="flat", borderwidth=1)
        for name, base, hover, pressed, disabled in (
            ("TButton", "#f3f3f3", "#eaeaea", "#dedede", "#f7f7f7"),
            ("Primary.TButton", yellow, "#f5db00", "#ebce00", "#f3f3f3"),
        ):
            colors = [("disabled", disabled), ("pressed", pressed), ("active", hover), ("!disabled", base)]
            style.map(name, background=colors, lightcolor=colors, darkcolor=colors, bordercolor=colors,
                      foreground=[("disabled", "#767676"), ("!disabled", ink)])
        style.configure("Primary.TButton", font=(face, size, "bold"))
        style.configure("Horizontal.TProgressbar", background=yellow, lightcolor=yellow, darkcolor=yellow,
                        bordercolor="#f1f1f1", troughcolor="#f1f1f1", thickness=10, borderwidth=0)

        frame = ttk.Frame(root, padding=(30, 24))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=TITLE, style="Title.TLabel").pack(anchor="w")
        ttk.Label(frame, text="채팅방에서 주고받은 사진·동영상과 파일을 컴퓨터에 저장해요.",
                  style="Sub.TLabel", wraplength=600).pack(anchor="w", pady=(6, 22))

        ttk.Label(frame, text="저장 폴더", style="Strong.TLabel").pack(anchor="w")
        folder_row = ttk.Frame(frame)
        folder_row.pack(fill="x", pady=(6, 12))
        self.folder_preference = profile_dir().parent / "save_folder.txt"
        try:
            self.last_folder = self.folder_preference.read_text(encoding="utf-8").strip()
        except OSError:
            self.last_folder = ""
        self.folder = tk.StringVar(value=str(save_folder(self.last_folder)))
        self.folder_entry = ttk.Entry(folder_row, textvariable=self.folder, font=font)
        self.folder_entry.pack(side="left", fill="x", expand=True)
        self.folder_btn = ttk.Button(folder_row, text="변경", command=self.pick_folder)
        self.folder_btn.pack(side="left", padx=(8, 0))

        action_row = ttk.Frame(frame)
        action_row.pack(fill="x", pady=(6, 16))
        self.start_btn = ttk.Button(action_row, text="전체 가져오기", style="Primary.TButton", command=self.start)
        self.start_btn.pack(side="left", fill="x", expand=True)
        self.sample_btn = ttk.Button(action_row, text="10개만 먼저 받기", command=lambda: self.start(sample_limit=10))
        self.sample_btn.pack(side="left", fill="y", padx=(10, 0))

        heading = ttk.Frame(frame)
        heading.pack(fill="x", pady=(8, 0))
        self.status = tk.StringVar(value="가져오기 전")
        self.counter = tk.StringVar()
        ttk.Label(heading, textvariable=self.status, style="Strong.TLabel").pack(side="left")
        ttk.Label(heading, textvariable=self.counter, style="Strong.TLabel").pack(side="right")
        self.progress = ttk.Progressbar(frame, mode="determinate")
        self.inventory = tk.StringVar()
        self.inventory_label = ttk.Label(frame, textvariable=self.inventory, style="Sub.TLabel", wraplength=600)
        self.inventory_label.pack(anchor="w", pady=(4, 5))
        self.detail = tk.StringVar(value="가져오기를 누르면 카카오 웹이 열려요. 전에 받던 자료는 같은 폴더에서 이어받으세요.")
        self.hint = tk.StringVar()
        buttons = ttk.Frame(frame)
        buttons.pack(side="bottom", fill="x", pady=(14, 0))
        self.open_folder_btn = ttk.Button(buttons, text="저장 폴더 열기", command=self.open_folder)
        self.open_folder_btn.pack(side="left")
        self.results_btn = ttk.Button(buttons, text="지난 결과 보기", command=self.open_summary)
        self.results_btn.pack(side="left", padx=10)
        self.stop_btn = ttk.Button(buttons, text="중단", command=self.request_stop, state="disabled")
        for value, label_style in ((self.detail, "TLabel"), (self.hint, "Sub.TLabel")):
            label = ttk.Label(frame, textvariable=value, style=label_style, wraplength=700, justify="left")
            label.pack(anchor="w", fill="x", pady=(0, 8))
            label.bind("<Configure>", lambda event: event.widget.configure(wraplength=max(1, event.width - 4)))

        self.folder.trace_add("write", self.folder_changed)
        root.after(120, self.drain)
        root.protocol("WM_DELETE_WINDOW", self.close)

    def folder_changed(self, *_):
        # Counts and completion messages belong to the previously selected archive.
        if not self.running:
            self.displayed_report = None
            self.status.set("저장 폴더 선택")
            self.inventory.set("")
            self.counter.set("")
            self.progress.pack_forget()
            self.detail.set("전에 받던 자료는 같은 폴더에서 이어받을 수 있어요.")
            self.hint.set("")
            self.start_btn.configure(style="Primary.TButton")
            self.open_folder_btn.configure(style="TButton")
            self.results_btn.configure(text="지난 결과 보기", style="TButton")

    def pick_folder(self):
        folder = filedialog.askdirectory(title="저장 폴더 선택")
        if folder:
            self.folder.set(folder)

    def open_folder(self):
        path = Path(self.folder.get()).expanduser()
        if not self.folder.get().strip() or not path.is_dir():
            messagebox.showinfo("저장 폴더", "저장 폴더를 찾을 수 없습니다. 선택한 위치를 확인해 주세요.")
            return
        self.open_path(path, "저장 폴더")

    @staticmethod
    def open_path(path, title):
        try:
            if sys.platform == "win32":
                os.startfile(str(path))
            elif sys.platform == "darwin":
                subprocess.run(["open", str(path)], check=True)
            else:
                subprocess.Popen(["xdg-open", str(path)])
        except (OSError, subprocess.CalledProcessError):
            messagebox.showerror(title, f"아래 위치를 직접 열어 주세요.\n{path}")

    @staticmethod
    def inventory_text(report, *, include_existing=True):
        message = f"이번 목록  ·  사진·동영상 {report['media_items']:,}개  ·  전송 파일 {report['file_items']:,}개"
        if include_existing:
            saved = report.get("already_saved", report.get("statuses", {}).get("done", 0))
            message += f"  ·  이미 저장한 파일 {saved:,}개"
        return message

    @staticmethod
    def result_counts(report):
        counts = report.get("sample_statuses", report.get("statuses", {}))
        if "sample_statuses" in report and not counts:
            if report.get("already_saved") and not report.get("interrupted"):
                return "이번 목록의 파일은 이미 모두 저장되어 있습니다."
            return "이번에 시험한 파일이 없습니다."
        saved = f"저장 {counts.get('done', 0):,}개"
        if "sample_statuses" not in report and report.get("already_saved"):
            saved += f" (기존 {report['already_saved']:,}개 포함)"
        parts = [saved]
        for key, label in (("preview", "미리보기"), ("review", "확인 필요"), ("failed", "실패"), ("pending", "미완료")):
            if counts.get(key):
                parts.append(f"{label} {counts[key]:,}개")
        return " · ".join(parts)

    @classmethod
    def result_message(cls, report, *, compact=False):
        lines = [cls.result_counts(report)]
        if report.get("interrupted"):
            if report.get("checked") is False:
                lines = ["기존 파일 대조를 마치기 전에 중단되어 저장 수를 집계하지 않았습니다."]
            lines.append(report.get("reason") or "작업이 중단됐습니다. 같은 폴더에서 ‘전체 가져오기’로 이어받으세요.")
            return "\n".join(lines)
        if report.get("scope_issues"):
            groups = {name.split(":")[0] for name in report["scope_issues"]}
            label = "사진·동영상" if groups == {"MEDIA"} else "전송 파일" if groups == {"FILE"} else "보관함"
            lines.append(f"{label} 목록을 모두 확인하지 못했습니다. 카카오 웹의 ‘전체’ 목록과 비교하세요.")
        elif not report.get("statuses"):
            lines = ["이번 목록에 파일이 없습니다. 로그인한 계정과 카카오 웹의 보관함을 확인해 주세요."]
        elif report.get("web_reference_gap"):
            lines.append("웹보다 사진·동영상 수가 적습니다. 웹의 ‘사진/동영상 → 전체’와 비교하세요.")
        if report.get("previous_only"):
            lines.append(f"이번 목록에 없는 {report['previous_only']:,}개는 결과표에 ‘이전 기록’으로 표시했습니다.")
        if not compact:
            tip = cls.result_tip(report)
            if tip:
                lines.append(tip)
        remaining = report.get("outside_sample", 0)
        if "sample_statuses" in report and remaining > 0:
            lines.append(f"시험하지 않은 {remaining:,}개도 받으려면 같은 폴더에서 ‘전체 가져오기’를 누르세요.")
        return "\n".join(lines)

    @staticmethod
    def result_tip(report):
        counts = report.get("sample_statuses", report.get("statuses", {}))
        if report.get("interrupted"):
            return ""
        if counts.get("review") or counts.get("failed"):
            column = "할 일" if report.get("reported_at") else "오류"
            return f"결과표의 ‘{column}’ 열을 확인해 주세요."
        if counts.get("preview"):
            return "미리보기는 previews 폴더에 있어요. 동영상은 정지 사진만 남을 수 있어요."
        return ""

    def show_result(self, report, *, previous=False):
        outcome = report.get("outcome", "needs_review")
        interrupted = report.get("interrupted")
        if interrupted:
            title = "중단된 작업"
        else:
            title = {"sample": "먼저 받은 결과", "collected_checked_scopes": "이번 목록 저장 완료"}.get(outcome, "저장 결과 확인")
        detail = self.result_message(report, compact=True)
        tip = self.result_tip(report)
        inventory = ""
        if "media_items" in report and "file_items" in report and report.get("checked", True):
            inventory = self.inventory_text(report, include_existing="sample_statuses" in report)
        stamp = report.get("reported_at")
        date = stamp.replace("T", " ") if previous and stamp else ""

        self.status.set(title)
        self.counter.set(date)
        self.progress.pack_forget()
        self.inventory.set(inventory)
        self.detail.set(detail)
        self.hint.set(tip)

        # Inspect a failed sample before offering to download the remaining files.
        counts = report.get("sample_statuses", report.get("statuses", {}))
        if not report.get("statuses") and not report.get("previous_only"):
            primary = None
        elif (outcome == "needs_review" or any(counts.get(key) for key in ("review", "failed", "preview"))
              or report.get("scope_issues") or report.get("previous_only") or report.get("web_reference_gap")):
            primary = self.results_btn
        elif outcome == "sample" and report.get("outside_sample", 1):
            primary = self.start_btn
        else:
            primary = self.open_folder_btn
        self.results_btn.configure(text="결과표 열기")
        for button in (self.start_btn, self.open_folder_btn, self.results_btn):
            button.configure(style="Primary.TButton" if button is primary else "TButton")
        self.displayed_report = report
        # Result text wraps to the chosen width. Allow enough height at larger system font sizes.
        self.root.update_idletasks()
        self.root.minsize(660, min(self.root.maxsize()[1], max(540, self.root.winfo_reqheight())))

    def open_summary(self):
        if not self.folder.get().strip():
            messagebox.showinfo("결과 확인", "저장 폴더를 선택해 주세요.")
            return
        path = Path(self.folder.get()).expanduser() / "_recovery" / "summary.json"
        marker = path.with_name(REPORT_STATE)
        try:
            unfinished = marker.exists() and marker.stat().st_size
        except OSError:
            messagebox.showerror("결과 확인", "저장 폴더를 읽을 수 없습니다. 장치 연결과 폴더 권한을 확인하세요.")
            return
        if unfinished:
            messagebox.showwarning("결과 갱신 중 또는 미완료",
                "최근 작업의 결과표와 요약이 아직 함께 저장되지 않았습니다.\n"
                "다른 창에서 작업 중이면 끝날 때까지 기다리세요. 작업이 끝났다면 결과표를 닫고 "
                "같은 폴더에서 ‘전체 가져오기’를 누르세요. 받은 파일은 그대로 두세요.")
            return
        if not path.is_file():
            messagebox.showinfo("안내", "실행 후 결과가 생성됩니다.")
            return
        open_table = self.displayed_report is not None
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(report, dict) or not isinstance(report.get("statuses"), dict):
                raise ValueError
            if report != self.displayed_report:
                self.show_result(report, previous=True)
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            messagebox.showerror("결과 확인", "지난 결과를 읽지 못했습니다. 같은 폴더에서 ‘전체 가져오기’를 누르면 다시 확인합니다.")
            return
        if open_table:
            table = path.with_name("manifest.csv")
            if table.is_file():
                self.open_path(table, "결과표")
            else:
                messagebox.showwarning("결과표", "결과표가 없습니다. 같은 폴더에서 ‘전체 가져오기’를 누르면 다시 만듭니다.")

    def start(self, sample_limit: int | None = None):
        if self.running:
            return
        if not str(self.folder.get()).strip():
            messagebox.showerror("저장 위치", "사진을 저장할 폴더를 선택해 주세요.")
            return
        try:
            folder = save_folder(self.folder.get())
        except (OSError, RuntimeError, ValueError):
            messagebox.showerror("저장 위치", "변경을 눌러 저장 폴더를 선택해 주세요.")
            return
        self.folder.set(str(folder))
        if self.last_folder == str(folder) and not folder.is_dir():
            messagebox.showerror("저장 위치", "지난번 저장 폴더가 보이지 않습니다. 외장 드라이브를 연결하거나 폴더를 변경해 주세요.")
            return
        try:
            folder.mkdir(parents=True, exist_ok=True)
            # Only the records directory is required for every run. Create media
            # folders as needed, including when an existing archive is already complete.
            records = folder / "_recovery"
            records.mkdir(exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=records) as probe:
                probe.write(b"1")
                probe.flush()
        except OSError:
            messagebox.showerror("저장 위치", "선택한 위치에 파일을 쓸 수 없습니다. 변경을 눌러 홈 폴더나 외장 디스크 등 쓰기 가능한 폴더를 선택해 주세요.")
            return
        try:
            self.folder_preference.parent.mkdir(parents=True, exist_ok=True)
            self.folder_preference.write_text(str(folder.resolve()), encoding="utf-8")
            self.last_folder = str(folder.resolve())
        except OSError:
            pass  # Saving the preference is optional.
        self.running = True
        self.stop.clear()
        self.progress["value"] = 0
        self.progress["maximum"] = 100
        self.inventory.set("")
        self.status.set("로그인 준비 중")
        self.detail.set("카카오 로그인 창이 열릴 때까지 기다려 주세요.")
        self.counter.set("")
        self.hint.set("작업 중에는 인터넷 연결을 유지하고 노트북 덮개를 열어 두세요.")
        self.start_btn["state"] = "disabled"
        self.sample_btn["state"] = "disabled"
        self.stop_btn["state"] = "normal"
        self.stop_btn.pack(side="right")
        self.results_btn["state"] = "disabled"
        self.folder_entry["state"] = "disabled"
        self.folder_btn["state"] = "disabled"
        self.thread = threading.Thread(target=self.worker, args=(folder, sample_limit), daemon=True)
        self.thread.start()

    def worker(self, folder: Path, sample_limit: int | None):
        def emit(kind, message, progress):
            self.events.put((kind, message, progress))
        try:
            with BrowserLogin(self.stop, emit) as browser:
                cookies, ua = browser.wait_for_login()
                decision = threading.Event()
                accepted = [False]
                self.events.put(("confirm_account", (decision, accepted), None))
                while not decision.wait(0.2):
                    if self.stop.is_set():
                        raise Interrupted("계정 확인 중 작업을 중단했습니다.")
                if not accepted[0]:
                    raise RecoveryError("계정을 확인하지 않아 시작하지 않았습니다. 로그인된 계정을 확인한 뒤 다시 실행하세요.")
                with prevent_idle_sleep() as active:
                    emit("power", ("자동 잠자기 방지를 요청했습니다." if active else
                                   "자동 절전 기능을 잠시 꺼 주세요.") +
                         " 인터넷 연결을 유지하고 노트북 덮개를 열어 두세요.\n"
                         "끊기면 같은 폴더에서 ‘전체 가져오기’를 눌러 이어받으세요.", None)
                    report = execute(folder, None, cookies, ua, self.stop, emit,
                                     cookie_provider=browser.cookies, sample_limit=sample_limit)
            emit("result", report, None)
        except RecoveryError as exc:
            if exc.report is not None:
                emit("result", exc.report, None)
            elif isinstance(exc, Interrupted):
                emit("stopped", str(exc) or "작업을 중단했습니다.", None)
            else:
                emit("error", str(exc), None)
        except OSError:
            emit("error", "파일을 읽거나 쓰지 못했습니다. 저장 장치 연결, 여유 공간과 폴더 권한을 확인한 뒤 다시 실행하세요.", None)
        except Exception as exc:
            # Preserve a concise user-facing failure; details are not sent anywhere.
            emit("error", f"작업이 중단됐습니다({type(exc).__name__}). 앱을 다시 열고 같은 폴더에서 이어받으세요.", None)
        finally:
            self.events.put(("idle", "", None))

    def request_stop(self):
        if self.running:
            self.stop.set()
            self.detail.set("현재 요청을 마친 뒤 중단합니다. 받은 파일은 유지됩니다.")
            self.stop_btn["state"] = "disabled"

    def drain(self):
        try:
            while True:
                kind, msg, progress = self.events.get_nowait()
                if self.stop.is_set() and kind in ("verify", "download", "scan"):
                    continue
                if kind == "inventory":
                    self.inventory.set(self.inventory_text(msg))
                elif kind == "power":
                    self.hint.set(msg)
                elif kind == "confirm_account":
                    decision, accepted = msg
                    try:
                        if self.stop.is_set():
                            continue
                        accepted[0] = messagebox.askyesno(
                            "카카오 계정 확인",
                            "열린 카카오 웹에서 저장할 계정으로 로그인했는지 확인하세요.\n\n"
                            f"저장 위치\n{self.folder.get()}\n\n"
                            "다른 계정에 사용한 폴더라면 ‘아니요’를 누르고 저장 위치를 변경하세요.\n"
                            "이 계정의 자료를 여기에 저장할까요?",
                            default="no",
                        )
                    finally:
                        decision.set()
                elif kind == "idle":
                    self.running = False
                    self.start_btn["state"] = "normal"
                    self.sample_btn["state"] = "normal"
                    self.results_btn["state"] = "normal"
                    self.stop_btn.pack_forget()
                    self.folder_entry["state"] = "normal"
                    self.folder_btn["state"] = "normal"
                elif kind == "result":
                    self.show_result(msg)
                elif kind in ("error", "stopped"):
                    self.status.set("중단됨" if kind == "stopped" else "작업을 마치지 못했습니다")
                    self.counter.set("")
                    self.progress.pack_forget()
                    self.hint.set("")
                    self.detail.set(msg)
                else:
                    self.status.set({"login": "로그인", "scan": "목록 확인", "verify": "기존 파일 확인",
                                     "download": "이번 작업 진행률"}.get(kind, "확인"))
                    self.detail.set(msg)
                    if not progress:
                        self.counter.set("")
                        self.progress.pack_forget()
                    else:
                        current, total = progress
                        self.counter.set(f"{current:,} / {total:,}  ·  {100 * current // total}%" if total else "")
                        if total:
                            self.progress.pack(fill="x", before=self.inventory_label, pady=(8, 6))
                        else:
                            self.progress.pack_forget()
                        self.progress["maximum"] = max(total, 1)
                        self.progress["value"] = current
        except queue.Empty:
            pass
        self.root.after(120, self.drain)

    def close(self):
        if self.running:
            messagebox.showinfo("작업 중", "먼저 '중단'을 누른 뒤 창을 닫아 주세요. 내려받은 파일은 유지됩니다.")
            return
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()
