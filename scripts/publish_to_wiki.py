"""publish_to_wiki — append run artifacts to the cross-run knowledge wiki.

The wiki lives at $IDEAGEN_WIKI_ROOT (default: idea-gen-runs/_wiki/) and is
shared across all idea-generation runs. It is append-only:

    _wiki/
      papers.jsonl          # one paper_key per line + first-seen run_id + run timestamp
      ideas.jsonl           # one shipped idea per line: {idea_id, title, parent_*, target_keywords, run_id, status}
      runs.jsonl            # one row per finished run: {run_id, target, anchor_keywords[], counts}

Status enum is locked: shipped | abandoned | superseded_by:<idea_id>.
A run can only write `shipped` (default for any idea that survived
validate_artifacts.py exit 0). `abandoned` and `superseded_by` are reserved
for future cross-run reconciliation tools.

Idempotent: running publish twice on the same workspace appends nothing new
(dedup by `idea_id`).

Usage:
    python3 publish_to_wiki.py --workdir . --run-id 20260529_run01_codex
    python3 publish_to_wiki.py --workdir . --run-id $(date +%Y%m%d_%H%M%S)_run --status shipped
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return out


def _append_jsonl(path: Path, rows: list[dict]) -> int:
    if not rows:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return len(rows)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Publish run artifacts to the cross-run idea-generation wiki.")
    ap.add_argument("--workdir", required=True, help="Run workspace (must contain proposals.json, information_pool.json, problem_anchor.json)")
    ap.add_argument("--run-id", required=True, help="Identifier for this run, e.g. 20260529_run01_codex")
    ap.add_argument("--wiki-root", default=os.getenv("IDEAGEN_WIKI_ROOT", ""),
                    help="Override wiki root (default: $IDEAGEN_WIKI_ROOT or auto-detect from --workdir parent)")
    ap.add_argument("--status", default="shipped", choices=["shipped", "abandoned", "superseded_by"],
                    help="Status to record for ideas in this run (default: shipped)")
    ap.add_argument("--superseded-by", default="", help="When --status=superseded_by, the new idea_id that replaces these")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    workdir = Path(args.workdir).resolve()

    if args.wiki_root:
        wiki_root = Path(args.wiki_root).resolve()
    else:
        # auto-detect: workdir is usually .../idea-gen-runs/<run>/workspace.
        # walk up until we find an idea-gen-runs/ ancestor; default sibling _wiki.
        wiki_root = None
        for p in [workdir, *workdir.parents]:
            if p.name == "idea-gen-runs" or (p / "idea-gen-runs").is_dir():
                base = p if p.name == "idea-gen-runs" else (p / "idea-gen-runs")
                wiki_root = base / "_wiki"
                break
        if wiki_root is None:
            wiki_root = workdir / "_wiki"

    print(f"[publish_to_wiki] workdir={workdir}", file=sys.stderr)
    print(f"[publish_to_wiki] wiki_root={wiki_root}", file=sys.stderr)

    proposals_path = workdir / "proposals.json"
    pool_path = workdir / "information_pool.json"
    anchor_path = workdir / "problem_anchor.json"

    if not proposals_path.is_file():
        print(f"[publish_to_wiki] missing proposals.json at {proposals_path}", file=sys.stderr)
        return 2

    proposals = json.loads(proposals_path.read_text(encoding="utf-8")).get("proposals") or []
    pool = json.loads(pool_path.read_text(encoding="utf-8")) if pool_path.is_file() else {"papers": {}}
    anchor = json.loads(anchor_path.read_text(encoding="utf-8")) if anchor_path.is_file() else {}

    # --- existing wiki contents (for dedup) ----------------------------------
    papers_jsonl = wiki_root / "papers.jsonl"
    ideas_jsonl = wiki_root / "ideas.jsonl"
    runs_jsonl = wiki_root / "runs.jsonl"

    seen_paper_keys = {row.get("paper_key") for row in _read_jsonl(papers_jsonl)}
    seen_idea_ids = {row.get("idea_id") for row in _read_jsonl(ideas_jsonl)}
    seen_run_ids = {row.get("run_id") for row in _read_jsonl(runs_jsonl)}

    if args.run_id in seen_run_ids:
        print(f"[publish_to_wiki] run_id={args.run_id} already published; nothing to do", file=sys.stderr)
        return 0

    now = _now()
    anchor_keywords = anchor.get("core_keywords") or []
    target = anchor.get("problem_statement") or ""

    # --- new papers ----------------------------------------------------------
    new_papers: list[dict[str, Any]] = []
    for key, paper in (pool.get("papers") or {}).items():
        if key in seen_paper_keys:
            continue
        new_papers.append({
            "paper_key": key,
            "title": paper.get("title", ""),
            "year": paper.get("year"),
            "venue": paper.get("venue", ""),
            "url": paper.get("url", ""),
            "first_seen_run": args.run_id,
            "first_seen_at": now,
            "verified": paper.get("verified", None),
        })

    # --- new ideas (only proposals at idea level, status from --status) ------
    new_ideas: list[dict[str, Any]] = []
    for p in proposals:
        if p.get("maturity_level") != "idea":
            continue
        idea_id = p.get("proposal_id")
        if not idea_id or idea_id in seen_idea_ids:
            continue
        details = p.get("details") or {}
        cited_keys = sorted(set(re.findall(
            r"\b(?:arxiv|s2|doi|title):[A-Za-z0-9._/-]+",
            json.dumps(p),
        )))
        row = {
            "idea_id": idea_id,
            "run_id": args.run_id,
            "status": args.status,
            "title_or_question": details.get("research_question") or details.get("title") or "",
            "method_core": (details.get("method_core") or "")[:600],
            "datasets": details.get("datasets") or [],
            "baselines": details.get("baselines") or [],
            "parent_hypothesis_id": p.get("parent_hypothesis_id"),
            "anchor_keywords": anchor_keywords,
            "cited_paper_keys": cited_keys,
            "shipped_at": now,
        }
        if args.status == "superseded_by" and args.superseded_by:
            row["superseded_by"] = args.superseded_by
        new_ideas.append(row)

    # --- run summary ---------------------------------------------------------
    counts = {"seeds": 0, "hypothesis": 0, "idea": 0}
    for p in proposals:
        ml = p.get("maturity_level")
        if ml in counts:
            counts[ml] += 1
    run_row = {
        "run_id": args.run_id,
        "target": target[:400],
        "anchor_keywords": anchor_keywords,
        "counts": counts,
        "pool_size": len(pool.get("papers") or {}),
        "shipped_idea_ids": [i["idea_id"] for i in new_ideas],
        "finished_at": now,
    }

    n_papers = _append_jsonl(papers_jsonl, new_papers)
    n_ideas = _append_jsonl(ideas_jsonl, new_ideas)
    _append_jsonl(runs_jsonl, [run_row])

    print(f"[publish_to_wiki] +{n_papers} papers, +{n_ideas} ideas, +1 run -> {wiki_root}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
