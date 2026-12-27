"""用真实历史 rollout 核对计数口径：重放文件，报告
  - 第一次达到阈值时的行号与计数
  - 每次真实超限（task_complete 带 session_turn_limit_exceeded）时的计数
  - 每条 compacted 记录之后的计数是否归零
用法：python verify_count.py <rollout.jsonl> [threshold]
"""
import argparse
import json
import sys

from auto_compact import LIMIT_MARK, apply, new_state, turn_count


def main(argv=None):
    parser = argparse.ArgumentParser(description="重放会话记录，核对各次压缩前后的计数")
    parser.add_argument("path")
    parser.add_argument("threshold", type=int, nargs="?", default=80)
    args = parser.parse_args(argv)
    if args.threshold < 1:
        parser.error("threshold must be positive")
    st = new_state(args.path)
    crossed = False
    with open(args.path, "rb") as f:
        for i, line in enumerate(f, 1):
            if not line.endswith(b"\n"):
                break
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(rec, dict) or not isinstance(rec.get("payload"), dict):
                continue
            apply(st, rec)
            p = rec["payload"]
            if not crossed and turn_count(st) >= args.threshold:
                crossed = True
                print(f"row {i}: first reaches threshold {args.threshold} -> "
                      f"asst={st['asst']} resp={st['resp']} busy={st['busy']}")
            if rec.get("type") == "compacted":
                crossed = False
                print(f"row {i}: COMPACTED window={p.get('window_number')} -> "
                      f"counters reset (asst={st['asst']} resp={st['resp']})")
            if (rec.get("type") == "event_msg" and p.get("type") in ("task_complete", "turn_aborted")
                    and LIMIT_MARK in str(p.get("error") or "")):
                print(f"row {i}: LIMIT ERROR -> asst={st['asst']} resp={st['resp']} busy={st['busy']}")
    print(f"end of file: thread={st['thread_id']} model={st['model']} asst={st['asst']} "
          f"resp={st['resp']} compacted={st['compacted']} busy={st['busy']}")


if __name__ == "__main__":
    try:
        main()
    except OSError as exc:
        sys.exit(str(exc))
