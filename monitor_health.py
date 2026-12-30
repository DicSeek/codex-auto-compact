"""Read the two local log generations. All exported statistics are aggregate counts only."""
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

LINE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] ([A-Z-]+)\b(.*)")
THREAD = re.compile(r"\bthread=([a-f0-9-]{36})\b", re.IGNORECASE)
BLOCK = re.compile(r"\b(?:action=\w+\s+)?([A-Z][A-Z-]+)(?:\s|$)")


def summary(log_path, *, since_version="", since=""):
    running = not since_version
    version = ""
    pending = {}
    blocked = {}
    counts, reasons, episodes = Counter(), Counter(), Counter()
    days = defaultdict(Counter)
    durations = []
    errors = 0
    handoffs = set()
    resume_waits = []
    for filename in (str(log_path) + ".1", log_path):
        try:
            src = Path(filename).open(encoding="utf-8-sig", errors="replace")  # noqa: SIM115 - context entered below
        except FileNotFoundError:
            continue
        except OSError:
            errors += 1
            continue
        with src:
            for raw in src:
                match = LINE.match(raw)
                if not match:
                    continue
                stamp, event, body = match.groups()
                if event == "START":
                    found = re.search(r"\bversion=([\w.-]+)", body)
                    version = found[1] if found else ""
                    running |= version == since_version
                if not running or (since and stamp[:10] < since):
                    continue
                thread = THREAD.search(body)
                if not thread:
                    continue
                try:
                    moment = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    continue
                tid = thread[1].lower()
                day = stamp[:10]
                row = days[day]
                if event == "BLOCKED":
                    reason = BLOCK.search(body)
                    code = reason[1] if reason else "UNKNOWN"
                    reasons[code] += 1
                    row["blocked_records"] += 1
                    if blocked.get(tid) != code:
                        episodes[code] += 1
                    blocked[tid] = code
                    continue
                if event in ("FIRED", "COMPACTED", "INTERRUPT-REQUESTED", "RESUME-REQUESTED", "RESUMED", "RESUME-END"):
                    blocked.pop(tid, None)
                if event in ("FIRED", "MENU-CHECK", "TRIGGER-FAILED"):
                    if tid in pending:
                        days[pending.pop(tid)[0]]["unconfirmed"] += 1
                    row["requests"] += 1
                    if event == "TRIGGER-FAILED":
                        row["failed"] += 1
                    else:
                        pending[tid] = (day, moment)
                elif event == "COMPACTED":
                    request = pending.pop(tid, None)
                    if request:
                        start_day, start = request
                        elapsed = (moment - start).total_seconds()
                        if 0 <= elapsed <= 86400:
                            days[start_day]["confirmed"] += 1
                            durations.append(elapsed)
                            if tid in handoffs:
                                resume_waits.append(elapsed)
                        else:
                            days[start_day]["unconfirmed"] += 1
                    else:
                        counts["unattributed_compactions"] += 1
                    handoffs.discard(tid)
                elif event in ("RESUME-HOLD", "COMPACT-ABORTED"):
                    counts["manual_holds"] += 1
                    if re.search(r"\baction=Resume(?:Goal)? code=(?:ACTION-UNCERTAIN|SCRIPT-TIMEOUT)\b", body):
                        # A late matching rollout can still prove delivery, even without a positive reply.
                        counts["resume_uncertain"] += 1
                    if tid in pending:
                        key = "failed" if event == "COMPACT-ABORTED" else "unconfirmed"
                        days[pending.pop(tid)[0]][key] += 1
                    elif "action=Compact" in body:
                        row["requests"] += 1
                        row["unconfirmed" if "UNCERTAIN" in body else "failed"] += 1
                    handoffs.discard(tid)
                elif event == "INTERRUPT-REQUESTED":
                    counts["interrupt_requested"] += 1
                elif event == "INTERRUPTED":
                    counts["interrupted"] += 1
                    handoffs.add(tid)
                elif event == "WORKSPACE-RECOVERY":
                    handoffs.add(tid)
                elif event == "RESUME-END":
                    handoffs.discard(tid)
                elif event == "RESUME-REQUESTED":
                    counts["resume_requested"] += 1
                elif event == "RESUME-DELIVERED":
                    counts["delivered"] += 1
                elif event == "RESUME-UNCONFIRMED":
                    counts["delivery_unconfirmed"] += 1
                elif event == "RESUMED":
                    key = "execution_observed" if version.startswith("2.") or "实际执行" in body else "legacy_resumed"
                    counts[key] += 1
                elif event == "PROGRESS" and "status=evidence" in body:
                    counts["evidence"] += 1
                elif event == "PROGRESS" and "status=review" in body:
                    counts["review"] += 1
                elif event == "URGENT":
                    counts["urgent"] += 1
                elif event in ("ALERT", "READ-ERROR"):
                    row["alerts" if event == "ALERT" else "read_errors"] += 1
    for start_day, _ in pending.values():
        days[start_day]["pending"] += 1
    keys = ("requests", "confirmed", "failed", "unconfirmed", "pending", "blocked_records", "alerts", "read_errors")
    result = {key: sum(day[key] for day in days.values()) for key in keys}
    result.update({key: counts[key] for key in ("interrupt_requested", "interrupted", "resume_requested", "delivered",
                                               "legacy_resumed", "execution_observed", "evidence", "urgent",
                                               "resume_uncertain", "delivery_unconfirmed", "review", "manual_holds",
                                               "unattributed_compactions")})
    result.update(success_percent=round(100 * result["confirmed"] / result["requests"], 2) if result["requests"] else None,
                  mean_seconds=round(sum(durations) / len(durations), 2) if durations else None,
                  max_seconds=max(durations, default=None), max_handoff_seconds=max(resume_waits, default=None),
                  blocked_by_reason=dict(reasons), blocked_episodes=dict(episodes), log_read_errors=errors,
                  daily={day: {k: stats[k] for k in keys} for day, stats in sorted(days.items()) if stats},
                  since_version_found=running)
    return result


def describe(stats):
    def fmt(key, unit=""):
        val = stats[key]
        return "—" if val is None else f"{val:g}{unit}"

    rows = [f"已确认压缩 {stats['confirmed']} / {stats['requests']}    确认率 {fmt('success_percent', '%')}",
            f"平均耗时 {fmt('mean_seconds', ' 秒')}    最长 {fmt('max_seconds', ' 秒')}",
            f"失败 {stats['failed']}    结果不明 {stats['unconfirmed']}    待确认 {stats['pending']}",
            f"已确认中断 {stats['interrupted']} / {stats['interrupt_requested']}    紧急提醒 {stats['urgent']}",
            f"请求接续 {stats['resume_requested']}    提交时结果不明 {stats['resume_uncertain']}",
            f"已送达 {stats['delivered']}    未匹配送达 {stats['delivery_unconfirmed']}",
            f"已执行 {stats['execution_observed']}    有结果证据 {stats['evidence']}    需核对 {stats['review']}",
            f"旧版接续记录 {stats['legacy_resumed']}    交接压缩最长 {fmt('max_handoff_seconds', ' 秒')}",
            f"阻塞记录 {stats['blocked_records']} 条    读取异常 {stats['read_errors']}    告警 {stats['alerts']}",
            "阻塞复查可能重复。确认率分母包括失败、待确认和结果不明的请求。"]
    if stats["blocked_by_reason"]:
        rows.append("  ".join(f"{k} × {v}" for k, v in Counter(stats["blocked_by_reason"]).most_common(5)))
    if stats["daily"]:
        rows.extend(["", "最近 7 个有记录的日期    确认/请求    失败    阻塞记录"])
        for day, entry in list(stats["daily"].items())[-7:]:
            rows.append(f"{day}      {entry['confirmed']}/{entry['requests']}          {entry['failed']}          {entry['blocked_records']}")
    if stats["log_read_errors"] or not stats["since_version_found"]:
        rows.append("日志读取不完整或未找到指定版本的启动记录。")
    return "\n".join(rows)

