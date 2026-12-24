"""The analyst track's kits: what the sandbox holds, and how the prompt and tool describe it.

A run picks one kit (`valuation-bench run --kit plain|ledger-models`). Both kits get the same
task: the same files, question, outputs, limits and tolerances, and the same sandbox rules (no
internet, so no FinTekkers services). Only the sandbox venv, the docs mounted into it and the
wording in `rule` and `tool_desc` differ. Nothing else in a run may read the kit.

- plain          Python with numpy only (the bench's original sandbox, .sandbox or $VB_SANDBOX).
- ledger-models  numpy plus the newest `fintekkers-ledger-models` release at or above
                 LEDGER_MODELS_MIN, with its proto comments and ADRs read-only at DOCS_MOUNT.

Results record `kit` and `ledger_models_version`. Rows written before kits existed have no
`kit`; read them with kit_of(), never by back-filling the rows.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(__file__).resolve().parent / "data"
LEDGER_MODELS_DIST = "fintekkers-ledger-models"
# A minimum only, never an upper bound; must equal the `fintekkers` extra in pyproject.toml.
LEDGER_MODELS_MIN = "1.1.77"
# Where the docs appear inside the sandbox: one fixed path, the same on every host.
DOCS_MOUNT = "/ledger-models-docs"
DEFAULT = "plain"


@dataclass(frozen=True)
class Kit:
    name: str
    venv: Path
    packages: tuple[str, ...]
    rule: str
    tool_desc: str
    docs: Path | None = None  # host folder mounted read-only at DOCS_MOUNT
    dist: str | None = None  # the distribution whose installed version a run records
    # The venv the claude-cli adapter's code containers use (containers.py): built inside the
    # runner image, so it holds the image's Python, and mounted read-only at /opt/vb/venv.
    ctr_venv: Path | None = None


PLAIN = Kit(
    name="plain",
    venv=Path(os.environ.get("VB_SANDBOX", ROOT / ".sandbox")),
    packages=("numpy",),
    rule=("You may run Python 3 with numpy in a sandbox (no internet, no finance "
          "libraries such as QuantLib). Use it as much as you like."),
    tool_desc="Run Python 3 code (numpy available, no internet, no finance libraries). Returns stdout/stderr.",
    ctr_venv=ROOT / ".sandbox-ctr",
)

LEDGER_MODELS = Kit(
    name="ledger-models",
    venv=ROOT / ".sandbox-ledger-models",
    packages=("numpy", f"{LEDGER_MODELS_DIST}>={LEDGER_MODELS_MIN}"),
    rule=("You may run Python 3 with numpy and the FinTekkers ledger-models package "
          "(`import fintekkers`) in a sandbox (no internet, no FinTekkers services, no other "
          "finance libraries such as QuantLib). The package's proto comments and design records "
          f"are in `{DOCS_MOUNT}`. Use it as much as you like."),
    tool_desc=("Run Python 3 code (numpy and the fintekkers ledger-models package available, its "
               f"docs in {DOCS_MOUNT}, no internet). Returns stdout/stderr."),
    docs=DATA / "ledger_models_docs",
    dist=LEDGER_MODELS_DIST,
    ctr_venv=ROOT / ".sandbox-ctr-ledger-models",
)

KITS: dict[str, Kit] = {k.name: k for k in (PLAIN, LEDGER_MODELS)}


def get(name: str) -> Kit:
    if name not in KITS:
        raise ValueError(f"unknown kit {name!r}; choose one of {', '.join(KITS)}")
    return KITS[name]


def kit_of(row: dict) -> str:
    """A result row's or reply's kit: rows from before kits existed ran the plain kit."""
    return row.get("kit") or DEFAULT


def vtuple(version: str) -> tuple[int, ...]:
    """The numeric release part of a version ("1.1.82" -> (1, 1, 82)), for >= checks."""
    m = re.match(r"\d+(?:\.\d+)*", version.strip())
    if not m:
        raise ValueError(f"not a release version: {version!r}")
    return tuple(int(x) for x in m.group(0).split("."))
