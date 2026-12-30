"""Regression cases for switching an ordinary, restarted main window to UIA."""
import os
import time
import unittest
from unittest.mock import patch

import auto_compact as ac
import cdp_compact as cdp
import control_panel as panel
from test_regressions import OTHER, TID, USAGE
from test_reliability import IsolatedMonitor
from test_state import compacted, complete, rec, started


@unittest.skipUnless(os.name == "nt", "Windows desktop only")
class RestartChannelTests(IsolatedMonitor):
    def setUp(self):
        super().setUp()
        self.web = ac.PROFILE.web_dir
        self.web.mkdir(parents=True)
        self.port_file = self.web / cdp.DISCOVERY_FILE
        self.port_file.write_text(f"35221\n/devtools/browser/{OTHER}", encoding="ascii")
        self.cfg = ac.parse_args(panel.options(dict(panel.DEFAULTS, threshold_mode="count", idle=0)))
        self.states = {}
        for ctx in [patch.object(ac, "_plain_check", None), patch.object(ac.app_server, "probe", return_value=set()),
                    patch.object(ac, "plain_instance_after", return_value=89), patch.object(cdp, "refused", return_value=True),
                    patch.object(cdp, "execute", side_effect=AssertionError("unexpected CDP mutation"))]:
            ctx.start()
            self.addCleanup(ctx.stop)

    def scan(self):
        active, failed = ac.scan_once(self.states, self.cfg, self.names, persist=True)
        self.assertFalse(failed)
        return active[str(self.path)]

    def test_only_verified_stale_handshake_allows_automatic_navigation(self):
        cfg, label = ac.channel_status(self.cfg)
        self.assertEqual(cfg.trigger, "ui")
        self.assertEqual(cfg.plain[1], 89)
        self.assertTrue(ac.auto_switch(cfg))
        self.assertIn("旧端口", label)
        for args in (["--trigger", "cdp"], ["--once"], ["--dry-run"], ["--trigger", "none"]):
            self.assertNotEqual(ac.channel_config(ac.parse_args(args)).trigger, "ui")
        for pid, refused in ((None, True), (89, False)):
            with patch.object(ac, "_plain_check", None), patch.object(ac, "plain_instance_after", return_value=pid), \
                    patch.object(cdp, "refused", return_value=refused):
                self.assertEqual(ac.channel_config(self.cfg).trigger, "cdp")

    def test_real_low_token_fraction_still_fires_at_80_once_and_waits_for_record(self):
        self.add(*([USAGE] * 78), rec("event_msg", type="token_count", info={
            "model_context_window": 950000, "last_token_usage": {"total_tokens": 174534}}))
        self.assertEqual(self.scan()["resp"], 79)
        self.ui.assert_not_called()
        self.add(rec("token_usage_record", usage={"total_tokens": 174600}))
        self.ui.side_effect = [("OPENING-THREAD", ""), ("SELECTED-KEYS", self.names[TID][0])]
        st = self.scan()
        self.assertEqual(st["resp"], 80)
        self.assertLess(ac.policy.ratio(st), 20)
        self.assertEqual(st["blocked_note"], "OPENING-THREAD")
        self.assertIn("-SwitchThread", self.ui.call_args.args[0])
        self.assertEqual(self.ui.call_args.kwargs["plain"][1], 89)
        st["next_try_at"] = 0
        self.assertEqual(self.scan()["phase"], "fired")
        self.assertEqual(self.scan()["compacted"], 0)
        self.add(compacted())
        self.assertEqual(self.scan()["resp"], 0)
        self.assertEqual(st["compacted"], 1)
        self.assertEqual(self.ui.call_count, 2)

    def test_previously_selected_or_switched_cdp_thread_cannot_replay_via_ui(self):
        self.add(*([USAGE] * 95))
        for changes in ({"cdp_switched": True}, {"phase": "fired", "fired_via": "cdp"}, {"phase": "fired"}):
            st = self.read()
            st.update(changes)
            self.states[str(self.path)] = st
            self.assertEqual(self.scan()["blocked_note"], "CDP-UNAVAILABLE")
            self.ui.assert_not_called()

    def test_only_a_proven_unstarted_idle_selection_is_released_after_restart(self):
        self.add(started(), *([USAGE] * 93), complete())
        st = self.read()
        st.update(phase="fired", cdp_switched=True, fired_offset=st["offset"], attempts=1,
                  no_effect_logged=True, blocked_note="CDP-UNAVAILABLE", fired_at=time.time()-1800)
        resolved = ac.channel_config(self.cfg)
        with patch.object(ac, "plain_instance_after", return_value=None):
            ac.recover_unstarted_idle(st, resolved)
            self.assertEqual(st["phase"], "fired")
        for change in ({"stop_used": True}, {"resume_stage": "confirming"}, {"last_failure": "INTERRUPTED"},
                       {"fired_offset": st["offset"] - 1}, {"fired_at": time.time() - 30}, {"pending_compact": True},
                       {"fired_via": "native"}, {"no_effect_logged": False}, {"last_turn_id": "changed"}):
            blocked = dict(st, **change)
            ac.recover_unstarted_idle(blocked, resolved)
            self.assertEqual(blocked, dict(st, **change))
        self.states[str(self.path)] = st
        self.ui.side_effect = [("SELECTED-KEYS", self.names[TID][0])]
        self.assertEqual(self.scan()["fired_via"], "ui")
        self.assertEqual(self.scan()["attempts"], 2)
        self.ui.assert_called_once()
        self.assertEqual(self.ui.call_args.args[0][:2], ["-Action", "Compact"])

    def test_replaced_port_is_not_cached(self):
        with patch.object(ac, "plain_instance_after", return_value=89) as check:
            self.assertEqual(ac.channel_config(self.cfg).trigger, "ui")
            self.assertEqual(ac.channel_config(self.cfg).trigger, "ui")
            check.assert_called_once()
            self.port_file.write_text(f"35222\n/devtools/browser/{TID}", encoding="ascii")
            check.return_value = None
            self.assertEqual(ac.channel_config(self.cfg).trigger, "cdp")
            self.assertEqual(check.call_count, 2)


if __name__ == "__main__":
    unittest.main()
