"""Desktop defaults and temporary sleep prevention while a transfer is active."""
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import subprocess
import sys


def save_folder(value: str = "") -> Path:
    return (Path(value).expanduser() if value else Path.home() / "Downloads" / "kakao_recovery").resolve()


@contextmanager
def prevent_idle_sleep():
    """Leave display sleep and the user's power settings alone."""
    process = reset = None
    active = False
    try:
        if sys.platform == "darwin":
            # -w also releases the assertion if the app exits unexpectedly.
            process = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
            active = process.poll() is None
        elif sys.platform == "win32":
            import ctypes
            set_state = ctypes.windll.kernel32.SetThreadExecutionState
            continuous, system_required = 0x80000000, 0x00000001
            active = bool(set_state(continuous | system_required))
            if active:
                reset = lambda: set_state(continuous)
    except (OSError, AttributeError):
        pass
    try:
        yield active
    finally:
        if process is not None:
            with suppress(OSError):
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        if reset:
            with suppress(OSError):
                reset()
