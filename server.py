#!/usr/bin/env python3
"""Prepare and run Axon's backend, frontend, and ngrok tunnel."""

import argparse
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FRONTEND = ROOT / "frontend"
BACKEND_PORT = 8000
FRONTEND_PORT = 5173


class LauncherError(RuntimeError):
    pass


def run_checked(command, cwd=ROOT):
    print(f"\n$ {shlex.join(str(part) for part in command)}", flush=True)
    subprocess.run([str(part) for part in command], cwd=cwd, check=True)


def python_executable():
    configured = os.environ.get("AXON_PYTHON")
    if configured:
        executable = Path(configured).expanduser()
        if not executable.is_file():
            raise LauncherError(f"AXON_PYTHON does not exist: {executable}")
        return executable.resolve()

    if sys.prefix != sys.base_prefix:
        return Path(sys.executable)

    for environment in (".venv", "Axon"):
        executable = ROOT / environment / "bin" / "python"
        if os.name == "nt":
            executable = ROOT / environment / "Scripts" / "python.exe"
        if executable.is_file():
            return executable
    return Path(sys.executable)


def is_fastapi_file(path):
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return "FastAPI" in content and re.search(r"\bapp\s*=", content) is not None


def restore_file(relative_path, validator=None):
    expected = ROOT / relative_path
    if expected.is_file():
        if validator and not validator(expected):
            raise LauncherError(f"Unexpected file contents: {expected}")
        return expected

    search_directories = (
        ROOT,
        ROOT / "src",
        ROOT / "backend",
        ROOT / "backend" / "src",
        FRONTEND,
        ROOT / "src" / "frontend",
        FRONTEND / "frontend",
        FRONTEND / "frontend" / "src",
    )
    candidates = []
    seen = set()
    for directory in search_directories:
        candidate = directory / expected.name
        if candidate == expected or candidate in seen or not candidate.is_file():
            continue
        seen.add(candidate)
        if validator is None or validator(candidate):
            candidates.append(candidate)

    if not candidates:
        raise LauncherError(f"Required file is missing: {expected}")
    if len(candidates) > 1:
        locations = ", ".join(str(path) for path in candidates)
        raise LauncherError(
            f"Cannot choose the correct {expected.name}; multiple candidates found: {locations}"
        )

    expected.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(candidates[0]), str(expected))
    print(f"Moved {candidates[0].relative_to(ROOT)} -> {relative_path}")
    return expected


def check_backend_files():
    print("Checking backend file layout...")
    restore_file(Path("backend/main.py"), is_fastapi_file)
    restore_file(Path("requirements.txt"))


def check_frontend_files():
    print("Checking frontend file layout...")
    for relative_path in (
        "frontend/package.json",
        "frontend/index.html",
        "frontend/vite.config.js",
        "frontend/src/main.jsx",
        "frontend/src/App.jsx",
        "frontend/src/App.css",
        "frontend/src/SearchPage.jsx",
        "frontend/src/index.css",
    ):
        restore_file(Path(relative_path))


def prepare_backend():
    check_backend_files()
    python = python_executable()
    print(f"Checking backend dependencies with {python}...")
    try:
        subprocess.run(
            [str(python), "-m", "pip", "--version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError):
        run_checked([python, "-m", "ensurepip", "--upgrade"])
    run_checked(
        [python, "-m", "pip", "install", "--disable-pip-version-check", "-r", "requirements.txt"]
    )
    return python


def privileged(command):
    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0:
        if not shutil.which("sudo"):
            raise LauncherError("Administrator access is required to install Node.js.")
        return ["sudo", "-A", *command]
    return command


def install_node():
    print("Node.js/npm was not found. Installing Node.js and npm...")
    if shutil.which("apt-get"):
        run_checked(privileged(["apt-get", "update"]))
        run_checked(privileged(["apt-get", "install", "-y", "nodejs", "npm"]))
    elif shutil.which("dnf"):
        run_checked(privileged(["dnf", "install", "-y", "nodejs", "npm"]))
    elif shutil.which("yum"):
        run_checked(privileged(["yum", "install", "-y", "nodejs", "npm"]))
    elif shutil.which("pacman"):
        run_checked(privileged(["pacman", "-Sy", "--noconfirm", "nodejs", "npm"]))
    elif shutil.which("zypper"):
        run_checked(privileged(["zypper", "--non-interactive", "install", "nodejs", "npm"]))
    elif shutil.which("brew"):
        run_checked(["brew", "install", "node"])
    else:
        raise LauncherError(
            "Node.js is not installed and no supported package manager was found. "
            "Install Node.js and npm from https://nodejs.org/"
        )


def prepare_frontend():
    check_frontend_files()
    if not shutil.which("node") or not shutil.which("npm"):
        install_node()

    node = shutil.which("node")
    npm = shutil.which("npm")
    if not node or not npm:
        raise LauncherError("Node.js/npm installation completed, but the commands are unavailable.")

    subprocess.run([node, "--version"], check=True)
    node_modules = FRONTEND / "node_modules"
    lock_file = FRONTEND / "package-lock.json"
    if not node_modules.is_dir():
        run_checked([npm, "ci"] if lock_file.is_file() else [npm, "install"], cwd=FRONTEND)
    else:
        result = subprocess.run(
            [npm, "ls", "--depth=0"], cwd=FRONTEND, stdout=subprocess.DEVNULL
        )
        if result.returncode != 0:
            print("Frontend dependencies are incomplete; repairing them...")
            run_checked([npm, "install"], cwd=FRONTEND)
    return npm


def port_in_use(port=BACKEND_PORT):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def listening_pids(port):
    if shutil.which("lsof"):
        result = subprocess.run(
            ["lsof", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
        )
        pids = {int(value) for value in result.stdout.split() if value.isdigit()}
        if pids:
            return pids

    if shutil.which("fuser"):
        result = subprocess.run(
            ["fuser", "-n", "tcp", str(port)], capture_output=True, text=True
        )
        pids = {int(value) for value in result.stdout.split() if value.isdigit()}
        if pids:
            return pids

    if shutil.which("ss"):
        result = subprocess.run(
            ["ss", "-ltnpH", f"sport = :{port}"], capture_output=True, text=True
        )
        return {int(value) for value in re.findall(r"pid=(\d+)", result.stdout)}
    return set()


def free_backend_port():
    if not port_in_use():
        print(f"Port {BACKEND_PORT} is available.")
        return

    pids = listening_pids(BACKEND_PORT) - {os.getpid()}
    if not pids:
        raise LauncherError(
            f"Port {BACKEND_PORT} is in use, but its listener could not be identified. "
            f"Run 'lsof -iTCP:{BACKEND_PORT} -sTCP:LISTEN' and stop that process."
        )

    print(f"Port {BACKEND_PORT} is in use. Stopping listener PID(s): {', '.join(map(str, pids))}")
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError as error:
            raise LauncherError(f"Permission denied while stopping PID {pid}.") from error

    deadline = time.monotonic() + 5
    while port_in_use() and time.monotonic() < deadline:
        time.sleep(0.1)

    if port_in_use():
        print("The listener did not stop cleanly; forcing it to stop...")
        for pid in pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError as error:
                raise LauncherError(f"Permission denied while killing PID {pid}.") from error
        deadline = time.monotonic() + 2
        while port_in_use() and time.monotonic() < deadline:
            time.sleep(0.1)

    if port_in_use():
        raise LauncherError(f"Port {BACKEND_PORT} is still in use.")
    print(f"Port {BACKEND_PORT} is now available.")


def ensure_ngrok():
    ngrok = shutil.which("ngrok")
    if ngrok:
        return ngrok

    local_bin = Path.home() / ".local" / "bin"
    installed = local_bin / ("ngrok.exe" if os.name == "nt" else "ngrok")
    if installed.is_file():
        return installed

    system = platform.system().lower()
    machine = platform.machine().lower()
    if system != "linux" or machine not in ("x86_64", "amd64", "aarch64", "arm64"):
        raise LauncherError(
            "ngrok is not installed. Automatic installation currently supports Linux "
            "x86-64 and ARM64; install ngrok from https://ngrok.com/download."
        )

    architecture = "arm64" if machine in ("aarch64", "arm64") else "amd64"
    archive_url = (
        "https://bin.ngrok.com/c/bNyj1mQVY4c/"
        f"ngrok-v3-stable-linux-{architecture}.tgz"
    )
    print("ngrok was not found; downloading the official Linux agent...", flush=True)
    try:
        with tempfile.TemporaryDirectory(prefix="axon-ngrok-") as temp_dir:
            archive_path = Path(temp_dir) / "ngrok.tgz"
            with urllib.request.urlopen(archive_url, timeout=60) as response:
                with archive_path.open("wb") as archive_file:
                    shutil.copyfileobj(response, archive_file)

            with tarfile.open(archive_path, "r:gz") as archive:
                binary = next(
                    (member for member in archive.getmembers()
                     if Path(member.name).name == "ngrok" and member.isfile()),
                    None,
                )
                if binary is None:
                    raise LauncherError("The downloaded ngrok archive contains no ngrok executable.")
                source = archive.extractfile(binary)
                if source is None:
                    raise LauncherError("Could not read ngrok from the downloaded archive.")
                local_bin.mkdir(parents=True, exist_ok=True)
                with source, installed.open("wb") as destination:
                    shutil.copyfileobj(source, destination)
        installed.chmod(0o755)
    except (OSError, tarfile.TarError, urllib.error.URLError) as error:
        raise LauncherError(f"Could not download or install ngrok: {error}") from error

    print(f"Installed ngrok at {installed}", flush=True)
    return installed


def ngrok_environment():
    """Pass NGROK_TOKEN to the agent without putting it in process arguments."""
    environment = os.environ.copy()
    token = environment.get("NGROK_TOKEN") or environment.get("NGROK_AUTHTOKEN")

    env_file = ROOT / ".env"
    if not token and env_file.is_file():
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:].strip()
                name, separator, value = line.partition("=")
                if separator and name.strip() in ("NGROK_TOKEN", "NGROK_AUTHTOKEN"):
                    token = value.strip().strip("\"'")
                    if token:
                        break
        except OSError:
            pass

    if token:
        environment["NGROK_AUTHTOKEN"] = token
    return environment


def wait_for_ngrok_url(process, timeout=20):
    """Read the public URL from ngrok's local inspector API for a clear startup message."""
    deadline = time.monotonic() + timeout
    api_url = "http://127.0.0.1:4040/api/tunnels"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return None
        try:
            with urllib.request.urlopen(api_url, timeout=1) as response:
                tunnels = json.load(response).get("tunnels", [])
            for tunnel in tunnels:
                public_url = tunnel.get("public_url", "")
                address = str((tunnel.get("config") or {}).get("addr", ""))
                if public_url.startswith("https://") and str(FRONTEND_PORT) in address:
                    return public_url
        except (OSError, urllib.error.URLError, json.JSONDecodeError):
            pass
        time.sleep(0.25)
    return None


def active_ngrok_url():
    """Return a local ngrok agent's active URL for Axon's frontend, if present."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:4040/api/tunnels", timeout=1) as response:
            tunnels = json.load(response).get("tunnels", [])
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return None
    for tunnel in tunnels:
        public_url = tunnel.get("public_url", "")
        address = str((tunnel.get("config") or {}).get("addr", ""))
        if public_url.startswith("https://") and str(FRONTEND_PORT) in address:
            return public_url
    return None


def start_process(command, cwd=ROOT, env=None):
    print(f"\nStarting: {shlex.join(str(part) for part in command)}", flush=True)
    options = {"cwd": cwd}
    if os.name == "posix":
        options["start_new_session"] = True
    elif os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen([str(part) for part in command], env=env, **options)


def stop_process(process):
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
    except ProcessLookupError:
        return

    try:
        process.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass

    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass
    process.wait()


def wait_for_processes(processes):
    try:
        while True:
            for name, process in processes:
                return_code = process.poll()
                if return_code is not None:
                    return name, return_code
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nStopping Axon services...")
        return "interrupt", 130
    finally:
        for _, process in processes:
            stop_process(process)


def run_services(services):
    processes = []
    try:
        for name, command, cwd in services:
            if name == "ngrok":
                existing_url = active_ngrok_url()
                if existing_url:
                    print(f"\nAn ngrok tunnel is already forwarding Axon's frontend: {existing_url}\n", flush=True)
                    continue
            env = ngrok_environment() if name == "ngrok" else None
            process = start_process(command, cwd, env=env)
            processes.append((name, process))
            if name == "ngrok":
                public_url = wait_for_ngrok_url(process)
                if public_url:
                    print(f"\nAxon is available at: {public_url}\n", flush=True)
                elif process.poll() is None:
                    print(
                        "\nngrok started, but its local inspector did not report a URL yet. "
                        "Check http://127.0.0.1:4040 or the ngrok dashboard.\n",
                        flush=True,
                    )
        if not processes:
            return 0
        stopped_name, return_code = wait_for_processes(processes)
        if stopped_name not in ("interrupt", services[-1][0]) or len(services) > 1:
            if stopped_name != "interrupt":
                print(f"{stopped_name} stopped with exit code {return_code}.")
        return return_code
    finally:
        for _, process in processes:
            stop_process(process)


def parse_args():
    parser = argparse.ArgumentParser(
        description="Check, repair, and run Axon services.",
        epilog=(
            "Examples:\n"
            "  python3 server.py -b       Start only the backend\n"
            "  python3 server.py -f       Start only the frontend\n"
            "  python3 server.py -n       Start only ngrok\n"
            "  python3 server.py -a       Start backend, frontend, and ngrok\n"
            "  python3 server.py -b -f    Start backend and frontend\n"
            "  python3 server.py -p       Only free backend port 8000"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-b", "--backend", action="store_true", help="prepare and start FastAPI")
    parser.add_argument("-f", "--frontend", action="store_true", help="prepare and start Vite")
    parser.add_argument("-n", "--ngrok", action="store_true", help="expose the frontend with ngrok")
    parser.add_argument("-a", "--all", action="store_true", help="start all three services")
    parser.add_argument(
        "-p", "--fix-port", action="store_true", help="stop only the process using backend port 8000"
    )
    return parser


def main():
    parser = parse_args()
    args = parser.parse_args()
    if not any((args.backend, args.frontend, args.ngrok, args.all, args.fix_port)):
        parser.print_help()
        return 0

    try:
        if args.fix_port:
            free_backend_port()
            if not any((args.backend, args.frontend, args.ngrok, args.all)):
                return 0

        start_backend = args.backend or args.all
        start_frontend = args.frontend or args.all
        start_ngrok = args.ngrok or args.all
        services = []
        python = prepare_backend() if start_backend else None
        npm = prepare_frontend() if start_frontend else None
        ngrok = ensure_ngrok() if start_ngrok else None

        if start_backend:
            free_backend_port()
            services.append(
                (
                    "backend",
                    [
                        python,
                        "-m",
                        "uvicorn",
                        "backend.main:app",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(BACKEND_PORT),
                        "--reload",
                    ],
                    ROOT,
                )
            )
        if start_frontend:
            services.append(("frontend", [npm, "run", "dev"], FRONTEND))
        if start_ngrok:
            services.append(("ngrok", [ngrok, "http", str(FRONTEND_PORT)], ROOT))
        return run_services(services)
    except (LauncherError, subprocess.CalledProcessError, OSError) as error:
        print(f"\nError: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
