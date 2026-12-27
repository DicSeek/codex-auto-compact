"""Read-only reference counter for offline regression tests."""
import glob
import json
import os

from auto_compact import CODEX_DIR


def rollout_path(tid):
    hits = glob.glob(os.path.join(CODEX_DIR, "sessions", "**", f"*{tid}.jsonl"), recursive=True)
    return hits[0] if hits else None


def rollout_stats(tid):
    fp = rollout_path(tid)
    if not fp:
        return None
    n_resp = n_compacted = n_asst = 0
    since_compaction = 0
    with open(fp, "rb") as f:
        for line in f:
            if not line.endswith(b"\n"):
                break
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(rec, dict) or not isinstance(rec.get("payload"), dict):
                continue
            t = rec.get("type")
            p = rec["payload"]
            if t == "token_usage_record":
                n_resp += 1
                since_compaction += 1
            elif t == "compacted":
                n_compacted += 1
                since_compaction = 0
            elif t == "response_item" and p.get("type") == "message" and p.get("role") == "assistant":
                n_asst += 1
    return {"file": fp, "responses": n_resp, "compacted": n_compacted,
            "responses_since_last_compaction": since_compaction, "assistant_msgs": n_asst}
