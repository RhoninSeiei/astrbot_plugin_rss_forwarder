"""Run Linux QA with a deadline and reap ordinary test subprocesses."""

import ctypes
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
PR_SET_CHILD_SUBREAPER = 36


def seconds(key, default):
    value = os.environ.get(key, default)
    if not re.fullmatch(r"[1-9][0-9]{0,3}", value):
        raise ValueError(f"{key} must be positive whole seconds")
    return int(value)


def reap_available(process):
    # Linux reparents orphaned test descendants to this supervisor, not PID 1.
    while True:
        try:
            pid, status = os.waitpid(-process.pid, os.WNOHANG)
        except ChildProcessError:
            return True
        if pid == 0:
            return False
        if pid == process.pid:
            process.returncode = os.waitstatus_to_exitcode(status)


def wait_group(process, deadline):
    while not reap_available(process):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.025)
    return True


def signal_group(process, sig):
    # Only signal while waitpid confirms we still own a child in this group.
    if not reap_available(process):
        with suppress(ProcessLookupError):
            os.killpg(process.pid, sig)


def run(command, timeout, grace):
    if sys.platform != "linux":
        raise RuntimeError("bounded QA requires Linux")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))

    interrupted = None

    def interrupt(sig, _frame):
        nonlocal interrupted
        if interrupted is None:
            interrupted = sig

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)
    process = subprocess.Popen(command, cwd=ROOT, start_new_session=True)
    deadline = time.monotonic() + timeout
    while interrupted is None and time.monotonic() < deadline and process.poll() is None:
        time.sleep(0.025)

    done = reap_available(process)
    if interrupted is not None:
        status = 128 + interrupted
    elif process.returncode is None:
        print(f"RSS QA deadline exceeded ({timeout}s)", file=sys.stderr)
        status = 124
    else:
        status = process.returncode if process.returncode >= 0 else 128 - process.returncode
        if not done:
            print("RSS QA command exited with live test subprocesses", file=sys.stderr)
            status = status or 1

    if not done:
        signal_group(process, signal.SIGTERM)
        if not wait_group(process, time.monotonic() + grace):
            signal_group(process, signal.SIGKILL)
            if not wait_group(process, time.monotonic() + 3):
                print("RSS QA process group did not exit after SIGKILL", file=sys.stderr)
                return 1
    return status


def main():
    try:
        timeout = seconds("RSS_QA_TIMEOUT_SECONDS", "180")
        grace = seconds("RSS_QA_KILL_AFTER_SECONDS", "5")
        command = sys.argv[1:] or [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"]
        return run(command, timeout, grace)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"RSS QA: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
