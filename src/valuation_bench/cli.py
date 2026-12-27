"""valuation-bench command line.

  run          run a model over a task directory and grade it
  prompts      export rendered prompts (JSON Lines) so anyone can run any model
  grade        grade a replies file produced elsewhere
  leaderboard  combine run summaries into results/leaderboard.json
  marketdata   fetch a fund's source filings for a date (fetch) and turn them into an extract (build)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

from . import __version__, adapters, fingerprint, kits
from .grade import grade
from .prompt import render

TRACKS = ("closed-book", "analyst")
TRACK_ALIASES = {"tool-use": "analyst"}  # the analyst track was called tool-use in v0.1


def track_of(name: str) -> str:
    return TRACK_ALIASES.get(name, name)


def task_tracks(task: dict) -> list[str]:
    """The tracks a task is scored on: both unless it lists its own (data tasks are analyst-only)."""
    return [track_of(t) for t in task.get("tracks", TRACKS)]
MAX_TIMEOUTS = 2


def load_dir(d: Path) -> dict[str, dict]:
    return {json.loads(p.read_text())["id"]: json.loads(p.read_text()) for p in sorted(d.glob("*.json"))}


def answers_for(tasks: dict, answers_dir: Path | None, tasks_dir: Path | None = None) -> dict[str, dict]:
    if answers_dir is None and tasks_dir is not None:
        # tasks/dev -> answers/dev, which also carries the convention variants
        sibling = tasks_dir.resolve().parent.parent / "answers" / tasks_dir.name
        if sibling.is_dir():
            answers_dir = sibling
    if answers_dir:
        return load_dir(answers_dir)
    # dev set: answers are embedded in the tasks; tolerances/units come from the outputs
    out = {}
    for tid, t in tasks.items():
        out[tid] = {"id": tid, "answers": {o["name"]: o["answer"] for o in t["outputs"]},
                    "tolerances": {o["name"]: o["tolerance"] for o in t["outputs"]},
                    "units": {o["name"]: o["unit"] for o in t["outputs"]}, "variants": {}}
    return out


def passed(r: dict) -> bool:
    """A task passes only when every answer is right."""
    outs = r.get("outputs") or []
    return bool(outs) and all(o["correct"] for o in outs)


def summarise(results: list[dict], tasks: dict, meta: dict) -> dict:
    def mean(xs):
        return round(100 * sum(xs) / len(xs), 2) if xs else None

    by_area, diag = defaultdict(list), defaultdict(int)
    diag_area = defaultdict(int)
    for r in results:
        t = tasks[r["id"]]
        area = r.get("area") or t["area"]
        by_area[area].append(1.0 if passed(r) else 0.0)
        for o in r["outputs"]:
            if not o["correct"]:
                diag[o["diagnosis"] or "unexplained"] += 1
                if o["diagnosis"]:
                    diag_area[(area, o["diagnosis"])] += 1
    costs = [r.get("meta", {}).get("cost_usd") or 0 for r in results]
    return {**meta, "benchmark_version": __version__, "tasks": len(results),
            "score": mean([1.0 if passed(r) else 0.0 for r in results]),
            "by_area": {k: mean(v) for k, v in sorted(by_area.items())},
            "unparsed": sum(not r["parsed"] for r in results),
            "misses_by_diagnosis": dict(sorted(diag.items(), key=lambda kv: -kv[1])),
            "convention_misses": [{"area": a, "diagnosis": d, "count": n}
                                  for (a, d), n in sorted(diag_area.items(), key=lambda kv: -kv[1])],
            "cost_usd": round(sum(costs), 4)}


def write_results(out: Path, rows: list[dict], tasks: dict, meta: dict,
                  tasks_dir: Path | None = None) -> dict:
    # Before anything is written, so a bad set.key leaves no half-written run.
    task_set = fingerprint.task_set(tasks_dir, [r["id"] for r in rows]) if tasks_dir else None
    out.mkdir(parents=True, exist_ok=True)
    with (out / "results.jsonl").open("w") as f:
        for r in rows:  # each row carries its task's area, so a later re-score needs no task files
            f.write(json.dumps({**r, "area": r.get("area") or tasks[r["id"]]["area"]}) + "\n")
    summary = summarise(rows, tasks, meta)
    if task_set is not None:
        summary["task_set"] = task_set
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


LIMIT_KEYS = {"timeout_s": "timeout", "max_calls": "max_calls", "sandbox_s": "sandbox_s"}


def run_limits(task: dict) -> dict:
    """adapters.run keyword arguments for the task's own `limits`; the adapters' defaults
    (900 s, 12 calls, 60 s per sandbox call) for any it does not set."""
    limits = task.get("limits") or {}
    return {arg: limits[key] for key, arg in LIMIT_KEYS.items() if key in limits}


def task_workdir(tasks_dir: Path, task: dict) -> str | None:
    """A fresh copy of the task's data files (tasks/<set>/files/<id>/), or None if it has none."""
    if not task.get("files"):
        return None
    src = tasks_dir / "files" / task["id"]
    # A neutral name: the task id contains the template name (e.g. "juneteenth"), which would be a hint.
    dst = Path(tempfile.mkdtemp(prefix="vb-task-"))
    for f in task["files"]:
        shutil.copy2(src / f["name"], dst / f["name"])
    return str(dst)


def resume_guard(done: dict[str, dict], kit: str, version: str | None = None,
                 check_version: bool = True, image_digest: str | None = None) -> None:
    """Refuse to resume a run whose earlier replies used another kit, package version or runner
    image, so one summary never mixes them. Replies from before kits existed ran `plain` with no
    version; replies from before containers have no image_digest."""
    for tid, r in done.items():
        if kits.kit_of(r) != kit:
            raise SystemExit(f"cannot resume: {tid} was answered with kit {kits.kit_of(r)}, not {kit}; "
                             "use a new --out")
        if check_version and r.get("ledger_models_version") != version:
            raise SystemExit(f"cannot resume: {tid} was answered with {kits.LEDGER_MODELS_DIST} "
                             f"{r.get('ledger_models_version')}, this run has {version}; use a new --out")
        if check_version and r.get("image_digest") != image_digest:
            raise SystemExit(f"cannot resume: {tid} was answered in runner image "
                             f"{r.get('image_digest')}, this run has {image_digest}; use a new --out")


def cmd_run(a) -> None:
    a.track = track_of(a.track)
    tasks = {k: t for k, t in load_dir(a.tasks).items() if a.track in task_tracks(t)}
    if a.limit:
        tasks = dict(list(tasks.items())[: a.limit])
    answers = answers_for(tasks, a.answers, a.tasks)
    fingerprint.task_set(a.tasks, tasks)  # a bad set.key fails here, before any model call
    out = a.out
    out.mkdir(parents=True, exist_ok=True)
    replies_path = out / "replies.jsonl"
    done = {}
    if replies_path.exists():  # resume
        for line in replies_path.read_text().splitlines():
            r = json.loads(line)
            done[r["id"]] = r
    resume_guard(done, a.kit, check_version=False)  # before any install
    try:  # before any task: the kit's venv, and for claude-cli the containers' rules
        prepared = adapters.prepare(a.adapter, a.kit, a.track)
    except adapters.Unprepared as exc:
        raise SystemExit(str(exc)) from exc
    resume_guard(done, a.kit, prepared["ledger_models_version"],
                 image_digest=prepared.get("image_digest"))
    kit_meta = {"kit": a.kit, **prepared}

    stop = {"why": None}
    # A task with no answer twice (timed out, or past the output-token cap) is the model's result, not infrastructure.
    timeouts_path = out / "timeouts.json"
    timeouts = json.loads(timeouts_path.read_text()) if timeouts_path.exists() else {}

    def one(tid):
        if tid in done:
            return done[tid]
        if stop["why"]:
            return None
        prompt = render(_public(tasks[tid]), a.track, a.kit)
        workdir = task_workdir(a.tasks, tasks[tid])
        try:
            reply, meta = adapters.run(a.adapter, prompt, a.track, effort=a.effort, workdir=workdir,
                                       kit=a.kit, **run_limits(tasks[tid]))
        except adapters.LimitHit as exc:
            stop["why"] = f"usage limit: {exc}"
            return None
        except adapters.LoginExpired as exc:  # the next run resumes from this task
            stop["why"] = f"login: {exc}"
            return None
        except (subprocess.TimeoutExpired, adapters.NoAnswer) as exc:
            why = "timed out" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)[:120]
            timeouts[tid] = timeouts.get(tid, 0) + 1
            timeouts_path.write_text(json.dumps(timeouts, indent=2) + "\n")
            if timeouts[tid] < MAX_TIMEOUTS:
                print(f"{tid}: {why} ({timeouts[tid]}/{MAX_TIMEOUTS}); retried on the next run", flush=True)
                return None
            reply, meta = "", {"error": f"no answer after {timeouts[tid]} attempts: {why}"}
            rec = {"id": tid, "track": a.track, "adapter": a.adapter, **kit_meta, "reply": reply,
                   "meta": meta}
            with replies_path.open("a") as f:
                f.write(json.dumps(rec) + "\n")
            return rec
        except adapters.InfraError as exc:  # not the model's answer: leave it for a rerun
            print(f"{tid}: {exc}", flush=True)
            return None
        except Exception as exc:  # noqa: BLE001 — an API error (e.g. HTTP) is also infrastructure
            print(f"{tid}: {type(exc).__name__}: {exc}", flush=True)
            return None
        rec = {"id": tid, "track": a.track, "adapter": a.adapter, **kit_meta, "reply": reply, "meta": meta}
        with replies_path.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec

    with ThreadPoolExecutor(a.jobs) as pool:
        recs = [r for r in pool.map(one, tasks) if r is not None]
    missing = len(tasks) - len(recs)
    if missing:
        print(f"INCOMPLETE: {missing} of {len(tasks)} tasks have no reply"
              + (f" ({stop['why']})" if stop["why"] else "") + "; rerun the same command to resume.")
        raise SystemExit(3)
    rows = []
    for rec in recs:
        g = grade(answers[rec["id"]], rec["reply"])
        rows.append({**asdict(g), "meta": rec["meta"]})
    s = write_results(out, rows, tasks, {"model": a.adapter, "track": a.track, "set": a.set,
                                         "reasoning": a.effort or "default",
                                         "run_date": dt.date.today().isoformat(), **kit_meta},
                      tasks_dir=a.tasks)
    print(json.dumps(s, indent=2))


def _public(task: dict) -> dict:
    """A task as a model may see it: never any answers."""
    t = dict(task)
    t["outputs"] = [{k: v for k, v in o.items() if k != "answer"} for o in task["outputs"]]
    return t


def cmd_prompts(a) -> None:
    for tid, t in load_dir(a.tasks).items():
        for track in [track_of(x) for x in a.track] if a.track else TRACKS:
            if track not in task_tracks(t):
                continue
            print(json.dumps({"id": tid, "track": track, "prompt": render(_public(t), track, a.kit)}))


def cmd_grade(a) -> None:
    tasks = load_dir(a.tasks)
    answers = answers_for(tasks, a.answers, a.tasks)
    rows, track, model = [], None, a.model
    for line in a.replies.read_text().splitlines():
        rec = json.loads(line)
        track = track_of(rec.get("track", track) or "")
        g = grade(answers[rec["id"]], rec.get("reply", ""))
        rows.append({**asdict(g), "meta": rec.get("meta", {})})
    missing = set(tasks) - {r["id"] for r in rows}
    for tid in missing:  # an unanswered task scores zero
        rows.append({**asdict(grade(answers[tid], "")), "meta": {"error": "no reply"}})
    s = write_results(a.out, rows, tasks, {"model": model, "track": track, "set": a.set,
                                           "reasoning": a.reasoning,
                                           "run_date": dt.date.today().isoformat(), "kit": a.kit,
                                           "ledger_models_version": a.ledger_models_version,
                                           "submitted": True},
                      tasks_dir=a.tasks)
    print(json.dumps(s, indent=2))


def cmd_leaderboard(a) -> None:
    paths = [p for p in sorted(a.runs) if p.name == "summary.json"]
    names = json.loads(a.names.read_text()) if a.names else {}
    area_by_id: dict[str, str] = {}
    for tdir in a.tasks or []:  # areas for old result rows that carry none, by task id
        for tid, t in load_dir(tdir).items():
            area_by_id.setdefault(tid, t["area"])
    scored: list[tuple[Path, dict]] = []
    for p in paths:  # display name and maker for the page, keyed by adapter (e.g. "claude-cli:opus")
        r = json.loads(p.read_text())
        # No setdefault("kit"): an old row stays as written and reads as plain (kits.kit_of).
        r.setdefault("reasoning", "default")
        r.pop("by_tier", None)  # an older summary may carry by_tier or tiers; a row carries neither
        r.pop("tiers", None)
        r.pop("by_level", None)  # scores are recomputed below; a row carries no by_level
        r.update({k: v for k, v in names.get(r["model"], {}).items() if k in ("name", "maker")})
        if r.get("set") == "test" or a.include_dev:
            scored.append((p, r))
    for p, r in scored:  # pass/fail scores from the saved per-task results, never the summary's own
        res_path = p.parent / "results.jsonl"
        if not res_path.is_file():
            raise SystemExit(f"leaderboard: {p} has no results.jsonl beside it: pass/fail scores are "
                             "recomputed from the run's per-task results")
        results = [json.loads(line) for line in res_path.read_text().splitlines() if line.strip()]
        by_area: dict[str, list[float]] = defaultdict(list)
        marks = []
        for res in results:
            area = res.get("area") or area_by_id.get(res["id"])
            if area is None:
                raise SystemExit(f"leaderboard: {p}: no area for task {res['id']!r}: its result row "
                                 "carries none, so pass --tasks DIR (repeatable) with its task files")
            mark = 1.0 if passed(res) else 0.0
            marks.append(mark)
            by_area[area].append(mark)
        r["score"] = round(100 * sum(marks) / len(marks), 2) if marks else None
        r["by_area"] = {k: round(100 * sum(v) / len(v), 2) for k, v in sorted(by_area.items())}
    rows = [r for _, r in scored]
    rows.sort(key=lambda r: -(r["score"] or 0))
    # The version a visitor sees is the test set's, not the package's (the page shows it as "Test set v...").
    for r in rows:
        r["benchmark_version"] = a.test_set
        r["track"] = track_of(r["track"])
    board = {"benchmark": "FinTekkers Valuation Bench", "version": a.test_set,
             "generated": dt.date.today().isoformat(), "rows": rows}
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(board, indent=2) + "\n")
    print(f"{len(rows)} rows -> {a.out}")


def cmd_marketdata(a) -> None:
    from .marketdata import build, dividends, http, nport, sources, treasury
    from .marketdata.snapshot import NotRecorded
    try:
        if a.md_cmd == "fetch":
            client = http.client_from_env()
            fund = sources.Fund(a.cik, a.series)
            out = sources.fetch(fund, dt.date.fromisoformat(a.date), json.loads(a.selection.read_text()),
                                a.out, client)
            print(f"snapshot -> {out}")
        else:
            data = build.dumps(build.build_extract(a.snapshot))
            a.out.parent.mkdir(parents=True, exist_ok=True)
            a.out.write_bytes(data)
            print(f"extract -> {a.out}")
    except http.MissingUserAgent as e:
        print(f"marketdata: {e}", file=sys.stderr)
        raise SystemExit(2) from e
    except (nport.FilingNotFound, treasury.RateDateMissing, http.HostNotAllowed, http.FetchError, NotRecorded,
            build.BuildError, dividends.DividendSourceError, OSError, ValueError) as e:
        print(f"marketdata: {type(e).__name__}: {e}", file=sys.stderr)
        raise SystemExit(1) from e


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="valuation-bench", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--tasks", type=Path, required=True)
    r.add_argument("--answers", type=Path, help="answer records (test set); omit for the dev set")
    r.add_argument("--adapter", required=True, help="claude-cli:sonnet | anthropic:<model> | openai:<model>")
    r.add_argument("--track", choices=[*TRACKS, *TRACK_ALIASES], required=True)
    r.add_argument("--effort", choices=adapters.EFFORTS, help="reasoning level; omit for the provider default")
    r.add_argument("--kit", choices=list(kits.KITS), default=kits.DEFAULT,
                   help="the analyst sandbox: plain (numpy only) or ledger-models (numpy and fintekkers)")
    r.add_argument("--set", choices=["dev", "test"], default="dev")
    r.add_argument("--jobs", type=int, default=2)
    r.add_argument("--limit", type=int)
    r.add_argument("--out", type=Path, required=True)
    r.set_defaults(fn=cmd_run)
    x = sub.add_parser("prompts")
    x.add_argument("--tasks", type=Path, required=True)
    x.add_argument("--track", action="append", choices=[*TRACKS, *TRACK_ALIASES])
    x.add_argument("--kit", choices=list(kits.KITS), default=kits.DEFAULT)
    x.set_defaults(fn=cmd_prompts)
    g = sub.add_parser("grade")
    g.add_argument("--tasks", type=Path, required=True)
    g.add_argument("--answers", type=Path)
    g.add_argument("--replies", type=Path, required=True)
    g.add_argument("--model", required=True)
    g.add_argument("--reasoning", default="default", help="the reasoning level the replies were produced with")
    g.add_argument("--set", choices=["dev", "test"], default="dev")
    g.add_argument("--kit", choices=list(kits.KITS), default=kits.DEFAULT,
                   help="the kit the replies were produced with")
    g.add_argument("--ledger-models-version", help=f"the {kits.LEDGER_MODELS_DIST} version they used "
                   "(ledger-models kit only)")
    g.add_argument("--out", type=Path, required=True)
    g.set_defaults(fn=cmd_grade)
    lb = sub.add_parser("leaderboard")
    lb.add_argument("runs", type=Path, nargs="+", help="summary.json files")
    lb.add_argument("--tasks", type=Path, action="append", default=[],
                    help="task directory used to find areas for old result rows without 'area' "
                    "(repeatable)")
    lb.add_argument("--include-dev", action="store_true")
    lb.add_argument("--test-set", required=True, help='the test set these runs scored, e.g. "0.1"')
    lb.add_argument("--names", type=Path, help='JSON {"<adapter>": {"name": ..., "maker": ...}}')
    lb.add_argument("--out", type=Path, default=Path("results/leaderboard.json"))
    lb.set_defaults(fn=cmd_leaderboard)
    md = sub.add_parser("marketdata", help="frozen, citable market data from sec.gov and home.treasury.gov")
    mds = md.add_subparsers(dest="md_cmd", required=True)
    mf = mds.add_parser("fetch", help="download a fund's sources for a date into a snapshot "
                        "(needs $VB_SEC_USER_AGENT)")
    mf.add_argument("--cik", required=True, help="the fund's (trust's) EDGAR CIK")
    mf.add_argument("--series", help="the fund's series id (S#########), when the CIK files several")
    mf.add_argument("--date", required=True, help="the N-PORT report date, YYYY-MM-DD")
    mf.add_argument("--selection", type=Path, required=True,
                    help='JSON {"keep": [selectors], "price_from": [{"cik", "series_id"}], "notes": [...]}')
    mf.add_argument("--out", type=Path, required=True, help="a new snapshot directory")
    mb = mds.add_parser("build", help="turn a snapshot into an extract file (no network)")
    mb.add_argument("--snapshot", type=Path, required=True)
    mb.add_argument("--out", type=Path, required=True)
    md.set_defaults(fn=cmd_marketdata)
    a = p.parse_args(argv)
    if a.cmd == "run" and a.kit != kits.DEFAULT and track_of(a.track) != "analyst":
        r.error(f"--kit {a.kit} needs --track analyst: the closed-book track has no sandbox")
    if a.cmd == "grade":
        if a.kit == kits.DEFAULT and a.ledger_models_version:
            g.error("--ledger-models-version is only for --kit ledger-models")
        if a.kit != kits.DEFAULT and not a.ledger_models_version:
            g.error(f"--kit {a.kit} needs --ledger-models-version")
    a.fn(a)


if __name__ == "__main__":
    main()
