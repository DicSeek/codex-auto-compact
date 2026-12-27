"""离线状态机测试：用合成 rollout 记录驱动 auto_compact 的状态，检查
  1. 80 轮之前不触发；80 轮且空闲才触发
  2. 触发后看到 compacted -> 计数归零、回到 armed
  3. /compact 被当普通消息回答 -> 先观察，再停手（不重复刷消息）
  4. 窗口上不是目标会话 -> 不动界面
  5. 子代理会话只计数
  6. 状态保存再加载后，计数和相位不变
这里不调用任何真实界面。  用法：python test_state.py
"""
import json
import os
import sys
import tempfile
import time

import auto_compact as ac

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def rec(t, **payload):
    return {"timestamp": "2026-12-13T00:00:00Z", "type": t, "payload": payload}


def msg(role, text=""):
    return rec("response_item", type="message", role=role, content=[{"type": "text", "text": text}])


def started():
    return rec("event_msg", type="task_started", turn_id="t")


def complete(error=None):
    p = {"type": "task_complete", "turn_id": "t"}
    if error:
        p["error"] = {"message": error}
    return rec("event_msg", **p)


def compacted():
    return rec("compacted", window_number=1, replacement_history=[])


class FakeCfg:
    threshold = 80
    hard_cap = 95
    trigger = "ui"
    dry_run = False
    allow_keys = False
    idle_seconds = 0.0
    retry_after = 10.0
    max_attempts = 3
    give_up_retry_after = 100.0
    blocked_retry = 5.0
    stale_busy_seconds = 100.0
    model_prefix = "example/"
    lookback_hours = 0.0
    threads = ()


def main():
    tmp = tempfile.mkdtemp(prefix="cac_test_")
    path = os.path.join(tmp, "rollout-2026-12-13T00-00-00-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl")
    cfg = FakeCfg()
    names = {"aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee": ("thread one", 1)}
    calls = []

    def fake_trigger(st, c, n):
        calls.append(st["thread_id"])
        return st.get("_code", "SELECTED"), "thread one"

    ac.ui_trigger = fake_trigger
    ac.LOG_FILE = os.path.join(tmp, "test.log")   # 不写进真实日志
    st = ac.new_state(path)
    with open(path, "w", encoding="utf-8") as f:
        def w(r):
            f.write(json.dumps(r) + "\n")
            f.flush()          # 守护程序从磁盘读，必须先落盘

        w(rec("session_meta", id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", cwd="X"))
        w(rec("turn_context", model="example/sample-model"))
        # --- 1. 79 条 assistant、会话空闲：不应触发 ---
        for i in range(79):
            w(started())
            w(msg("assistant", f"a{i}"))
            w(complete())
        ac.advance(st)
        ac.decide(st, cfg, names)
        check(st["asst"] == 79 and st["resp"] == 0 and not calls, "79 assistant messages, idle -> no trigger")

        # --- 1b. 第 80 条之后会话仍在忙：不触发 ---
        w(started()); w(msg("assistant", "a79"))
        ac.advance(st)
        ac.decide(st, cfg, names)
        check(st["asst"] == 80 and not calls and st["busy"], "80 reached but turn still running -> no trigger")

        # --- 1c. 空闲后触发 ---
        w(complete())
        ac.advance(st)
        ac.decide(st, cfg, names)
        check(len(calls) == 1 and st["phase"] == "fired", "80 reached and idle -> one trigger, phase=fired")

        # --- 2. 压缩完成：计数归零 ---
        w(compacted())
        ac.advance(st)
        ac.decide(st, cfg, names)
        check(st["asst"] == 0 and st["phase"] == "armed" and st["compacted"] == 1,
              "compacted record -> counter reset to 0, phase=armed")

        # --- 3. 真实 compaction：task_started -> assistant -> compacted ---
        for i in range(80):
            w(started())
            w(msg("assistant", f"b{i}"))
            w(complete())
        ac.advance(st)
        ac.decide(st, cfg, names)
        check(len(calls) == 2 and st["phase"] == "fired", "second epoch reaches 80 -> trigger again")
        w(started()); w(msg("assistant", " ")); w(msg("assistant", "summary")); w(compacted()); w(complete())
        ac.advance(st)
        ac.decide(st, cfg, names)
        check(st["asst"] == 0 and st["phase"] == "armed", "real compaction shape -> counter reset")

        # --- 4. /compact 被当普通消息回答 ---
        for i in range(80):
            w(started())
            w(msg("assistant", f"c{i}"))
            w(complete())
        ac.advance(st)
        ac.decide(st, cfg, names)
        n_before = len(calls)
        check(st["phase"] == "fired", "third epoch reaches 80 -> trigger")
        w(started()); w(msg("user", "/compact")); w(msg("assistant", " ")); w(msg("assistant", "I can't compact"))
        w(complete())
        ac.advance(st)
        ac.decide(st, cfg, names)
        check(st["phase"] == "fired" and st["text_only"] == 1 and len(calls) == n_before,
              "/compact answered as text -> still watching, no immediate retry")
        st["text_only_at"] = time.time() - cfg.retry_after - 1   # 跳过观察期
        ac.decide(st, cfg, names)
        check(st["phase"] == "armed" and st["disarmed"] and len(calls) == n_before,
              "still no compacted after the watch period -> disarmed, no further triggers")
        for i in range(10):
            w(started())
            w(msg("assistant", f"d{i}"))
            w(complete())
        ac.advance(st)
        ac.decide(st, cfg, names)
        check(len(calls) == n_before, "disarmed session keeps counting, never triggers again")

        # --- 5. 窗口上不是目标会话：不动界面 ---
        st2 = ac.new_state(path)
        st2["thread_id"] = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        st2["model"] = "example/sample-model"
        st2["asst"] = 80
        st2["disarmed"] = False
        st2["phase"] = "armed"
        st2["_code"] = "NOT-ON-SCREEN"
        n_before = len(calls)
        ac.decide(st2, cfg, names)
        check(st2["phase"] == "armed" and st2["next_try_at"] > 0, "target not on screen -> blocked, stays armed")
        st2["_code"] = "SELECTED"
        n_before = len(calls)
        ac.decide(st2, cfg, names)
        check(len(calls) == n_before and st2["phase"] == "armed",
              "blocked target is not retried before next_try_at")

        # --- 6. 子代理只计数 ---
        st3 = ac.new_state(path)
        st3["thread_id"] = "sub-1"
        st3["model"] = "example/sample-model"
        st3["parent_thread_id"] = "p"
        st3["asst"] = 90
        st3["phase"] = "armed"
        n_before = len(calls)
        ac.decide(st3, cfg, names)
        check(len(calls) == n_before and st3["phase"] == "armed", "sub-agent session over threshold -> never triggered")

        # --- 7. 子代理 rollout：第二条 session_meta（父会话副本）不得覆盖身份 ---
        sub_path = os.path.join(tmp, "rollout-2026-12-13T00-00-00-11111111-2222-3333-4444-555555555555.jsonl")
        with open(sub_path, "w", encoding="utf-8") as f2:
            f2.write(json.dumps(rec("session_meta", id="11111111-2222-3333-4444-555555555555",
                                    parent_thread_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                                    agent_path="/root/x")) + "\n")
            f2.write(json.dumps(rec("session_meta", id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")) + "\n")
            f2.flush()
        st5 = ac.new_state(sub_path)
        ac.advance(st5)
        check(st5["thread_id"] == "11111111-2222-3333-4444-555555555555"
              and st5["parent_thread_id"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
              and st5["agent_path"] == "/root/x",
              "sub-agent rollout keeps its own identity when the parent session_meta copy follows")
        os.remove(sub_path)

        # --- 8. 保存 / 加载 ---
        saved = {"x": st}
        blob = json.dumps(saved)
        back = json.loads(blob)["x"]
        st4 = ac.new_state(path)
        for k in st4:
            if k in back:
                st4[k] = back[k]
        check(st4["asst"] == st["asst"] and st4["offset"] == st["offset"] and st4["phase"] == st["phase"],
              "state survives save/load unchanged")

    os.remove(path)
    os.remove(ac.LOG_FILE)   # the test's own log; otherwise the temp dir is not empty
    os.rmdir(tmp)
    print("RESULT:", f"{len(FAILS)} FAILED" if FAILS else "PASS")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
