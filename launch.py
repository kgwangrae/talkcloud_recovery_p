"""Prepare and run the isolated recovery environment on macOS and Windows."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys


def main():
    os.chdir(Path(__file__).resolve().parent)
    conda = os.environ.get("CONDA_EXE") or shutil.which("conda")
    if not conda:
        raise SystemExit("conda 실행 경로를 확인하세요.")
    # Keep installation writes out of a shared or app-bundled conda installation.
    user_conda = Path.home() / ".conda"
    os.environ["CONDA_ENVS_PATH"] = str(user_conda / "envs")
    os.environ["CONDA_PKGS_DIRS"] = str(user_conda / "pkgs")
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    env = "talkcloud_recovery_py314"
    prefix = str(user_conda / "envs" / env)
    run = [conda, "run", "--no-capture-output", "-p", prefix]
    probe = "import tkinter, requests, PIL.Image, playwright.sync_api"
    marker = Path(prefix) / ".talkcloud-environment"
    fingerprint = hashlib.sha256(Path("environment.yml").read_bytes()).hexdigest()
    current = marker.is_file() and marker.read_text(encoding="ascii") == fingerprint
    if not current or subprocess.run(
        run + ["python", "-c", probe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ).returncode:
        print("사진 복원 전용 conda 환경을 준비합니다.", flush=True)
        subprocess.run([conda, "env", "update", "-p", prefix, "-f", "environment.yml"], check=True)
        subprocess.run(run + ["python", "-c", probe], check=True)
        marker.write_text(fingerprint, encoding="ascii")
    if sys.argv[1:] == ["--build"]:
        subprocess.run([conda, "install", "-y", "-p", prefix, "--override-channels", "-c",
                        "conda-forge", "pyinstaller>=6.22,<7"], check=True)
        subprocess.run(run + ["python", "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir",
                              "--windowed", "--collect-all", "playwright", "--name", "TalkCloudRecovery", "app.py"], check=True)
        return
    if sys.platform == "darwin" and not any((parent / app).is_dir()
            for parent in (Path("/Applications"), Path.home() / "Applications")
            for app in ("Google Chrome.app", "Microsoft Edge.app")):
        subprocess.run(run + ["python", "-m", "playwright", "install", "chromium"], check=True)
    subprocess.run(run + ["python", "app.py"], check=True)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)
