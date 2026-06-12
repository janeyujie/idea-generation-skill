"""query_wiki — read prior runs from $IDEAGEN_WIKI_ROOT and emit a compact
context block that codex consumes at run start.

Output is a markdown digest with three sections:
  ## Prior coverage on overlapping problems
  ## Papers already in pool
  ## Idea families to avoid re-discovering

Truncated to ≤ --max-chars (default 4000). Selection is by keyword overlap:
each prior run's anchor_keywords is set-intersected with the current run's
anchor_keywords; runs with ≥ --min-overlap intersecting keywords are
included, ranked by intersection size.

Usage:
    python3 query_wiki.py --anchor problem_anchor.json --out wiki_digest.md
    python3 query_wiki.py --anchor problem_anchor.json --out wiki_digest.md \
        --wiki-root /mnt/.../idea-gen-runs/_wiki --max-chars 6000

When no wiki exists or no overlap is found, writes a one-line "no prior
coverage" digest. Always exits 0 unless the anchor file is unreadable.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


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


def main() -> int:
    ap = argparse.ArgumentParser(description="Query the idea-generation wiki for prior coverage.")
    ap.add_argument("--anchor", required=True, help="Path to problem_anchor.json")
    ap.add_argument("--out", required=True, help="Where to write the markdown digest")
    ap.add_argument("--wiki-root", default=os.getenv("IDEAGEN_WIKI_ROOT", ""), help="Wiki root (default: $IDEAGEN_WIKI_ROOT)")
    ap.add_argument("--max-chars", type=int, default=4000)
    ap.add_argument("--min-overlap", type=int, default=1)
    args = ap.parse_args()

    anchor = json.loads(Path(args.anchor).read_text(encoding="utf-8"))
    cur_kw = {k.strip().lower() for k in (anchor.get("core_keywords") or []) if k.strip()}

    if args.wiki_root:
        wiki_root = Path(args.wiki_root)
    else:
        # Auto-detect alongside workdir's grandparent (common layout).
        anchor_p = Path(args.anchor).resolve()
        wiki_root = None
        for p in [anchor_p.parent, *anchor_p.parents]:
            if (p / "idea-gen-runs" / "_wiki").is_dir():
                wiki_root = p / "idea-gen-runs" / "_wiki"
                break
            if p.name == "idea-gen-runs" and (p / "_wiki").is_dir():
                wiki_root = p / "_wiki"
                break
        if wiki_root is None:
            wiki_root = Path("idea-gen-runs/_wiki")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if not wiki_root.is_dir():
        out_path.write_text("# Wiki digest\n\nNo prior runs found (wiki does not exist yet).\n", encoding="utf-8")
        return 0

    runs = _read_jsonl(wiki_root / "runs.jsonl")
    ideas = _read_jsonl(wiki_root / "ideas.jsonl")
    papers = _read_jsonl(wiki_root / "papers.jsonl")

    # Score runs by anchor-keyword overlap.
    scored = []
    for r in runs:
        kw = {str(x).strip().lower() for x in (r.get("anchor_keywords") or [])}
        overlap = cur_kw & kw
        if len(overlap) >= args.min_overlap:
            scored.append((len(overlap), overlap, r))
    scored.sort(key=lambda t: t[0], reverse=True)

    lines: list[str] = ["# Wiki digest — prior runs on overlapping problems", ""]
    if not scored:
        lines.append("No prior run shares anchor keywords with this run. You are exploring fresh ground.")
        out_path.write_text("\n".join(lines), encoding="utf-8")
        return 0

    # Section 1 — overlapping runs
    lines.append("## Prior coverage")
    for n, overlap, r in scored[:5]:
        rid = r.get("run_id", "?")
        kws = ", ".join(sorted(overlap))
        cnt = r.get("counts") or {}
        ship = r.get("shipped_idea_ids") or []
        lines.append(f"- **{rid}** — overlap on `{kws}` ({n} keywords); shipped {cnt.get('idea',0)} ideas; pool size {r.get('pool_size','?')}; ids: {', '.join(ship[:5])}{'...' if len(ship)>5 else ''}")

    # Section 2 — ideas in those runs (so we don't re-discover)
    overlapping_run_ids = {r.get("run_id") for _, _, r in scored}
    lines.append("\n## Idea families already explored (do not re-discover)")
    related_ideas = [i for i in ideas if i.get("run_id") in overlapping_run_ids]
    if not related_ideas:
        lines.append("- (none recorded)")
    else:
        for i in related_ideas[:12]:
            tq = (i.get("title_or_question") or "")[:140].replace("\n", " ")
            lines.append(f"- `{i.get('idea_id')}` ({i.get('status','?')}) — {tq}")

    # Section 3 — papers already in pool (just paper_keys, codex can dedupe)
    overlap_paper_keys: set[str] = set()
    for i in related_ideas:
        for k in i.get("cited_paper_keys") or []:
            overlap_paper_keys.add(k)
    if overlap_paper_keys:
        lines.append("\n## Papers already cited by overlapping prior runs")
        for k in sorted(overlap_paper_keys)[:30]:
            lines.append(f"- `{k}`")
        if len(overlap_paper_keys) > 30:
            lines.append(f"- ... and {len(overlap_paper_keys) - 30} more (see {wiki_root}/ideas.jsonl)")

    digest = "\n".join(lines)
    if len(digest) > args.max_chars:
        digest = digest[: args.max_chars] + "\n\n_...digest truncated to fit max-chars budget_"
    out_path.write_text(digest, encoding="utf-8")
    print(f"[query_wiki] wrote {len(digest)} chars to {out_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
