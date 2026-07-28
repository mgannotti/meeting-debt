---
name: meeting-debt
description: Rank overdue action items from meetings by blast radius — the work and people blocked behind each one — and surface circular dependencies, items that will slip because their blocker already has, and items rolled over so often they are really an undecided decision. Trigger when the user says "/meeting-debt", "what is overdue", "what is blocking us", "action item review", "what should I chase first", or hands over a list of action items.
---

# Meeting Debt

Every overdue list is sorted by date, which is the least useful order available. Two
items three weeks late are not equally expensive: one is a note to self, the other has
four people and six tasks waiting on it.

This ranks by **blast radius** — everything transitively blocked behind an item, plus
the people recorded as waiting — so the top of the list is the thing actually worth
chasing.

## Inputs

```json
{
  "actions": [
    { "id": "A-1", "what": "Publish the integration contract", "owner": "Alex Chen",
      "due": "2026-06-30", "status": "open", "meeting": "Partner sync",
      "blocks": ["A-2", "A-3"], "attendees_waiting": 3 },
    { "id": "A-2", "what": "Build the sandbox", "owner": "Dana Reed",
      "due": "2026-08-14", "status": "open", "waiting_on": ["A-1"] }
  ]
}
```

`blocks` and `waiting_on` are normalized in both directions, so a register that only
records one of them still produces a correct radius. `carried_over` counts how many
reviews an item has survived.

## How to run it

```
python scripts/meeting_debt.py --input actions.json --outdir out/meeting-debt
```

`--as-of 2026-07-28` pins today so runs are reproducible.

## What it detects

- `MD001` **an overdue item holding up other work** — a stalled chain, not a late
  task. High.
- `MD003` a **circular dependency**. No amount of working the list clears this; a
  person has to cut a link. High.
- `MD007` an item that **will slip because its blocker already has**, while everyone
  downstream is still planning against its original date.
- `MD008` **rolled over three or more times** — not blocked on time, blocked on a
  decision nobody is making.
- `MD009` one owner carrying four or more overdue items. At that number it is an
  allocation problem, not a follow-through problem.
- `MD002` a plain overdue item with nothing behind it.
- `MD004` waiting on an id that is not in the list.
- `MD005` an open item with no owner. `MD006` an open item with **no due date**, which
  means it can never appear on a list like this one.
- `MD010` closed while its blocker is still open.

## How to read the result

`sections.actions` is sorted worst-first: blast radius, then days late.
`sections.worst_first` is the top ten overdue ids if you want a chase list.
`summary.widest_blast_radius` tells you how bad the worst chain is.

## Limits — state these when you report

- **Blast radius is only as good as the dependencies someone wrote down.** An
  undeclared dependency contributes nothing, so a quiet item may be more expensive
  than it looks.
- An item with no due date cannot be overdue and will never surface here. That is a
  gap in the evidence, not a clean bill of health.
- `attendees_waiting` is a number you supply. This does not infer who cares.
- Rollover counts require `carried_over` to be maintained; without it `MD008` is
  silent.

## Guardrails

Reads one file. Never re-dates, closes, reassigns, or nudges anything, and never
messages an owner. No network. No cloud writes.
