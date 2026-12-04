"""Run with python3 -m unittest discover -s scripts -p 'test_*.py'."""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import agent_time


def utc(local: str) -> str:
    """A local wall-clock time as the UTC timestamp T3 Code stores."""
    from datetime import timezone
    return datetime.fromisoformat(local).astimezone().astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class ProfileTests(unittest.TestCase):
    def test_overlapping_turns_count_once_for_busy_time_and_twice_for_the_peak(self):
        busy, peak, ranges, slots = agent_time.profile([(600.0, 1200.0), (900.0, 1500.0), (3600.0, 3630.0)])
        self.assertEqual((busy, peak), (930, 2))
        self.assertEqual(ranges, [[10, 25], [60, 61]])
        self.assertEqual(slots[2:5], "121")
        self.assertEqual(slots[12], "1")


class DayRecordTests(unittest.TestCase):
    def test_turns_split_at_midnight_and_threads_count_by_origin(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "statev2.sqlite"
            con = sqlite3.connect(path)
            con.executescript("""
              create table projection_projects (project_id text, title text);
              create table orchestration_v2_projection_threads (thread_id text, project_id text, payload_json text);
              create table orchestration_v2_projection_provider_threads (provider_thread_id text, provider text);
              create table orchestration_v2_projection_provider_turns (thread_id text, provider_thread_id text,
                status text, started_at text, completed_at text);
              insert into projection_projects values ('p1', 'cutroom');
              insert into orchestration_v2_projection_provider_threads values ('pt1', 'claudeAgent'), ('pt2', 'codex');
            """)
            threads = [("t1", {"createdBy": "user", "lineage": {}}),
                       ("t2", {"createdBy": "agent", "lineage": {"relationshipToParent": "subagent"}}),
                       ("t3", {"createdBy": "agent", "lineage": None, "providerInstanceId": "codex"})]
            for tid, extra in threads:
                payload = {"createdAt": utc("2026-11-30T09:00:00"), "providerInstanceId": "claudeAgent", **extra}
                con.execute("insert into orchestration_v2_projection_threads values (?, 'p1', ?)", (tid, json.dumps(payload)))
            con.executemany("insert into orchestration_v2_projection_provider_turns values (?, ?, ?, ?, ?)", [
                ("t1", "pt1", "completed", utc("2026-11-30T23:30:00"), utc("2026-12-01T00:30:00")),
                ("t3", "pt2", "completed", utc("2026-11-30T10:00:00"), utc("2026-11-30T10:10:00")),
                ("t1", "pt1", "failed", utc("2026-11-30T12:00:00"), utc("2026-11-30T18:00:00")),
                ("t1", "pt1", "running", utc("2026-11-20T12:00:00"), None),
            ])
            con.commit()
            con.close()
            days = agent_time.day_records("devbox", path)
        self.assertEqual(sorted(days), ["2026-11-30", "2026-12-01"])
        nov = days["2026-11-30"]
        self.assertEqual(nov["secs"], {"claude": 1800 + 7200, "codex": 600})   # failed turn capped at 2 h
        self.assertEqual(days["2026-12-01"]["secs"], {"claude": 1800})
        self.assertEqual(nov["threads"], {"claude": {"sub": 1, "you": 1}, "codex": {"launched": 1}})
        self.assertEqual(nov["projects"], {"cutroom": {"claude": 9000, "codex": 600}})
        self.assertEqual(nov["peak"]["all"], 1)


if __name__ == "__main__":
    unittest.main()
