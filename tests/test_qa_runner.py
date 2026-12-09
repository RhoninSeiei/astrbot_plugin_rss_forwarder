import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import suppress
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / ".github" / "scripts" / "run_qa.py"
HOLDER = """
import fcntl, signal, subprocess, sys, time
from pathlib import Path

signal.signal(signal.SIGINT, signal.SIG_IGN)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
lock = Path(sys.argv[1])
with lock.open("a+") as fp:
    fcntl.flock(fp, fcntl.LOCK_EX)
    if len(sys.argv) > 2:
        subprocess.Popen([sys.executable, "-B", "-c", sys.argv[2], sys.argv[3]])
    print(lock.name, flush=True)
    time.sleep(12)
"""


@unittest.skipUnless(sys.platform == "linux", "Linux QA runner")
class QARunnerTests(unittest.TestCase):
    def runner(self, *args, deadline="3", grace="1"):
        env = {**os.environ, "RSS_QA_TIMEOUT_SECONDS": deadline, "RSS_QA_KILL_AFTER_SECONDS": grace}
        return [sys.executable, "-B", str(RUNNER), sys.executable, "-B", *args], env

    def test_exit_status_and_invalid_deadline(self):
        command, env = self.runner("-c", "raise SystemExit(7)")
        self.assertEqual(subprocess.run(command, env=env, check=False, timeout=5).returncode, 7)
        for settings in ({"deadline": "0"}, {"grace": "0"}, {"deadline": "junk"}):
            with self.subTest(settings=settings):
                command, env = self.runner("-c", "raise SystemExit(7)", **settings)
                result = subprocess.run(command, env=env, capture_output=True, check=False, timeout=5)
                self.assertEqual(result.returncode, 2)
                self.assertIn(b"positive whole seconds", result.stderr)

    def check_releases_test_locks(self, *, interrupt):
        import fcntl

        with tempfile.TemporaryDirectory() as work:
            locks = [Path(work) / name for name in ("parent.lock", "child.lock")]
            command, env = self.runner("-c", HOLDER, str(locks[0]), HOLDER, str(locks[1]),
                                       deadline="8" if interrupt else "3")
            with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, start_new_session=True, bufsize=0) as proc:
                done = False
                try:
                    ready_by = time.monotonic() + 2
                    ready = set()
                    while len(ready) < 2:
                        remaining = max(0.0, ready_by - time.monotonic())
                        self.assertTrue(select.select([proc.stdout], [], [], remaining)[0], "workers did not start")
                        line = proc.stdout.readline()
                        self.assertTrue(line, "runner exited before taking test locks")
                        ready.add(line.decode().strip())
                    self.assertEqual(ready, {path.name for path in locks})
                    for path in locks:
                        with path.open() as lock, self.assertRaises(BlockingIOError):
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

                    if interrupt:
                        proc.send_signal(signal.SIGINT)
                    proc.communicate(timeout=5)
                    self.assertEqual(proc.returncode, 130 if interrupt else 124)
                    for path in locks:
                        with path.open() as lock:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    done = True
                finally:
                    if not done:
                        # This is the dedicated session created for this test fixture.
                        with suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)
                        proc.communicate(timeout=3)

    def test_deadline_releases_locks_of_stubborn_parent_and_child(self):
        self.check_releases_test_locks(interrupt=False)

    def test_interrupt_releases_locks_of_stubborn_parent_and_child(self):
        self.check_releases_test_locks(interrupt=True)

    def test_clean_parent_exit_does_not_leave_an_orphan(self):
        import fcntl

        parent = """
import subprocess, sys
child = subprocess.Popen([sys.executable, "-B", "-c", sys.argv[2], sys.argv[1]], stdout=subprocess.PIPE)
assert child.stdout.readline().strip() == b"orphan.lock"
"""
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "orphan.lock"
            command, env = self.runner("-c", parent, str(path), HOLDER)
            result = subprocess.run(command, env=env, capture_output=True, check=False, timeout=7)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b"exited with live test subprocesses", result.stderr)
            with path.open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
