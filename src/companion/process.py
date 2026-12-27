"""Which process is the gateway, is it answering, and stopping it when it hangs."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from companion.config import Settings


def pid_path(settings: Settings) -> Path:
    return settings.home / "gateway.pid"


def write_pid(settings: Settings) -> None:
    pid_path(settings).write_text(json.dumps({"pid": os.getpid(), "port": settings.port, "started_at": time.time()}),
                                  encoding="utf-8")


def read_pid(settings: Settings) -> dict | None:
    try:
        info = json.loads(pid_path(settings).read_text(encoding="utf-8"))
        return info if isinstance(info.get("pid"), int) and info.get("port") == settings.port else None
    except (OSError, ValueError, AttributeError):
        return None


def clear_pid(settings: Settings) -> None:
    info = read_pid(settings)
    if info and info["pid"] == os.getpid():
        pid_path(settings).unlink(missing_ok=True)


def port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex((host, port)) == 0


def command_line(pid: int) -> str:
    # -ww: otherwise ps may cut a long command line at the terminal width, and a hung gateway goes unrecognised.
    cmd = (["powershell", "-NoProfile", "-NonInteractive", "-Command",
            f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"]
           if sys.platform == "win32" else ["ps", "-ww", "-o", "command=", "-p", str(int(pid))])
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def is_gateway(pid: int) -> bool:
    """The pid file can outlive its process and the pid can be reused, so check before killing."""
    cmd = command_line(pid)
    return "companion.gateway" in cmd or "companion-gateway" in cmd


def stop_gateway(settings: Settings, info: dict) -> bool:
    """Stops the gateway `info` describes, and only that. False if it isn't one or won't stop."""
    pid = info["pid"]
    if not is_gateway(pid):
        return False
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, stdin=subprocess.DEVNULL)
    else:
        os.kill(pid, signal.SIGTERM)
    for attempt in range(20):
        if not port_open(settings.port):
            pid_path(settings).unlink(missing_ok=True)
            return True
        if attempt == 10 and sys.platform != "win32":
            os.kill(pid, signal.SIGKILL)
        time.sleep(0.25)
    return False
