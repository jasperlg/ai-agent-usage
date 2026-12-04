#!/usr/bin/env python3
"""
Agent time and threads from T3 Code's local state database, one record per day.

  python3 scripts/agent_time.py            # print a summary per day
  python3 scripts/agent_time.py --json     # print the day records

T3 Code stores every agent turn with its start and end time, and every thread
with who created it. This turns that into one value per local calendar day:

  secs      agent-seconds per agent, every turn added up (parallel turns count twice)
  busy      seconds with at least one turn running, per agent and "all"
  peak      most turns running at the same moment, per agent and "all"
  ranges    per agent and "all", the busy minutes as merged [first, end) ranges
  slots     the peak per 5-minute slot over all agents, one base-36 digit each
            The page needs these two to combine machines: two machines' busy time
            overlaps, so their union is not the sum of their totals.
  threads   threads created that day per agent: by the user, launched by an agent
            as a new top-level thread, or a subagent or delegated child
  projects  agent-seconds per T3 project and agent

publish.py saves these to the shared page next to the token usage. The database
is opened read-only. Set T3_STATE_DB when it is not in ~/.t3/userdata/.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

AGENTS = {"claudeAgent": "claude", "codex": "codex"}
STALE = timedelta(hours=12)        # a "running" turn this old was orphaned by a crash or restart
CAP_UNFINISHED = timedelta(hours=2)  # failed, cancelled or interrupted turns rarely mean real work past this


def db_path() -> Path:
    return Path(os.environ.get("T3_STATE_DB") or Path.home() / ".t3" / "userdata" / "statev2.sqlite")


def parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()


def read_db(path: Path) -> tuple[list, list]:
    """Turns as (agent, start, end, project) and threads as (created, agent, origin)."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        projects = {pid: title for pid, title in con.execute("select project_id, title from projection_projects")}
    except sqlite3.Error:
        projects = {}
    thread_project = {tid: pid for tid, pid in con.execute(
        "select thread_id, project_id from orchestration_v2_projection_threads")}
    now = datetime.now().astimezone()
    turns = []
    for tid, provider, status, start, end in con.execute(
            """select t.thread_id, coalesce(p.provider, ''), t.status, t.started_at, t.completed_at
               from orchestration_v2_projection_provider_turns t
               left join orchestration_v2_projection_provider_threads p using (provider_thread_id)
               where t.started_at is not null"""):
        agent = AGENTS.get(provider)
        if not agent:
            continue
        s = parse(start)
        if end is None:
            if status != "running" or now - s > STALE:
                continue
            e = now
        else:
            e = parse(end)
        if status in ("failed", "cancelled", "interrupted") and e - s > CAP_UNFINISHED:
            e = s + CAP_UNFINISHED
        if e > s:
            turns.append((agent, s, e, projects.get(thread_project.get(tid), "other")))
    threads = []
    for (payload,) in con.execute("select payload_json from orchestration_v2_projection_threads"):
        t = json.loads(payload)
        if not t.get("createdAt"):
            continue
        lineage = t.get("lineage") or {}
        origin = ("you" if t.get("createdBy") == "user"
                  else "sub" if lineage.get("relationshipToParent") == "subagent" else "launched")
        agent = AGENTS.get(t.get("providerInstanceId") or "", "claude")
        threads.append((parse(t["createdAt"]), agent, origin))
    con.close()
    return turns, threads


def split_by_day(s: datetime, e: datetime):
    while s < e:
        midnight = (s + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        cut = min(e, midnight)
        yield s.date().isoformat(), s, cut
        s = cut


def profile(spans: list[tuple[float, float]]) -> tuple[int, int, list, str]:
    """Exact union seconds and peak, plus the compact shapes the page combines machines with.

    spans are (start, end) in seconds since local midnight, all within one day.
    Returns the busy minutes as merged [first, last + 1] minute ranges, and the
    peak per 5-minute slot as a 288-character base-36 string."""
    events = sorted([(s, 1) for s, _ in spans] + [(e, -1) for _, e in spans], key=lambda x: (x[0], x[1]))
    slots = [0] * 288
    count, last, total, peak = 0, 0.0, 0.0, 0
    for t, d in events:
        if count > 0 and t > last:
            total += t - last
        count += d
        last = t
        peak = max(peak, count)
        if count > 0:
            k = min(287, int(t // 300))
            slots[k] = max(slots[k], count)
    for s, e in spans:                       # a slot a turn runs through keeps at least its count
        for k in range(int(s // 300), min(288, int((e - 1e-9) // 300) + 1)):
            slots[k] = max(slots[k], 1)
    ranges: list[list[int]] = []
    for s, e in sorted(spans):
        a, b = int(s // 60), min(1440, -int(-e // 60))
        if ranges and a <= ranges[-1][1]:
            ranges[-1][1] = max(ranges[-1][1], b)
        else:
            ranges.append([a, b])
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    return round(total), peak, ranges, "".join(digits[min(35, n)] for n in slots).rstrip("0")


def day_records(machine: str, path: Path | None = None) -> dict[str, dict]:
    path = path or db_path()
    if not path.exists():
        return {}
    turns, threads = read_db(path)
    spans = defaultdict(lambda: defaultdict(list))       # date -> agent -> [(start, end)]
    secs = defaultdict(lambda: defaultdict(float))
    projects = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
    for agent, s, e, project in turns:
        for date, a, b in split_by_day(s, e):
            midnight = a.replace(hour=0, minute=0, second=0, microsecond=0)
            span = ((a - midnight).total_seconds(), (b - midnight).total_seconds())
            spans[date][agent].append(span)
            spans[date]["all"].append(span)
            secs[date][agent] += (b - a).total_seconds()
            projects[date][project][agent] += (b - a).total_seconds()
    counts = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    for created, agent, origin in threads:
        counts[created.date().isoformat()][agent][origin] += 1

    days = {}
    for date in sorted(set(spans) | set(counts)):
        value = {"v": 1, "machine": machine, "date": date,
                 "secs": {a: round(v) for a, v in sorted(secs[date].items())},
                 "busy": {}, "peak": {}, "ranges": {}, "slots": "",
                 "threads": {a: dict(sorted(o.items())) for a, o in sorted(counts[date].items())},
                 "projects": {p: {a: round(v) for a, v in sorted(by.items())}
                              for p, by in sorted(projects[date].items())}}
        for agent, agent_spans in sorted(spans[date].items()):
            total, peak, ranges, slots = profile(agent_spans)
            value["busy"][agent], value["peak"][agent], value["ranges"][agent] = total, peak, ranges
            if agent == "all":
                value["slots"] = slots
        days[date] = value
    return days


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true", help="print the day records")
    ap.add_argument("--machine", default="local")
    args = ap.parse_args()
    days = day_records(args.machine)
    if args.json:
        print(json.dumps(days, indent=1))
        return
    if not days:
        print(f"  no T3 Code database at {db_path()}")
        return
    for date, d in days.items():
        hours = sum(d["secs"].values()) / 3600
        you = sum(o.get("you", 0) for o in d["threads"].values())
        size = len(json.dumps(d, separators=(",", ":")))
        print(f"  {date}  {hours:5.1f} agent h  {d['busy'].get('all', 0) / 3600:4.1f} h busy  "
              f"peak {d['peak'].get('all', 0):2}  {you:3} threads by you  {size:6,} bytes")


if __name__ == "__main__":
    main()
