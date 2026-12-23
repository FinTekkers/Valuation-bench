"""The prompt a model sees for one task (both tracks share it).

On the analyst track the only part that depends on the kit is its rule (kits.Kit.rule); the
files, instrument, market data, question and outputs never read the kit.
"""
from __future__ import annotations

import json

from . import kits

RULES = {
    "closed-book": "Work it out yourself. You cannot run code.",
    "analyst": kits.PLAIN.rule,
}


def rule(track: str, kit: str = kits.DEFAULT) -> str:
    return kits.get(kit).rule if track == "analyst" else RULES[track]


def files_note(task: dict) -> str:
    files = task.get("files") or []
    if not files:
        return ""
    names = "\n".join(f'- `{f["name"]}`' + (f': {f["description"]}' if f.get("description") else "") for f in files)
    return ("\n\n## Data files\nThese raw files are in your sandbox's working directory "
            "(open them by name from Python):\n" + names)


def render(task: dict, track: str, kit: str = kits.DEFAULT) -> str:
    outputs = "\n".join(
        f'- "{o["name"]}" ({o["unit"]})' + (f': {o["description"]}' if o.get("description") else "")
        for o in task["outputs"]
    )
    example = {o["name"]: ("YYYY-MM-DD" if o["unit"] == "date" else 0.0) for o in task["outputs"]}
    return f"""You are valuing a financial instrument. {rule(track, kit)}{files_note(task)}

## Instrument
```json
{json.dumps(task["instrument"], indent=2)}
```

## Market data
```json
{json.dumps(task["market"], indent=2)}
```

## Question
{task["question"]}

## Required outputs
{outputs}

Give numbers without thousands separators or units. Percent outputs are in percent (5.25 means 5.25%).
End your reply with exactly one fenced json block in this form:
```json
{json.dumps({"answers": example}, indent=2)}
```"""
