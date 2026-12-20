import ctypes
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

import requests

from app import App
import desktop
import launch
from recovery import CloudClient, HTTPError, Interrupted, PauseRecovery, RecoveryError, ServiceError


class DesktopTests(unittest.TestCase):
    def test_first_folder_and_previous_choice_are_absolute(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            self.assertEqual(desktop.save_folder(), Path(tmp).resolve() / "Downloads/kakao_recovery")
            self.assertEqual(desktop.save_folder("기존 폴더"), Path("기존 폴더").resolve())

    def test_mac_releases_on_error_and_tracks_parent(self):
        with patch.object(desktop.sys, "platform", "darwin"), patch.object(subprocess, "Popen") as start:
            process = start.return_value
            process.poll.return_value = None
            with self.assertRaises(Interrupted), desktop.prevent_idle_sleep() as active:
                self.assertTrue(active)
                raise Interrupted()
            start.assert_called_once_with(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
            process.terminate.assert_called_once()
            process.wait.assert_called_once()

    def test_power_request_failure_does_not_block_download(self):
        with patch.object(desktop.sys, "platform", "darwin"), patch.object(subprocess, "Popen", side_effect=OSError):
            with desktop.prevent_idle_sleep() as active:
                self.assertFalse(active)

    def test_windows_keeps_system_awake_without_forcing_display(self):
        with patch.object(desktop.sys, "platform", "win32"), patch.object(ctypes, "windll", create=True) as dll:
            with desktop.prevent_idle_sleep() as active:
                self.assertTrue(active)
            self.assertEqual(dll.kernel32.SetThreadExecutionState.call_args_list,
                             [call(0x80000001), call(0x80000000)])

    def test_environment_update_only_when_needed(self):
        self.addCleanup(os.chdir, os.getcwd())
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)), \
             patch.dict(os.environ, CONDA_EXE="conda"), patch.object(launch.sys, "platform", "win32"), \
             patch.object(launch.sys, "argv", ["launch.py"]), patch.object(subprocess, "run") as run:
            run.return_value.returncode = 0
            prefix = Path(tmp) / ".conda/envs/talkcloud_recovery_py314"
            prefix.mkdir(parents=True)
            launch.main()
            launch.main()
            (prefix / ".talkcloud-environment").write_text("previous")
            launch.main()
            updates = [c for c in run.call_args_list if c.args[0][1:3] == ["env", "update"]]
            self.assertEqual(len(updates), 2)

    def test_inventory_separates_kinds_and_existing_files(self):
        message = App.inventory_text(dict(media_items=121, file_items=9, statuses={"done": 3}))
        self.assertIn("사진·동영상 121개", message)
        self.assertIn("전송 파일 9개", message)
        self.assertIn("이미 저장한 파일 3개", message)


    def test_result_button_opens_current_table_and_refreshes_changed_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            records = folder / "_recovery"
            records.mkdir()
            table = records / "manifest.csv"
            table.write_text("결과", encoding="utf-8-sig")
            summary = records / "summary.json"
            report = {"run_id": "first", "statuses": {"done": 1}}
            summary.write_text(json.dumps(report), encoding="utf-8")
            ui = Mock()
            ui.folder.get.return_value = tmp
            ui.displayed_report = None
            App.open_summary(ui)
            ui.show_result.assert_called_once_with(report, previous=True)
            ui.open_path.assert_not_called()

            ui.displayed_report = report
            new = {"run_id": "second", "statuses": {"review": 1}}
            summary.write_text(json.dumps(new), encoding="utf-8")
            App.open_summary(ui)
            ui.show_result.assert_called_with(new, previous=True)
            ui.open_path.assert_called_once_with(table, "결과표")

            ui.open_path.reset_mock()
            (records / "report.state").write_bytes(b"1")
            with patch("app.messagebox.showwarning") as warning:
                App.open_summary(ui)
                warning.assert_called_once()
            ui.open_path.assert_not_called()

    def test_only_interruption_with_a_published_report_displays_results(self):
        report = {"interrupted": True, "statuses": {"done": 2, "pending": 3}}
        for exc, attached, expected in [(Interrupted("중단"), report, "result"),
                                        (PauseRecovery("요청 제한"), report, "result"),
                                        (RecoveryError("계정 확인"), None, "error")]:
            with self.subTest(expected=expected):
                exc.report = attached
                ui = Mock()
                def accept(event):
                    if event[0] == "confirm_account":
                        decision, accepted = event[1]
                        accepted[0] = True
                        decision.set()
                ui.events.put.side_effect = accept
                with patch("app.BrowserLogin") as login, patch("app.execute", side_effect=exc):
                    login.return_value.__enter__.return_value.wait_for_login.return_value = ([], "test")
                    App.worker(ui, Path("test"), None)
                events = [entry.args[0] for entry in ui.events.put.call_args_list]
                self.assertEqual(events[-2:], [(expected, attached or str(exc), None), ("idle", "", None)])


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.stop = Mock(spec=threading.Event)
        self.stop.is_set.return_value = self.stop.wait.return_value = False
        self.client = CloudClient([], "test", self.stop)
        self.session = Mock()
        self.client.session = lambda: self.session

    def get(self):
        return self.client.get("https://drawer-api.kakao.com/test")

    def test_short_network_outage_recovers_and_long_one_is_bounded(self):
        success = Mock(is_redirect=False, status_code=200, headers={})
        self.session.get.side_effect = [requests.Timeout(), Mock(is_redirect=False, status_code=502, headers={}), success]
        self.assertIs(self.get(), success)
        self.assertEqual(self.stop.wait.call_args_list, [call(1), call(2)])
        self.stop.wait.reset_mock()
        self.session.get.side_effect = requests.ConnectionError()
        with self.assertRaises(ServiceError):
            self.get()
        self.assertEqual(self.stop.wait.call_args_list, [call(1), call(2), call(4)])

    def test_stop_during_wait_and_no_retry_on_limits_or_missing_file(self):
        self.stop.wait.return_value = True
        self.session.get.side_effect = requests.Timeout()
        with self.assertRaises(Interrupted):
            self.get()
        self.session.get.side_effect = None
        self.stop.wait.reset_mock()
        for status, headers, error in [(429, {}, PauseRecovery), (503, {"Retry-After": "120"}, PauseRecovery),
                                       (404, {}, HTTPError)]:
            self.session.get.return_value = Mock(is_redirect=False, status_code=status, headers=headers)
            with self.assertRaises(error):
                self.get()
        self.stop.wait.assert_not_called()
