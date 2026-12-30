"""Cross-installation ownership tests. No live profiles, desktop automation or network."""
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from threading import Event
from unittest.mock import patch

import auto_compact as ac
from test_reliability import IsolatedMonitor
from tools.build_release import FILES


class ProfileLockTests(IsolatedMonitor):
    def test_dry_run_cannot_remove_pending_stop_or_take_over_monitor(self):
        stop = Path(ac.STOP_FILE)
        stop.write_bytes(b"requested")
        cancel = Event()
        with patch.object(ac, "acquire_lock") as lock, patch.object(ac, "save_states") as save:
            result = ac.main(["--dry-run", "--threshold", "1", "--idle-seconds", "0"],
                             on_scan=lambda *args: cancel.set(), cancel=cancel)
        self.assertEqual(result, 0)
        lock.assert_not_called()
        save.assert_not_called()
        self.assertEqual(stop.read_bytes(), b"requested")
        messages = Path(ac.LOG_FILE).read_text(encoding="utf8")
        self.assertIn("WOULD-COMPACT", messages)
        self.assertNotIn("] START", messages)
        self.assertNotIn("] STOP", messages)
        self.ui.assert_not_called()

    def test_failed_profile_lock_releases_local_lock(self):
        with ac.try_lock(ac.profile_lock_path()):
            self.assertFalse(ac.acquire_lock())
            self.assertFalse(ac.monitor_running())
            self.assertTrue(ac.monitor_elsewhere())
            self.assertFalse(ac.owns_monitor())
        with patch.object(ac, "profile_lock_path", return_value=str(self.root / "missing" / "lock")), \
                self.assertRaises(FileNotFoundError):
            ac.acquire_lock()
        self.assertFalse(ac.monitor_running())
        self.assertTrue(ac.acquire_lock())
        self.addCleanup(ac.release_lock)

    def test_two_directories_same_account_then_crash_and_different_account(self):
        installs = [self.root / name for name in ("portable one", "安装目录二")]
        for directory in installs:
            directory.mkdir()
            for name in FILES:
                if name.endswith(".py"):
                    shutil.copyfile(Path(ac.HERE) / name, directory / name)
        env = {**os.environ, "CODEX_HOME": str(self.root)}
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        command = [sys.executable, "-X", "utf8", "auto_compact.py"]
        args = ["--trigger", "none", "--poll", "60"]

        def run(*options, home=self.root):
            return subprocess.run(command + list(options), cwd=installs[1], env={**env, "CODEX_HOME": str(home)},
                                  timeout=8, creationflags=flags, capture_output=True, encoding="utf8", check=False)

        with subprocess.Popen(command + args, cwd=installs[0], env=env, creationflags=flags,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as first:
            try:
                deadline = time.monotonic() + 10
                while not ac.monitor_elsewhere():
                    self.assertIsNone(first.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.03)
                conflict = run(*args, "--once")
                self.assertEqual(conflict.returncode, 1, conflict)
                self.assertIn("CODEX_HOME", conflict.stdout)
                self.assertEqual(run("--stop").returncode, 1)
                self.assertEqual(run("--dry-run", "--stop").returncode, 0)
                self.assertEqual(run("--once", "--dry-run").returncode, 0)
                self.assertFalse(list(installs[1].glob("*state.json")))
                self.assertFalse(list(installs[1].glob("*.stop")))
                other = self.root / "other-home"
                (other / "sessions").mkdir(parents=True)
                self.assertEqual(run(*args, "--once", home=other).returncode, 0)
                self.assertIsNone(first.poll())
                self.assertTrue(ac.monitor_elsewhere())
            finally:
                if first.poll() is None:
                    first.kill()
                first.wait(timeout=5)
        self.assertFalse(ac.monitor_elsewhere())
        self.assertEqual(run(*args, "--once").returncode, 0)
        self.assertTrue(list(installs[1].glob("*state.json")))
        self.assertFalse(ac.monitor_elsewhere())
