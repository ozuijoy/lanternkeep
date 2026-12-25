"""Scheduled (unattended) tasks: a prompt sent on a schedule to a dedicated conversation.

Schedules: every N minutes, daily at HH:MM, or a 5-field cron expression (minute hour day-of-month
month day-of-week), each in an IANA timezone. The scheduler is an asyncio loop inside the server
process. Due tasks are claimed with `SELECT ... FOR UPDATE SKIP LOCKED` and their `next_run_at` is
moved forward in the same transaction, so a second process (or a restart) never runs a task twice
for the same slot; `next_run_at` lives in the database, so schedules survive restarts.

A run uses the task's project (its instructions, files, skills and tool permissions). A tool that
would ask for approval runs automatically (recorded as auto-approved), waits for approval, or is
denied, per the task's approval_policy, or when that is "inherit", the project's
"unattended_approval" setting (the global one for tasks outside projects). Tools set to Off are
never offered, whatever the policy.
"""
from __future__ import annotations

import asyncio
import os
import datetime as dt
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .db import Jsonb
from .errors import AppError

if TYPE_CHECKING:
    from .services import Services

log = logging.getLogger("agent.scheduler")

TICK_SECONDS = 20.0  # how often due tasks are checked; devtools/demo_stack.py --scheduler-tick changes it
_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
COLS = ("id, project_id, name, prompt, schedule, timezone, enabled, model, conversation_id, next_run_at, "
        "last_run_at, last_status, last_error, approval_policy, created_at, updated_at")


# ------------------------------------------------------------------------------ cron
def _field(spec: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            raise ValueError("empty field")
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            step = int(s)
            if step < 1:
                raise ValueError("bad step")
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            x, y = part.split("-", 1)
            a, b = int(x), int(y)
        else:
            a = int(part)
            b = hi if step > 1 else a
        if a < lo or b > hi or a > b:
            raise ValueError("out of range")
        out.update(range(a, b + 1, step))
    return out


def parse_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int], bool, bool]:
    f = str(expr or "").split()
    if len(f) != 5:
        raise ValueError("cron needs 5 fields")
    minute, hour = _field(f[0], 0, 59), _field(f[1], 0, 23)
    dom, month = _field(f[2], 1, 31), _field(f[3], 1, 12)
    dow = {d % 7 for d in _field(f[4], 0, 7)}  # 0 and 7 are Sunday
    return minute, hour, dom, month, dow, f[2] == "*", f[4] == "*"


def _cron_next(expr: str, after_local: dt.datetime) -> dt.datetime:
    minute, hour, dom, month, dow, dom_any, dow_any = parse_cron(expr)
    t = after_local.replace(second=0, microsecond=0) + dt.timedelta(minutes=1)
    end = t + dt.timedelta(days=366 * 5)
    while t < end:
        if t.month not in month:
            t = (t.replace(day=1, hour=0, minute=0) + dt.timedelta(days=32)).replace(day=1)
            continue
        cron_dow = (t.weekday() + 1) % 7  # Python Monday=0 -> cron Sunday=0
        if dom_any and dow_any:
            day_ok = True
        elif dom_any:
            day_ok = cron_dow in dow
        elif dow_any:
            day_ok = t.day in dom
        else:  # both restricted: standard cron matches either
            day_ok = t.day in dom or cron_dow in dow
        if not day_ok:
            t = t.replace(hour=0, minute=0) + dt.timedelta(days=1)
            continue
        if t.hour not in hour:
            t = t.replace(minute=0) + dt.timedelta(hours=1)
            continue
        if t.minute not in minute:
            t += dt.timedelta(minutes=1)
            continue
        return t
    raise ValueError("cron expression never matches")


def tzinfo(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise AppError("tasks.invalid_timezone", 400, tz=name) from exc


def next_run(schedule: dict[str, Any], tz: str, after: dt.datetime) -> dt.datetime:
    """The first run time strictly after `after` (aware), as an aware UTC datetime."""
    zone = tzinfo(tz)
    kind = schedule.get("type")
    if kind == "interval":
        return after + dt.timedelta(minutes=int(schedule["minutes"]))
    local = after.astimezone(zone).replace(tzinfo=None)
    if kind == "daily":
        h, m = (int(x) for x in schedule["time"].split(":"))
        cand = local.replace(hour=h, minute=m, second=0, microsecond=0)
        if cand <= local:
            cand += dt.timedelta(days=1)
    elif kind == "cron":
        cand = _cron_next(schedule["expr"], local)
    else:
        raise AppError("tasks.invalid_schedule", 400)
    return cand.replace(tzinfo=zone).astimezone(dt.timezone.utc)


def clean_schedule(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise AppError("tasks.invalid_schedule", 400)
    kind = raw.get("type")
    try:
        if kind == "interval":
            minutes = int(raw.get("minutes"))
            if not 1 <= minutes <= 60 * 24 * 31:
                raise ValueError
            return {"type": "interval", "minutes": minutes}
        if kind == "daily":
            m = _TIME_RE.match(str(raw.get("time") or "").strip())
            if not m:
                raise ValueError
            return {"type": "daily", "time": f"{int(m.group(1)):02d}:{m.group(2)}"}
        if kind == "cron":
            expr = " ".join(str(raw.get("expr") or "").split())
            parse_cron(expr)
            _cron_next(expr, dt.datetime(2026, 1, 1))
            return {"type": "cron", "expr": expr}
    except (TypeError, ValueError) as exc:
        raise AppError("tasks.invalid_schedule", 400) from exc
    raise AppError("tasks.invalid_schedule", 400)


# ------------------------------------------------------------------------------ store + loop
class Scheduler:
    def __init__(self, svc: "Services") -> None:
        self.svc = svc
        self.db = svc.db
        self.tick_seconds = TICK_SECONDS

    # ---------------------------------------------------------------- CRUD
    async def list(self, project_id: str | None = None) -> list[dict[str, Any]]:
        where, params = ("WHERE project_id=%s", (project_id,)) if project_id else ("", None)
        rows = await self.db.fetch(f"SELECT {COLS} FROM scheduled_tasks {where} ORDER BY lower(name), created_at", params)
        return rows

    async def get(self, tid: str) -> dict[str, Any]:
        row = await self.db.fetchrow(f"SELECT {COLS} FROM scheduled_tasks WHERE id=%s", (tid,))
        if not row:
            raise AppError("tasks.not_found", 404)
        return row

    async def _clean(self, data: dict[str, Any], partial: bool) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if "name" in data or not partial:
            name = data.get("name")
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
                raise AppError("tasks.invalid_name", 400)
            out["name"] = name.strip()
        if "prompt" in data or not partial:
            prompt = data.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 50_000:
                raise AppError("tasks.invalid_prompt", 400)
            out["prompt"] = prompt.strip()
        if "schedule" in data or not partial:
            out["schedule"] = clean_schedule(data.get("schedule"))
        if "timezone" in data or not partial:
            tz = str(data.get("timezone") or "UTC").strip()
            tzinfo(tz)
            out["timezone"] = tz
        if "enabled" in data:
            if not isinstance(data["enabled"], bool):
                raise AppError("request.invalid", 400)
            out["enabled"] = data["enabled"]
        if "model" in data and data["model"] is not None:
            if not isinstance(data["model"], str) or len(data["model"]) > 400:
                raise AppError("request.invalid", 400)
            out["model"] = data["model"]
        if "approval_policy" in data and data["approval_policy"] is not None:
            from .permissions import TASK_POLICIES

            if data["approval_policy"] not in TASK_POLICIES:
                raise AppError("permissions.invalid", 400)
            out["approval_policy"] = data["approval_policy"]
        if "project_id" in data:
            pid = data["project_id"] or None
            if pid:
                await self.svc.projects.get(pid)
            out["project_id"] = pid
        return out

    async def create(self, data: dict[str, Any]) -> dict[str, Any]:
        v = await self._clean(data, partial=False)
        tid = "t" + uuid.uuid4().hex[:12]
        enabled = v.get("enabled", True)
        nxt = next_run(v["schedule"], v["timezone"], dt.datetime.now(dt.timezone.utc)) if enabled else None
        await self.db.execute(
            """INSERT INTO scheduled_tasks (id, project_id, name, prompt, schedule, timezone, enabled, model, next_run_at,
                                           approval_policy)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (tid, v.get("project_id"), v["name"], v["prompt"], Jsonb(v["schedule"]), v["timezone"], enabled,
             v.get("model", ""), nxt, v.get("approval_policy", "inherit")),
        )
        return await self.get(tid)

    async def update(self, tid: str, data: dict[str, Any]) -> dict[str, Any]:
        cur = await self.get(tid)
        v = await self._clean(data, partial=True)
        merged = {**cur, **v}
        if any(k in v for k in ("schedule", "timezone", "enabled")):
            v["next_run_at"] = (
                next_run(merged["schedule"], merged["timezone"], dt.datetime.now(dt.timezone.utc))
                if merged["enabled"] else None
            )
        if not v:
            return cur
        if "schedule" in v:
            v["schedule"] = Jsonb(v["schedule"])
        cols = list(v)
        await self.db.execute(
            f"UPDATE scheduled_tasks SET {', '.join(c + '=%s' for c in cols)}, updated_at=now() WHERE id=%s",
            (*[v[c] for c in cols], tid),
        )
        return await self.get(tid)

    async def delete(self, tid: str) -> None:
        await self.get(tid)
        await self.db.execute("DELETE FROM scheduled_tasks WHERE id=%s", (tid,))

    async def runs(self, tid: str, limit: int = 20) -> list[dict[str, Any]]:
        await self.get(tid)
        return await self.db.fetch(
            "SELECT id, task_id, generation_id, conversation_id, trigger, status, error, started_at, finished_at "
            "FROM task_runs WHERE task_id=%s ORDER BY started_at DESC, id DESC LIMIT %s",
            (tid, limit),
        )

    # ---------------------------------------------------------------- running
    async def _conversation(self, task: dict[str, Any]) -> str:
        cid = task.get("conversation_id")
        if cid:
            row = await self.db.fetchrow("SELECT id, project_id FROM conversations WHERE id=%s", (cid,))
            if row:
                if row["project_id"] != task["project_id"]:  # the task moved to another project
                    await self.db.execute("UPDATE conversations SET project_id=%s WHERE id=%s", (task["project_id"], cid))
                return cid
        conv = await self.svc.conversations.create(title=task["name"], model=task.get("model") or "",
                                                   project_id=task.get("project_id"))
        await self.db.execute("UPDATE scheduled_tasks SET conversation_id=%s WHERE id=%s", (conv["id"], task["id"]))
        return conv["id"]

    async def run_task(self, task: dict[str, Any], trigger: str = "schedule") -> dict[str, Any]:
        cid = await self._conversation(task)
        if task.get("model"):
            await self.db.execute("UPDATE conversations SET model=%s WHERE id=%s", (task["model"], cid))
        await self.db.execute("UPDATE scheduled_tasks SET last_run_at=now() WHERE id=%s", (task["id"],))
        try:
            gid = await self.svc.engine.start(cid, task["prompt"], unattended=True, task_id=task["id"])
        except AppError as exc:
            status = "skipped" if exc.code == "chat.busy" else "error"
            run = await self.db.fetchrow(
                """INSERT INTO task_runs (task_id, conversation_id, trigger, status, error, finished_at)
                   VALUES (%s,%s,%s,%s,%s,now()) RETURNING *""",
                (task["id"], cid, trigger, status, exc.code),
            )
            await self.db.execute("UPDATE scheduled_tasks SET last_status=%s, last_error=%s WHERE id=%s",
                                  (status, exc.code, task["id"]))
            return run or {}
        run = await self.db.fetchrow(
            """INSERT INTO task_runs (task_id, generation_id, conversation_id, trigger, status)
               VALUES (%s,%s,%s,%s,'running') RETURNING *""",
            (task["id"], gid, cid, trigger),
        )
        await self.db.execute("UPDATE scheduled_tasks SET last_status='running', last_error=NULL WHERE id=%s", (task["id"],))
        # the generation may already have finished before the run row existed
        await self.svc.engine.sync_task_run(gid)
        return run or {}

    async def run_now(self, tid: str) -> dict[str, Any]:
        return await self.run_task(await self.get(tid), trigger="manual")

    async def tick(self) -> int:
        """Claim and start every due task. Returns how many were started."""
        now = dt.datetime.now(dt.timezone.utc)
        due: list[dict[str, Any]] = []
        async with self.db.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    f"""SELECT {COLS} FROM scheduled_tasks WHERE enabled AND next_run_at IS NOT NULL AND next_run_at <= %s
                        ORDER BY next_run_at LIMIT 10 FOR UPDATE SKIP LOCKED""",
                    (now,),
                )
                for t in await cur.fetchall():
                    try:
                        nxt = next_run(t["schedule"], t["timezone"], now)
                    except (AppError, ValueError, KeyError):
                        nxt = None
                    await conn.execute("UPDATE scheduled_tasks SET next_run_at=%s WHERE id=%s", (nxt, t["id"]))
                    due.append(t)
        for t in due:
            try:
                await self.run_task(t)
            except Exception:
                log.exception("scheduled task %s failed to start", t["id"])
        return len(due)

    async def loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("scheduler tick failed: %s", type(exc).__name__)
            await asyncio.sleep(max(0.2, self.tick_seconds))
