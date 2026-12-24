"""Manage only processes started by this checkout. Intended for Linux demo hosts."""

import argparse
import os
import signal
import subprocess
import time
from pathlib import Path

state = Path(os.environ["LC_STATE"])
root = Path(os.environ["LC_ROOT"])


def owned(pid):
    try:
        entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        return (
            os.fsencode("LC_DEMO_OWNER=" + os.environ["LC_DEMO_OWNER"]) in entries
            and os.getpgid(pid) == pid
        )
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False


def manage(action, name, command):
    pidfile = state / f"{name}.pid"
    pid = int(pidfile.read_text()) if pidfile.is_file() else 0
    running = bool(pid and owned(pid))
    if action == "stop":
        if running:
            os.killpg(pid, signal.SIGTERM)
            for _ in range(120):
                if not owned(pid):
                    break
                time.sleep(0.1)
            else:
                raise SystemExit(f"{name} did not stop")
        pidfile.unlink(missing_ok=True)
    elif not running:
        with (state / f"{name}.log").open("ab") as log:
            proc = subprocess.Popen(
                command,
                cwd=Path(os.getenv("LC_SERVICE_CWD", root)),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
            pidfile.write_text(str(proc.pid))
            time.sleep(0.35)
            if proc.poll() is not None:
                raise SystemExit(f"{name} exited; inspect {state}/{name}.log")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop"))
    parser.add_argument("names", nargs="+")
    parser.add_argument("--exec", dest="command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.action == "start" and (len(args.names) != 1 or not args.command):
        parser.error("start needs one name and --exec")
    for name in args.names:
        if not name.replace("-", "").isalnum():
            parser.error("Unknown service")
        manage(args.action, name, args.command)
