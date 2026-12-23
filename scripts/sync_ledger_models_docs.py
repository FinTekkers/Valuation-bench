#!/usr/bin/env python3
"""Copy the ledger-models kit's docs bundle from a FinTekkers/ledger-models release checkout.

    python scripts/sync_ledger_models_docs.py --src <ledger-models checkout> --tag v1.1.146

The checkout must be at the tag. Copies every *.proto under --protos-dir (their comments are the
models' spec) and every ADR markdown file under --adr-dir into
src/valuation_bench/data/ledger_models_docs/, keeping the tree, and writes SOURCE (repo, tag,
commit, the folders copied). The old bundle is replaced whole. Reads only the checkout: never
tasks/, answers/ or any other bench path. Run it by hand when a new release should reach the kit.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "src" / "valuation_bench" / "data" / "ledger_models_docs"
REPO = "https://github.com/FinTekkers/ledger-models"


def _git(src: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(src), *args], capture_output=True, text=True, timeout=60,
                       check=False)
    if p.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} in {src}: {p.stderr.strip()}")
    return p.stdout.strip()


def sync(src: Path, tag: str, protos_dir: str, adr_dir: str) -> int:
    head = _git(src, "rev-parse", "HEAD")
    tagged = _git(src, "rev-parse", f"refs/tags/{tag}^{{commit}}")
    if head != tagged:
        raise SystemExit(f"{src} is at {head}, not at {tag} ({tagged})")
    picks = [(protos_dir, "*.proto"), (adr_dir, "*.md")]
    files = []
    for folder, pattern in picks:
        base = src / folder
        if not base.is_dir():
            raise SystemExit(f"{base} is not a folder")
        files += [(base, p) for p in sorted(base.rglob(pattern)) if p.is_file()]
    if not files:
        raise SystemExit("nothing to copy")
    shutil.rmtree(DEST, ignore_errors=True)
    for base, p in files:
        out = DEST / Path(base.relative_to(src)) / p.relative_to(base)
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, out)
    (DEST / "SOURCE").write_text(f"repo: {REPO}\ntag: {tag}\ncommit: {head}\n"
                                 f"protos: {protos_dir}/**/*.proto\nadrs: {adr_dir}/**/*.md\n")
    return len(files)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", type=Path, required=True, help="a FinTekkers/ledger-models checkout")
    ap.add_argument("--tag", required=True, help="the release tag it is at, e.g. v1.1.146")
    ap.add_argument("--protos-dir", default="ledger-models-protos")
    ap.add_argument("--adr-dir", default="docs/adr")
    a = ap.parse_args(argv)
    n = sync(a.src.resolve(), a.tag, a.protos_dir, a.adr_dir)
    print(f"{n} files -> {DEST.relative_to(ROOT)}", file=sys.stderr)


if __name__ == "__main__":
    main()
