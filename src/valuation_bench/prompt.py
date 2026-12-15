"""The prompt a model sees for one task (both tracks share it)."""
from __future__ import annotations

import json

RULES = {
    "closed-book": "Work it out yourself. You cannot run code.",
    "tool-use": ("You may run Python 3 with numpy in a sandbox (no internet, no finance "
                 "libraries such as QuantLib). Use it as much as you like."),
}


def render(task: dict, track: str) -> str:
    outputs = "\n".join(
        f'- "{o["name"]}" ({o["unit"]})' + (f': {o["description"]}' if o.get("description") else "")
        for o in task["outputs"]
    )
    example = {o["name"]: ("YYYY-MM-DD" if o["unit"] == "date" else 0.0) for o in task["outputs"]}
    return f"""You are valuing a financial instrument. {RULES[track]}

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
