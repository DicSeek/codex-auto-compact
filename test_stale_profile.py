"""A stale port file is harmless only with positive evidence of an ordinary browser."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import codex_profile as profiles


class PlainInstanceTests(unittest.TestCase):
    def setUp(self):
        root = Path.cwd()
        self.web = root / "Codex" / "web" / "Codex"
        self.other = root / "Codex-Account" / "web" / "Codex"
        self.exe = str(root / "OpenAI.Codex_1" / "app" / "ChatGPT.exe")
        self.created_ns = 1_700_000_000_000_000_000
        self.mtime = self.created_ns - 2_000_000_000
        self.row = {"ProcessId": 42, "ExecutablePath": self.exe, "CommandLine": json.dumps([self.exe]),
                    "CreationFileTime": 116444736000000000 + self.created_ns // 100}

    def process(self, pid, *args):
        return dict(self.row, ProcessId=pid, CommandLine=json.dumps([self.exe, *args]))

    def check(self, rows, mtime=None, *, web=None, platform="nt"):
        # Simulate Windows without changing os.name for pathlib on other hosts.
        with patch.object(profiles, "os", SimpleNamespace(name=platform, path=os.path)), \
                patch.object(profiles, "_process_snapshot", return_value=rows), \
                patch.object(profiles, "windows_argv", side_effect=json.loads), \
                patch.object(profiles, "default_web_dir", return_value=self.web):
            return profiles.plain_instance_after(self.web if web is None else web,
                                                 self.mtime if mtime is None else mtime)

    def test_one_plain_browser_ignore_child_other_profile_and_cli(self):
        other = self.process(43, f"--user-data-dir={self.other}", "--remote-debugging-port=0")
        child = self.process(44, "--type=renderer", "--remote-debugging-port=0")
        cli = dict(self.row, ProcessId=45, ExecutablePath=str(Path.cwd() / "bin" / "codex.exe"))
        self.assertEqual(self.check([self.row, other, child, cli]), 42)
        self.assertIsNone(self.check([self.row, other, child, cli], web=self.other))
        self.assertEqual(self.check([self.process(46, "--user-data-dir", str(self.web))]), 46)
        self.assertIsNone(self.check([other, child, cli]))
        self.assertIsNone(self.check([self.row], platform="posix"))

    def test_all_competing_instances_count(self):
        for competitor in (self.row, self.process(43), self.process(43, "--remote-debugging-port=0"),
                           dict(self.row, ProcessId=43, CreationFileTime=0)):
            with self.subTest(competitor=competitor):
                self.assertIsNone(self.check([self.row, competitor]))

    def test_debug_switches_and_ambiguous_command_lines(self):
        for flag in ("--remote-debugging-port=0", "--Remote-Debugging-Address=127.0.0.1",
                     "--remote-debugging-pipe", "/remote-debugging-port=123", "-remote-debugging-port",
                     "--user-data-dir=relative", "--user-data-dir", "/user-data-dir=unknown", "-type=renderer"):
            with self.subTest(flag=flag):
                self.assertIsNone(self.check([self.process(42, flag)]))
        duplicate = self.process(42, f"--user-data-dir={self.web}", f"--user-data-dir={self.other}")
        self.assertIsNone(self.check([duplicate]))

    def test_timestamp_order_and_precision_margin(self):
        for value in (True, -1, 0, "invalid", self.created_ns + 100, self.created_ns, self.created_ns - 1_000_000_000):
            with self.subTest(mtime=value):
                self.assertIsNone(self.check([self.row], value))
        self.assertEqual(self.check([self.row], self.created_ns - 1_000_000_001), 42)
        for value in (None, True, "unknown", -1, 10**19):
            with self.subTest(started=value):
                self.assertIsNone(self.check([dict(self.row, CreationFileTime=value)]))

    def test_missing_or_invalid_metadata(self):
        for field in self.row:
            with self.subTest(field=field):
                self.assertIsNone(self.check([{k: v for k, v in self.row.items() if k != field}]))
        for value in (True, -1, 0, 2**32):
            self.assertIsNone(self.check([dict(self.row, ProcessId=value)]))
        self.assertIsNone(self.check([dict(self.row, CommandLine=json.dumps(["wrong.exe"]))]))
        self.assertIsNone(self.check([self.row], web="relative"))
        self.assertIsNone(self.check([self.row, {"ProcessId": 43}]))
        self.assertIsNone(self.check([]))

    def test_windows_query_failure(self):
        for error in (OSError(), ValueError(), subprocess.TimeoutExpired("powershell", 8)):
            with patch.object(profiles, "os", SimpleNamespace(name="nt", path=os.path)), \
                    patch.object(profiles, "windows_query", side_effect=error):
                self.assertIsNone(profiles.plain_instance_after(self.web, self.mtime))


if __name__ == "__main__":
    unittest.main()
