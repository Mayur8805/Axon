#!/usr/bin/env python3
"""Install and configure a headless JDownloader for this Axon checkout."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from urllib.request import urlretrieve


PROJECT_ROOT = Path(__file__).resolve().parent
ENV_FILE = PROJECT_ROOT / ".env"
JD_HOME = PROJECT_ROOT / "JDownloader"
JD_JAR = JD_HOME / "JDownloader.jar"
JD_CFG = JD_HOME / "cfg"
JD_SETTINGS = JD_CFG / "org.jdownloader.api.myjdownloader.MyJDownloaderSettings.json"
JD_PIDFILE = JD_HOME / "JDownloader.pid"
JD_LOG = JD_HOME / "jdownloader.log"
BOOTSTRAP_LOG = JD_HOME / "bootstrap.log"
DOWNLOADS_DIR = PROJECT_ROOT / "Downloads" / "Videos"
INSTALLER_URL = "https://installer.jdownloader.org/JDownloader.jar"
DEFAULT_DEVICE_NAME = "Axon-JDownloader"


class SetupError(RuntimeError):
    pass


def parse_env(path: Path) -> dict[str, str]:
    """Read common dotenv KEY=VALUE lines without executing .env as shell code."""
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, raw_value = line.partition("=")
        if not separator:
            continue
        key = key.strip()
        value = raw_value.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        if value.startswith('"'):
            quoted = re.match(r'"(?:\\.|[^"\\])*"', value)
            if quoted:
                try:
                    value = json.loads(quoted.group(0))
                except json.JSONDecodeError:
                    value = quoted.group(0)[1:-1]
            else:
                value = value[1:]
        elif value.startswith("'"):
            end = value.find("'", 1)
            value = value[1:end] if end >= 0 else value[1:]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        values[key] = value
    return values


def write_device_name_to_env(name: str) -> None:
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    lines = [
        line for line in lines
        if not re.match(r"^\s*(?:export\s+)?JD_DEVICE_NAME\s*=", line)
    ]
    lines.append(f"JD_DEVICE_NAME={name}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        ENV_FILE.chmod(0o600)
    except OSError:
        pass


def install_java() -> None:
    if shutil.which("java"):
        return

    system = platform.system()
    if system == "Linux":
        managers = [
            ("apt-get", ["apt-get", "install", "-y", "default-jre"]),
            ("dnf", ["dnf", "install", "-y", "java-17-openjdk-headless"]),
            ("yum", ["yum", "install", "-y", "java-17-openjdk-headless"]),
            ("pacman", ["pacman", "-Sy", "--noconfirm", "jre-openjdk-headless"]),
            ("zypper", ["zypper", "--non-interactive", "install", "java-17-openjdk-headless"]),
        ]
        manager = next(((name, command) for name, command in managers if shutil.which(name)), None)
        if manager is None:
            raise SetupError("Java is missing. Install a Java 17+ runtime, then rerun this script.")
        name, command = manager
        prefix = [] if os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0 else ["sudo"]
        if name == "apt-get":
            subprocess.run(prefix + ["apt-get", "update", "-qq"], check=True)
        print(f"Installing Java with {name}...")
        subprocess.run(prefix + command, check=True)
    elif system == "Darwin" and shutil.which("brew"):
        print("Installing Java with Homebrew...")
        subprocess.run(["brew", "install", "openjdk"], check=True)
    elif system == "Windows" and shutil.which("winget"):
        print("Installing Java with winget...")
        subprocess.run([
            "winget", "install", "--id", "EclipseAdoptium.Temurin.17.JRE", "-e",
            "--silent", "--accept-package-agreements", "--accept-source-agreements",
        ], check=True)
    else:
        raise SetupError(
            "Java 17+ is required. Install it with your system package manager and rerun this script."
        )

    if not shutil.which("java"):
        raise SetupError("Java was installed but is not on PATH. Restart the terminal and rerun this script.")


def our_process_command(pid: int) -> str | None:
    """Return a process command only when it can be checked safely."""
    if platform.system() == "Linux":
        try:
            return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            return None
    if platform.system() == "Windows":
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        if not powershell:
            return None
        result = subprocess.run(
            [powershell, "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}').CommandLine"],
            capture_output=True,
            text=True,
            check=False,
        )
        return result.stdout.strip() or None
    if shutil.which("ps"):
        result = subprocess.run(["ps", "-p", str(pid), "-o", "args="], capture_output=True, text=True)
        return result.stdout.strip() or None
    return None


def stop_previous_instance() -> None:
    if not JD_PIDFILE.exists():
        return
    try:
        pid = int(JD_PIDFILE.read_text().strip())
    except (OSError, ValueError):
        JD_PIDFILE.unlink(missing_ok=True)
        return

    command = our_process_command(pid)
    if not command or str(JD_JAR.resolve()) not in command:
        JD_PIDFILE.unlink(missing_ok=True)
        return

    print("Stopping the JDownloader instance previously started by this script...")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        JD_PIDFILE.unlink(missing_ok=True)
        return
    deadline = time.time() + 15
    while time.time() < deadline and our_process_command(pid):
        time.sleep(1)
    if our_process_command(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    JD_PIDFILE.unlink(missing_ok=True)


def initialize_jdownloader() -> None:
    if JD_SETTINGS.is_file():
        return
    print("Initializing JDownloader. Its first start may take a few minutes...")
    for attempt in range(1, 3):
        with BOOTSTRAP_LOG.open("ab") as log:
            try:
                subprocess.run(
                    ["java", "-Djava.awt.headless=true", "-jar", str(JD_JAR), "-norestart"],
                    cwd=JD_HOME,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=180,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                pass
        if JD_SETTINGS.is_file():
            return
        print(f"Settings are not ready yet; retrying initialization ({attempt}/2).")

    log_tail = ""
    if BOOTSTRAP_LOG.exists():
        log_tail = "\n" + "\n".join(BOOTSTRAP_LOG.read_text(errors="replace").splitlines()[-25:])
    raise SetupError(f"JDownloader did not create its My.JDownloader settings file.{log_tail}")


def main() -> int:
    if not ENV_FILE.is_file():
        raise SetupError(f"Axon's .env was not found at {ENV_FILE}. Create it with JD_EMAIL and JD_PASSWORD first.")

    env_values = parse_env(ENV_FILE)
    email = env_values.get("JD_EMAIL", "").strip()
    password = env_values.get("JD_PASSWORD", "")
    if not email or not password:
        raise SetupError("Axon's .env must contain non-empty JD_EMAIL and JD_PASSWORD values.")
    device_name = env_values.get("JD_DEVICE_NAME", "").strip() or DEFAULT_DEVICE_NAME

    JD_HOME.mkdir(parents=True, exist_ok=True)
    JD_CFG.mkdir(parents=True, exist_ok=True)
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)

    install_java()
    if not JD_JAR.is_file() or not zipfile.is_zipfile(JD_JAR):
        print(f"Downloading JDownloader into {JD_HOME}...")
        temporary_jar = JD_HOME / "JDownloader.jar.download"
        try:
            urlretrieve(INSTALLER_URL, temporary_jar)
        except Exception as error:
            temporary_jar.unlink(missing_ok=True)
            raise SetupError(f"Could not download JDownloader: {error}") from error
        if not zipfile.is_zipfile(temporary_jar):
            temporary_jar.unlink(missing_ok=True)
            raise SetupError("The downloaded JDownloader installer is not a valid JAR file.")
        temporary_jar.replace(JD_JAR)

    stop_previous_instance()
    initialize_jdownloader()

    try:
        settings = json.loads(JD_SETTINGS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SetupError(f"Could not read JDownloader settings JSON: {error}") from error

    backup = JD_SETTINGS.with_suffix(JD_SETTINGS.suffix + ".backup")
    if JD_SETTINGS.exists() and not backup.exists():
        shutil.copy2(JD_SETTINGS, backup)
        try:
            backup.chmod(0o600)
        except OSError:
            pass

    settings.update({
        "email": email,
        "password": password,
        "devicename": device_name,
        "autoconnectenabledv2": True,
    })
    JD_SETTINGS.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    try:
        JD_SETTINGS.chmod(0o600)
    except OSError:
        pass

    write_device_name_to_env(device_name)

    print("Starting JDownloader in headless mode...")
    log = JD_LOG.open("ab")
    process = subprocess.Popen(
        ["java", "-Djava.awt.headless=true", "-jar", str(JD_JAR)],
        cwd=JD_HOME,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=(os.name != "nt"),
    )
    JD_PIDFILE.write_text(str(process.pid) + "\n", encoding="utf-8")

    time.sleep(3)
    if process.poll() is not None:
        log.close()
        tail = "\n" + "\n".join(JD_LOG.read_text(errors="replace").splitlines()[-25:])
        raise SetupError(f"JDownloader exited during startup. See {JD_LOG}.{tail}")

    print("JDownloader is running.")
    print(f"Device name: {device_name}")
    print(f"Install folder: {JD_HOME}")
    print(f"Video downloads folder: {DOWNLOADS_DIR}")
    print(f"Log file: {JD_LOG}")
    print("Wait for the device to show online at https://my.jdownloader.org.")
    print("Then start or restart Axon's backend so it reads JD_DEVICE_NAME from .env.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SetupError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
