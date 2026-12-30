"""Offline soak tests. Scale with CAC_STRESS_THREADS, CAC_STRESS_WAVES or CAC_SOAK_SECONDS."""
import os
import time
from collections import Counter
from pathlib import Path
from threading import Event, Lock
from unittest.mock import patch

import app_server
import auto_compact as ac
import compact_policy as policy
from test_handoff import tool
from test_regressions import TID, USAGE, encode
from test_reliability import IsolatedMonitor, header
from test_resume import event
from test_state import compacted, msg


def append(path, *records):
    with path.open("ab") as dst:
        dst.write(encode(*records))


class EnduranceTests(IsolatedMonitor):
    def profiles(self, count):
        paths = {TID: self.path}
        for i in range(1, count):
            tid = f"{i:08x}-1234-4333-8000-112233445566"
            directory = self.sessions / str(i % 7)
            directory.mkdir(exist_ok=True)
            path = directory / f"rollout-{tid}.jsonl"
            path.write_bytes(header(tid))
            paths[tid] = path
        return paths

    def test_continuous_incremental_monitor_and_restart(self):
        duration = max(0, float(os.getenv("CAC_SOAK_SECONDS", "0")))
        paths = self.profiles(64)
        expected = {tid: int(tid == TID) for tid in paths}
        started = time.monotonic()
        scans = 0
        cancel = Event()

        def observe(active, failed, dirty):
            nonlocal scans
            self.assertFalse(failed or dirty)
            self.assertEqual({s["thread_id"]: s["resp"] for s in active.values()}, expected)
            scans += 1
            elapsed = time.monotonic() - started
            if duration and scans % 60 == 0:
                print(f"soak {elapsed:.1f}s  scans={scans}  events={sum(expected.values())}", flush=True)
            if scans >= 12 and elapsed >= duration:
                cancel.set()
                return
            for index, (tid, path) in enumerate(paths.items()):
                if (index + scans) % 4 == 0:
                    append(path, USAGE)
                    expected[tid] += 1

        with patch.object(ac, "say", lambda _: None), patch.object(ac.app_server, "probe") as probe:
            result = ac.main(["--trigger", "none", "--poll", "2" if duration else "0.01"],
                             on_scan=observe, cancel=cancel)
            self.assertEqual(result, 0)
            self.assertFalse(ac.owns_monitor())
            self.assertEqual(ac.main(["--trigger", "none", "--once"]), 0)
            self.assertEqual({s["thread_id"]: s["resp"] for s in ac.load_states().values()}, expected)
            probe.assert_not_called()
        self.ui.assert_not_called()
        if duration:
            print(f"SOAK PASS  elapsed={time.monotonic()-started:.1f}s  scans={scans}  "
                  f"sessions={len(paths)}  events={sum(expected.values())}", flush=True)

    def test_month_of_handoffs_with_disconnects_partial_records_and_restarts(self):
        """Advance virtual time for 30 days. Reload the saved cursor before every single scan."""
        count = max(12, int(os.getenv("CAC_STRESS_THREADS", "12")))
        waves = max(2, int(os.getenv("CAC_STRESS_WAVES", "2")))
        paths = self.profiles(count)
        order = {tid: i for i, tid in enumerate(paths)}
        cfg = ac.parse_args(["--trigger", "native", "--threshold-mode", "count", "--threshold", "3",
                             "--resume-after-compact", "--native-workers", "8", "--tool-grace", "0",
                             "--lookback-hours", "1000", "--idle-seconds", "0"])
        self.assertTrue(ac.acquire_lock())
        self.addCleanup(ac.release_lock)
        accepted, disconnected = Counter(), set()
        lost_ack, errors = set(), []
        lock = Lock()
        partial = {}
        started = time.monotonic()
        epoch = time.time() + 10
        scans = 0

        def execute(home, st, action, message, guard, **kwargs):
            tid = st["thread_id"]
            key = (wave, tid, action)
            path = paths[tid]
            index = order[tid]
            binding = "native:" + policy.digest(f"client-{wave}-{tid}")
            with lock:
                if guard() or st["resume_title"] not in ("", binding) or home != str(self.root):
                    errors.append((key, "identity changed"))
                if index % 4 == 0 and key not in disconnected:
                    disconnected.add(key)
                    return app_server.Result("NATIVE-UNAVAILABLE")
                accepted[key] += 1
                if accepted[key] != 1:
                    errors.append((key, "duplicate"))
            if action == "Stop":
                append(path, event("turn_aborted", st["turn_id"], reason="interrupted"))
                return app_server.Result("STOP-REQUESTED-UI", binding)
            if action == "Compact":
                turn = f"compact-{wave}"
                append(path, event("task_started", turn), compacted(), event("task_complete", turn))
                return app_server.Result("SELECTED", binding)
            if action != "Resume" or len(message.splitlines()) != 1 or "接续检查点" not in message:
                errors.append((key, "invalid send"))
            turn = f"resume-{wave}"
            rows = [event("task_started", turn), msg("user", message), USAGE,
                    *tool("write", {"exit_code": int(index % 7 == 0)}), *tool("list", "ok", "list_dir"),
                    event("task_complete", turn)]
            data = encode(*rows)
            with path.open("ab") as target:
                target.write(data[:-4] if index % 3 == 0 else data)
            with lock:
                if index % 3 == 0:
                    partial[path] = data[-4:]
                if index % 5 == 0:
                    lost_ack.add(key)
                    raise TimeoutError("reply lost after submission")
            return app_server.Result("RESUME-REQUESTED", binding, turn)

        with patch.object(ac.app_server, "execute", execute), patch.object(ac, "say", lambda _: None), \
                patch.object(ac.time, "time") as clock:
            for wave in range(waves):
                clock.return_value = epoch + wave * 30 * 86400 / (waves - 1)
                for path in paths.values():
                    append(path, event("task_started", f"task-{wave}", turn_attribution={"turn_trigger": "composer"}),
                           msg("user", "private request"), *tool("first", "ok", "list_dir"), USAGE, USAGE, USAGE)
                for _ in range(count * 3 + 18):
                    scans += 1
                    clock.return_value += 6
                    states = ac.load_states()
                    pending, partial = partial, {}
                    before = len(lost_ack)
                    active, failed = ac.scan_once(states, cfg, {}, persist=True)
                    self.assertEqual(failed, len(lost_ack) > before)
                    self.assertEqual(len(active), count)
                    self.assertFalse(errors, errors[:2])
                    self.assertTrue(ac.save_states(states))
                    for path, rest in pending.items():
                        self.assertLess(states[str(path)]["offset"], path.stat().st_size)
                        with path.open("ab") as target:
                            target.write(rest)
                    if all(st["compacted"] == wave + 1 and st["verification"] in ("review", "evidence")
                           and not st["busy"] for st in active.values()):
                        break
                else:
                    self.fail(str(Counter((st["resume_stage"], st["verification"], st["last_failure"])
                                          for st in states.values())))
                for st in states.values():
                    failed_write = order[st["thread_id"]] % 7 == 0
                    self.assertEqual(st["verification"], "review" if failed_write else "evidence")
                    self.assertTrue(st["verify_user_seen"] and st["resume_confirmed"])
                    self.assertEqual(st["verify_progress"], 1 if failed_write else 2)
        self.assertEqual(len(accepted), waves * count * 3)
        self.assertEqual(set(accepted.values()), {1})
        self.assertNotIn("private request", Path(ac.STATE_FILE).read_text(encoding="utf8"))
        self.ui.assert_not_called()
        if count > 12 or waves > 2:
            print(f"STRESS PASS  virtual_days=30  sessions={count}  cycles={waves*count}  scans={scans}  "
                  f"operations={len(accepted)}  disconnects={len(disconnected)}  lost_replies={len(lost_ack)}  "
                  f"elapsed={time.monotonic()-started:.2f}s", flush=True)
