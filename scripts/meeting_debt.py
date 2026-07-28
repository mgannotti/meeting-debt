#!/usr/bin/env python3
"""meeting-debt — the overdue items, ordered by what is stuck behind them.

Every overdue list is sorted by date, which is the least useful order available. Two
items three weeks late are not equally expensive: one is a note to self, the other has
four people and six tasks waiting on it.

This ranks by blast radius — the transitive set of work blocked behind each item, plus
the people waiting — and separates the items that are late from the items that are
about to make everything else late.

Offline. Read-only. Never re-dates, closes, or nudges anything.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

from scoutkit import Finding, Report, Severity, read_json  # noqa: E402
from scoutkit.cli import run  # noqa: E402
from scoutkit.io import EvidenceError  # noqa: E402

SKILL = "meeting-debt"
TITLE = "Meeting Debt — overdue work ranked by what it is holding up"

DONE_STATES = frozenset({"done", "closed", "completed", "complete", "resolved", "delivered", "cancelled"})
BLOCKING_RADIUS = 2
ROLLOVER_LIMIT = 3
OVERLOAD_LIMIT = 4

ID_KEYS = ("id", "ref", "key", "number")
TEXT_KEYS = ("what", "title", "action", "task", "text", "summary")
OWNER_KEYS = ("owner", "assignedTo", "assignee", "assigned_to", "who")
DUE_KEYS = ("due", "dueDate", "dueDateTime", "due_date", "deadline")
BLOCKS_KEYS = ("blocks", "blocking", "unblocks")
WAITING_KEYS = ("waiting_on", "waitingOn", "blocked_by", "blockedBy", "depends_on")


def _parse_date(value: Any) -> date | None:
    if isinstance(value, dict):
        value = value.get("dateTime") or value.get("date")
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
    return parsed.astimezone(timezone.utc).date() if parsed.tzinfo else parsed.date()


def _first(record: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in record and record[key] not in (None, ""):
            return record[key]
    return None


def _text(value: Any) -> str:
    return str(value).strip() if value not in (None, "") else ""


def _id_list(record: dict[str, Any], keys: Iterable[str]) -> list[str]:
    raw = _first(record, keys)
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() else []
    if isinstance(raw, list):
        return [str(v).strip() for v in raw if str(v).strip()]
    raise EvidenceError("dependency fields must be a string or a list of ids")


def load_actions(path: str) -> list[dict[str, Any]]:
    payload = read_json(path)
    if isinstance(payload, dict):
        for key in ("actions", "items", "tasks", "action_items", "value"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
        else:
            payload = [payload]
    if not isinstance(payload, list):
        raise EvidenceError("actions must be a list of objects")

    actions: list[dict[str, Any]] = []
    for index, item in enumerate(payload, start=1):
        if not isinstance(item, dict):
            raise EvidenceError("each action must be a JSON object")
        text = _text(_first(item, TEXT_KEYS))
        if not text:
            raise EvidenceError(f"action {index} has no description")
        waiting = item.get("attendees_waiting") or item.get("people_waiting") or 0
        try:
            waiting = max(int(waiting), 0)
        except (TypeError, ValueError):
            raise EvidenceError(f"attendees_waiting on action {index} is not a number") from None
        rolled = item.get("carried_over") or item.get("rollovers") or 0
        try:
            rolled = max(int(rolled), 0)
        except (TypeError, ValueError):
            raise EvidenceError(f"carried_over on action {index} is not a number") from None
        actions.append({
            "id": _text(_first(item, ID_KEYS)) or f"item-{index}",
            "what": text,
            "owner": _text(_first(item, OWNER_KEYS)) or None,
            "due": _parse_date(_first(item, DUE_KEYS)),
            "status": _text(item.get("status") or item.get("state")).lower() or "open",
            "meeting": _text(item.get("meeting") or item.get("source")) or None,
            "blocks": _id_list(item, BLOCKS_KEYS),
            "waiting_on": _id_list(item, WAITING_KEYS),
            "people_waiting": waiting,
            "carried_over": rolled,
        })
    if not actions:
        raise EvidenceError(f"no actions found in {path}")
    return actions


def downstream(action_id: str, blocks: dict[str, list[str]]) -> tuple[set[str], bool]:
    """Every item transitively blocked by ``action_id``, and whether a cycle was hit."""
    seen: set[str] = set()
    cycle = False
    stack = list(blocks.get(action_id, []))
    while stack:
        current = stack.pop()
        if current == action_id:
            cycle = True
            continue
        if current in seen:
            continue
        seen.add(current)
        stack.extend(blocks.get(current, []))
    return seen, cycle


def analyze(args: argparse.Namespace) -> Report:
    actions = load_actions(args.input)
    supplied = getattr(args, "as_of", None)
    as_of = _parse_date(supplied)
    if supplied and as_of is None:
        raise EvidenceError(f"--as-of is not a date: {supplied}")
    today = as_of or datetime.now(timezone.utc).date()

    report = Report(skill=SKILL, subject=Path(args.input).name)

    def add(code: str, severity: str, title: str, detail: str, locator: str, fix: str,
            evidence: str = "") -> None:
        report.add(Finding(code=code, severity=severity, title=title, detail=detail,
                           locator=locator, evidence=evidence, recommendation=fix))

    by_id = {a["id"]: a for a in actions}
    blocks = {a["id"]: a["blocks"] for a in actions}

    # A stated dependency in either direction is a dependency; normalize both ways so a
    # register that only records "blocked_by" still produces a blast radius.
    for action in actions:
        for upstream in action["waiting_on"]:
            if upstream in by_id and action["id"] not in blocks[upstream]:
                blocks[upstream].append(action["id"])

    rows: list[dict[str, Any]] = []
    overdue_by_owner: dict[str, int] = {}

    for action in actions:
        done = action["status"] in DONE_STATES
        overdue = bool(action["due"] and not done and action["due"] < today)
        blocked_set, cycle = downstream(action["id"], blocks)
        blocked_set = {b for b in blocked_set if b in by_id}
        radius = len(blocked_set) + action["people_waiting"]
        days_late = (today - action["due"]).days if overdue else None

        rows.append({
            "id": action["id"], "what": action["what"], "owner": action["owner"],
            "due": action["due"].isoformat() if action["due"] else None,
            "status": action["status"], "meeting": action["meeting"],
            "overdue": overdue, "days_late": days_late,
            "blocks_directly": len([b for b in blocks[action["id"]] if b in by_id]),
            "blocks_transitively": len(blocked_set),
            "people_waiting": action["people_waiting"],
            "blast_radius": radius,
            "carried_over": action["carried_over"],
            "in_cycle": cycle,
        })

        if overdue and action["owner"]:
            overdue_by_owner[action["owner"]] = overdue_by_owner.get(action["owner"], 0) + 1

        if cycle:
            add("MD003", Severity.HIGH, "Circular dependency — this cannot resolve itself",
                f"'{action['id']}' is, through its dependency chain, waiting on itself. No "
                f"amount of working the list will clear this; one link has to be cut by a "
                f"person.",
                action["id"], "Break the loop explicitly and record which way it now runs.",
                action["what"])

        if overdue and radius >= BLOCKING_RADIUS:
            add("MD001", Severity.HIGH, "Overdue item is holding up other work",
                f"'{action['what']}' is {days_late} days late and {len(blocked_set)} other "
                f"item(s) plus {action['people_waiting']} person/people are waiting behind it. "
                f"This is not a late task, it is a stalled chain.",
                f"{action['id']} · {action['owner'] or 'unassigned'}",
                "Clear it, split it, or tell the people waiting that it moved.", action["what"])
        elif overdue:
            add("MD002", Severity.MEDIUM, "Overdue item",
                f"'{action['what']}' was due {action['due'].isoformat()}, {days_late} days ago, "
                f"and nothing is recorded as waiting on it.",
                f"{action['id']} · {action['owner'] or 'unassigned'}",
                "Re-date it or close it. An overdue item nobody re-dates stops being read.",
                action["what"])

        if not action["owner"] and not done:
            add("MD005", Severity.MEDIUM, "Open item with no owner",
                f"'{action['what']}' has nobody against it. Unowned items are not worked, they "
                f"are re-read.",
                action["id"], "Name someone, or delete it.", action["what"])

        if action["due"] is None and not done:
            add("MD006", Severity.LOW, "Open item with no due date",
                f"'{action['what']}' can never become overdue, so it will never appear on any "
                f"list like this one. That is not the same as being on track.",
                action["id"], "Give it a date, even a rough one.", action["what"])

        if action["carried_over"] >= ROLLOVER_LIMIT and not done:
            add("MD008", Severity.MEDIUM, "Rolled over repeatedly",
                f"'{action['what']}' has been carried forward {action['carried_over']} times. "
                f"An item that survives that many reviews is not blocked on time, it is blocked "
                f"on a decision nobody is making.",
                action["id"], "Decide it, resource it, or drop it — but stop rolling it.",
                action["what"])

        for missing in action["waiting_on"]:
            if missing not in by_id:
                add("MD004", Severity.MEDIUM, "Waiting on something that is not in the list",
                    f"'{action['id']}' is recorded as blocked by '{missing}', which does not "
                    f"exist here. Either the blocker is untracked or the reference is wrong; "
                    f"both mean nobody is watching it.",
                    action["id"], "Add the blocker, or fix the reference.", action["what"])

        if done and any(by_id.get(b) and by_id[b]["status"] not in DONE_STATES
                        for b in action["waiting_on"]):
            add("MD010", Severity.INFO, "Closed while its blocker is still open",
                f"'{action['id']}' is marked '{action['status']}' but something it was waiting "
                f"on is not. Usually harmless, occasionally a sign it was closed optimistically.",
                action["id"], "Confirm it really is finished.", action["what"])

    overdue_ids = {r["id"] for r in rows if r["overdue"]}
    for action in actions:
        if action["status"] in DONE_STATES:
            continue
        late_blockers = [b for b in action["waiting_on"] if b in overdue_ids]
        if late_blockers:
            add("MD007", Severity.MEDIUM, "Will slip because its blocker already has",
                f"'{action['what']}' is waiting on {', '.join(late_blockers)}, which is already "
                f"overdue. Its own date is optimistic and everyone downstream is still planning "
                f"against it.",
                action["id"], "Move the date now, or escalate the blocker.", action["what"])

    for owner, count in sorted(overdue_by_owner.items()):
        if count >= OVERLOAD_LIMIT:
            add("MD009", Severity.MEDIUM, "One person is carrying most of the debt",
                f"{owner} owns {count} overdue items. At that number the problem is not "
                f"follow-through, it is allocation.",
                owner, "Reassign some of it, or accept out loud that it will not happen.")

    rows.sort(key=lambda r: (-r["blast_radius"], -(r["days_late"] or 0), r["id"]))
    open_rows = [r for r in rows if r["status"] not in DONE_STATES]
    report.sections = {"actions": rows, "worst_first": [r["id"] for r in rows if r["overdue"]][:10]}
    report.summary = {
        "actions": len(rows),
        "open": len(open_rows),
        "overdue": sum(1 for r in rows if r["overdue"]),
        "blocking_overdue": sum(1 for r in rows if r["overdue"] and r["blast_radius"] >= BLOCKING_RADIUS),
        "unowned": sum(1 for r in open_rows if not r["owner"]),
        "undated": sum(1 for r in open_rows if not r["due"]),
        "in_cycle": sum(1 for r in rows if r["in_cycle"]),
        "widest_blast_radius": max((r["blast_radius"] for r in rows), default=0),
        "as_of": today.isoformat(),
    }
    report.note("Blast radius counts items transitively blocked plus people recorded as waiting. "
                "It is only as good as the dependencies someone bothered to write down.")
    report.note("An item with no due date cannot be overdue and will never appear on a list like "
                "this. That is a gap in the evidence, not a clean bill of health.")
    report.note("Nothing is re-dated, closed, reassigned, or nudged. This reads a file.")
    report.decide_verdict()
    return report


def _extend(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--as-of", help="treat this ISO date as today, for reproducible runs")


def main(argv: list[str] | None = None) -> int:
    return run(
        argv, skill=SKILL, title=TITLE,
        description="Rank overdue action items by the work and people blocked behind them.",
        analyze=analyze, extend=_extend,
    )


if __name__ == "__main__":
    raise SystemExit(main())
