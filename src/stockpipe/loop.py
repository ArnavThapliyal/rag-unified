"""`./rag loop`: the 24/7 scheduler. Wakes every few minutes and runs what is due, each step in its own process
(DuckDB allows one writer, and a fresh process never holds a stale connection):

    every day after STOCKPIPE_SNAPSHOT_TIME_IST (19:30)  snapshot -> bracket -> screen   (snapshot noops on holidays)
    any time the queue has work and budget allows        backfill --limit 25
    on STOCKPIPE_REFRESH_WEEKDAY (Sunday), once a week   refresh
    on STOCKPIPE_REPORT_WEEKDAY (Sunday), once a week    report  (after refresh; needs LM Studio)

Decisions come only from step results (exit codes / JSON). State: logs/loop_state.json, log: logs/loop.jsonl.
Stop with Ctrl-C, SIGTERM or `touch logs/STOP`; a running step finishes first.
"""
from __future__ import annotations

import argparse
import json
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta

from stockpipe.config import ROOT, get_settings
from stockpipe.store.db import IST

TICK_S = 300
BACKFILL_BATCH = 25


class Loop:
    def __init__(self, once: bool = False, now_fn=None, runner=None) -> None:
        self.s = get_settings()
        self.once = once
        self.now_fn = now_fn or (lambda: datetime.now(IST))
        self.runner = runner or self._run_subprocess
        self.s.logs_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.s.logs_dir / "loop_state.json"
        self.log_path = self.s.logs_dir / "loop.jsonl"
        self.stop_path = self.s.logs_dir / "STOP"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}
        self.stopping = False

    # -- plumbing -------------------------------------------------------------------------------------------
    def _run_subprocess(self, step: str, *args: str) -> dict:
        cmd = [sys.executable, "-m", "stockpipe", "step", step, *args]
        p = subprocess.run(cmd, check=False, cwd=ROOT, capture_output=True, text=True)
        try:
            return json.loads(p.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            return {"step": step, "status": "failed", "reason": f"no JSON (exit {p.returncode}): {p.stderr[-500:]}"}

    def run(self, step: str, *args: str) -> dict:
        res = self.runner(step, *args)
        self._log({"event": "step", "step": step, "args": list(args), "status": res.get("status"),
                   "reason": res.get("reason"), "counts": res.get("counts")})
        return res

    def _log(self, rec: dict) -> None:
        rec = {"ts": self.now_fn().isoformat(timespec="seconds"), **rec}
        with self.log_path.open("a") as f:
            f.write(json.dumps(rec, default=str) + "\n")

    def _save(self) -> None:
        self.state_path.write_text(json.dumps(self.state, indent=2))

    # -- one pass -------------------------------------------------------------------------------------------
    def tick(self) -> list[str]:
        """Run everything that is due now. Returns the steps it ran."""
        now = self.now_fn()
        today = now.date().isoformat()
        week = f"{now.isocalendar().year}-W{now.isocalendar().week:02d}"
        ran: list[str] = []
        hh, mm = (int(x) for x in self.s.snapshot_time_ist.split(":"))

        retry_at = self.state.get("snapshot_retry_at")
        if (now.hour, now.minute) >= (hh, mm) and self.state.get("daily") != today \
                and not (retry_at and now.isoformat() < retry_at):
            snap = self.run("snapshot")
            ran.append("snapshot")
            if snap.get("status") == "retry_later":
                # Today's data not published yet: each check costs a credit, so wait half an hour.
                self.state["snapshot_retry_at"] = (now + timedelta(minutes=30)).isoformat()
                self._save()
            if snap.get("status") in ("ok", "partial"):  # noop = holiday or already done today
                for step in ("bracket", "screen"):
                    r = self.run(step)
                    ran.append(step)
                    if r.get("status") not in ("ok", "noop", "partial"):
                        break
            if snap.get("status") in ("ok", "noop", "partial"):
                self.state["daily"] = today
            self._save()

        if self.state.get("backfill_blocked_month") != now.strftime("%Y-%m"):
            r = self.run("backfill", "--limit", str(BACKFILL_BATCH))
            ran.append("backfill")
            if "budget" in str(r.get("reason", "")).lower() or r.get("status") == "blocked":
                # Budget used up for this month: try again next month, not every tick.
                self.state["backfill_blocked_month"] = now.strftime("%Y-%m")
                self._save()

        if now.weekday() == self.s.refresh_weekday and self.state.get("refresh") != week:
            r = self.run("refresh")
            ran.append("refresh")
            if r.get("status") in ("ok", "noop", "partial"):
                self.state["refresh"] = week
                self._save()

        if now.weekday() == self.s.report_weekday and self.state.get("report") != week \
                and self.state.get("refresh") == week:
            r = self.run("report")
            ran.append("report")
            if r.get("status") in ("ok", "partial"):
                self.state["report"] = week
                self._save()
        return ran

    def forever(self) -> int:
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stopping", True))
        self._log({"event": "start", "plan": self.s.plan, "budget": self.s.budget})
        try:
            while not self.stopping:
                if self.stop_path.exists():
                    self.stop_path.unlink()
                    break
                self.tick()
                if self.once:
                    break
                for _ in range(TICK_S):
                    if self.stopping or self.stop_path.exists():
                        break
                    time.sleep(1)
        except KeyboardInterrupt:
            pass
        self._log({"event": "stop"})
        return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="rag loop", description=__doc__.split("\n\n")[0])
    p.add_argument("--once", action="store_true", help="one pass, then exit")
    a = p.parse_args(argv)
    return Loop(once=a.once).forever()


if __name__ == "__main__":
    raise SystemExit(main())
