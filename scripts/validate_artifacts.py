"""validate_artifacts — hard quality gate. Run before terminating the skill.

Checks:
1. Required artifacts exist: target_analysis.json, proposals.json,
   information_pool.json, final_report.md.
2. Each JSON validates against its schema (uses jsonschema if available, else
   minimal hand-rolled checks for required fields).
3. Business rules:
   - proposals.json contains >= min_seeds seeds, >= min_hypotheses hypotheses,
     >= min_ideas ideas (defaults 3 / 2 / 2; override via --min-seeds etc.).
   - Every hypothesis has parent_seed_id pointing to an existing seed.
   - Every idea has parent_hypothesis_id pointing to an existing hypothesis.
   - Every paper_key cited anywhere (gap_evidence, evidence_for, evidence_against,
     evidence_trace.items, nearest_prior_work, body of final_report.md) exists
     in information_pool.json.papers.
   - Each seed cites >= min_citations_per_seed papers (default 2).
   - final_report.md contains the five mandatory sections.
   - final_report.md contains one detailed markdown subsection per finalist idea.

Exit code 0 = all good. Exit code 1 = violations (printed to stderr & --report).

Usage:
    python3 validate_artifacts.py --workdir .
    python3 validate_artifacts.py --workdir . --min-seeds 2 --min-citations-per-seed 1
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

try:
    import jsonschema  # type: ignore
    _HAS_JSONSCHEMA = True
except ImportError:
    _HAS_JSONSCHEMA = False

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "schemas"

REQUIRED_REPORT_SECTIONS = [
    re.compile(r"^#+\s*(Executive\s+summary|执行摘要)", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^#+\s*(Target\s*&?\s*directions?|研究目标|研究方向)", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^#+\s*(Selected\s+ideas|候选\s*ideas|入选\s*ideas|入选研究构想)", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^#+\s*(Evidence\s+map|证据地图|引用矩阵)", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^#+\s*(Limitations?|限制|局限|Next\s+steps?|下一步|未来工作)", re.IGNORECASE | re.MULTILINE),
]

REPORT_IDEA_DEPTH_PATTERNS = {
    "novelty": re.compile(r"(novelty|novel|nearest\s+prior|prior\s+work|contribution\s+type|创新|新颖|已有工作|相关工作)", re.IGNORECASE),
    "method": re.compile(r"(method|方法|methodology|proposed\s+method|核心方法|method\s+core)", re.IGNORECASE),
    "dataset": re.compile(r"(dataset|benchmark|data\s+construction|dataset\s+construction|数据|基准|评测集)", re.IGNORECASE),
    "baseline": re.compile(r"(baseline|baselines|对比方法|基线)", re.IGNORECASE),
    "metric": re.compile(r"(metric|metrics|success\s+criteria|success\s+threshold|threshold|指标|成功标准|阈值)", re.IGNORECASE),
    "ablation": re.compile(r"(ablation|ablations|消融)", re.IGNORECASE),
    "risk": re.compile(r"(risk|risks|kill\s+condition|kill\s+conditions|failure\s+condition|limitation|风险|失败条件)", re.IGNORECASE),
}


def _heading_spans(text: str) -> list[tuple[int, int, str]]:
    headings: list[tuple[int, int, str]] = []
    for m in re.finditer(r"^(#{1,6})\s+(.+?)\s*$", text, re.MULTILINE):
        headings.append((m.start(), len(m.group(1)), m.group(2).strip()))
    return headings


def _section_for_heading(text: str, heading_start: int, heading_level: int, headings: list[tuple[int, int, str]]) -> str:
    end = len(text)
    for start, level, _title in headings:
        if start <= heading_start:
            continue
        if level <= heading_level:
            end = start
            break
    return text[heading_start:end]


def _report_section_for_idea(text: str, idea_id: str, title: str = "") -> str:
    headings = _heading_spans(text)
    needles = [idea_id.lower()]
    if title:
        needles.append(title.lower())
    for start, level, htitle in headings:
        h_lower = htitle.lower()
        if any(n and n in h_lower for n in needles):
            return _section_for_heading(text, start, level, headings)
    return ""


def _wordish_count(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9_\-:/]+|[\u4e00-\u9fff]", text))


class Violations:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def err(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    def ok(self) -> bool:
        return not self.errors


def _load_json(path: Path, v: Violations) -> Any:
    if not path.is_file():
        v.err(f"missing required artifact: {path.name}")
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        v.err(f"{path.name}: invalid JSON: {e}")
        return None


def _validate_schema(data: Any, schema_name: str, v: Violations) -> None:
    if not _HAS_JSONSCHEMA:
        v.warn(f"jsonschema not installed; skipping schema validation of {schema_name}")
        return
    schema_path = SCHEMA_DIR / schema_name
    if not schema_path.is_file():
        v.warn(f"schema not found: {schema_path}; skipping")
        return
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(schema).validate(data)  # type: ignore
    except jsonschema.ValidationError as e:  # type: ignore
        v.err(f"{schema_name}: schema violation at path {list(e.absolute_path)} — {e.message}")
    except jsonschema.SchemaError as e:  # type: ignore
        v.warn(f"{schema_name}: schema is invalid: {e.message}")


def _collect_paper_keys_from_proposal(p: dict[str, Any]) -> set[str]:
    keys: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, val in node.items():
                if k == "paper_key" and isinstance(val, str) and val.strip():
                    keys.add(val.strip())
                elif k == "nearest_prior_work" and isinstance(val, list):
                    keys.update(s.strip() for s in val if isinstance(s, str) and s.strip())
                else:
                    walk(val)
        elif isinstance(node, list):
            for it in node:
                walk(it)

    walk(p)
    return keys


def _collect_paper_keys_from_report(text: str) -> set[str]:
    # patterns: [arxiv:XXXX], [s2:abc], [doi:...], [title:hash], or paper_key=...
    keys: set[str] = set()
    for m in re.finditer(r"\[(arxiv:[^\]\s]+|s2:[^\]\s]+|doi:[^\]\s]+|title:[^\]\s]+)\]", text):
        keys.add(m.group(1))
    return keys


def _title_record_has_primary_identifier(rec: Any) -> bool:
    """A title:* citation is only acceptable when no primary identifier exists."""
    if not isinstance(rec, dict):
        return False
    identifier_fields = (
        "doi", "arxiv_id", "arxiv_alias", "s2_paper_id", "semantic_scholar_id",
        "paper_id", "corpus_id",
    )
    for field in identifier_fields:
        value = rec.get(field)
        if isinstance(value, str) and value.strip():
            return True
    for field in ("url", "pdf_url"):
        value = rec.get(field)
        if isinstance(value, str) and re.search(r"(doi\.org|arxiv\.org/(abs|pdf))", value, re.IGNORECASE):
            return True
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--min-seeds", type=int, default=int(os.getenv("IDEAGEN_MIN_SEEDS", "3")))
    ap.add_argument("--min-hypotheses", type=int, default=int(os.getenv("IDEAGEN_MIN_HYPOTHESES", "2")))
    ap.add_argument("--min-ideas", type=int, default=int(os.getenv("IDEAGEN_MIN_IDEAS", "2")))
    ap.add_argument("--min-citations-per-seed", type=int, default=int(os.getenv("IDEAGEN_MIN_CITATIONS_PER_SEED", "2")))
    ap.add_argument("--max-unresolved-per-idea", type=int, default=int(os.getenv("IDEAGEN_MAX_UNRESOLVED_PER_IDEA", "1")),
                    help="Max kill_argument unresolved charges allowed on a shippable idea")
    ap.add_argument("--require-anchor", action="store_true", default=os.getenv("IDEAGEN_REQUIRE_ANCHOR", "1") not in {"", "0", "false"},
                    help="Require problem_anchor.json and check drift on every idea (default ON)")
    ap.add_argument("--require-verified-citations", action="store_true",
                    default=os.getenv("IDEAGEN_REQUIRE_VERIFIED", "1") not in {"", "0", "false"},
                    help="Require every cited paper_key to be verified in pool (default ON)")
    ap.add_argument("--report", default="", help="Optional: write violations to this file in addition to stderr")
    ap.add_argument("--lenient", action="store_true", help="Downgrade business-rule errors to warnings (use when offline)")
    args = ap.parse_args()

    workdir = Path(args.workdir).resolve()
    v = Violations()

    target = _load_json(workdir / "target_analysis.json", v)
    proposals_doc = _load_json(workdir / "proposals.json", v)
    pool = _load_json(workdir / "information_pool.json", v)
    report_path = workdir / "final_report.md"
    if not report_path.is_file():
        v.err("missing required artifact: final_report.md")
    report_text = report_path.read_text(encoding="utf-8") if report_path.is_file() else ""

    # --- problem anchor (drift detection) ----------------------------------
    anchor: dict[str, Any] | None = None
    anchor_path = workdir / "problem_anchor.json"
    if args.require_anchor:
        if not anchor_path.is_file():
            (v.err if not args.lenient else v.warn)(
                "missing problem_anchor.json — write it in Step 0 with core_keywords for drift detection")
        else:
            try:
                anchor = json.loads(anchor_path.read_text(encoding="utf-8"))
                _validate_schema(anchor, "problem_anchor.schema.json", v)
            except json.JSONDecodeError as e:
                v.err(f"problem_anchor.json: invalid JSON: {e}")
                anchor = None

    if target is not None:
        _validate_schema(target, "target_analysis.schema.json", v)
    if proposals_doc is not None:
        _validate_schema(proposals_doc, "proposals.schema.json", v)
    if pool is not None:
        _validate_schema(pool, "information_pool.schema.json", v)

    # --- business rules ----------------------------------------------------
    seeds: dict[str, dict[str, Any]] = {}
    hypotheses: dict[str, dict[str, Any]] = {}
    ideas: dict[str, dict[str, Any]] = {}
    if isinstance(proposals_doc, dict):
        for p in (proposals_doc.get("proposals") or []):
            if not isinstance(p, dict):
                continue
            pid = p.get("proposal_id")
            ml = p.get("maturity_level")
            if not isinstance(pid, str):
                continue
            if ml == "seed":
                seeds[pid] = p
            elif ml == "hypothesis":
                hypotheses[pid] = p
            elif ml == "idea":
                ideas[pid] = p

    business = v.warn if args.lenient else v.err
    pool_keys: set[str] = set((pool or {}).get("papers", {}).keys()) if isinstance(pool, dict) else set()

    if len(seeds) < args.min_seeds:
        business(f"only {len(seeds)} seeds; need >= {args.min_seeds}")
    if len(hypotheses) < args.min_hypotheses:
        business(f"only {len(hypotheses)} hypotheses; need >= {args.min_hypotheses}")
    if len(ideas) < args.min_ideas:
        business(f"only {len(ideas)} ideas; need >= {args.min_ideas}")

    # --- idea quality metadata -------------------------------------------
    required_idea_detail_fields = (
        "title",
        "contribution_type",
        "novelty_claim",
        "nearest_prior_work",
        "research_question",
        "method_core",
        "datasets",
        "baselines",
        "ablations",
        "key_risks",
        "kill_conditions",
    )
    for iid, idea in ideas.items():
        details = idea.get("details") if isinstance(idea.get("details"), dict) else {}
        for field in required_idea_detail_fields:
            value = details.get(field)
            if value is None or value == "" or value == []:
                business(f"idea {iid}: details.{field} is required for a finalist idea")
        if not (details.get("metrics") or details.get("success_criteria")):
            business(f"idea {iid}: needs details.metrics or details.success_criteria")
        nearest = details.get("nearest_prior_work")
        if isinstance(nearest, list):
            for key in nearest:
                if isinstance(key, str) and key and key not in pool_keys:
                    business(f"idea {iid}: nearest_prior_work paper_key {key!r} not in information_pool.json")

    # --- drift check: every idea.research_question must hit ≥1 anchor keyword
    if anchor and anchor.get("core_keywords"):
        anchor_kw_lower = [str(k).lower() for k in anchor["core_keywords"] if isinstance(k, str)]
        for iid, i in ideas.items():
            details = i.get("details") or {}
            rq = (details.get("research_question") or "").lower()
            if not any(kw in rq for kw in anchor_kw_lower):
                business(
                    f"idea {iid}: research_question contains none of the anchor keywords "
                    f"{anchor['core_keywords'][:6]}; possible scope drift")

    # --- kill_argument coverage: every shippable idea must have one ----
    for iid, i in ideas.items():
        revisions = i.get("revisions") or []
        ka_revs = [r for r in revisions if isinstance(r, dict) and r.get("kill_argument")]
        if not ka_revs:
            business(f"idea {iid}: missing kill_argument revision; run the adversarial kill-argument pass before shipping")
            continue
        ka = ka_revs[-1]["kill_argument"]
        unresolved = int(ka.get("unresolved", 0) or 0)
        if unresolved > args.max_unresolved_per_idea:
            business(
                f"idea {iid}: kill_argument has {unresolved} unresolved charges "
                f"(max allowed = {args.max_unresolved_per_idea}); revise details before shipping")

    if not pool_keys and not args.lenient:
        v.warn("information_pool.json has zero papers — run is fully offline; consider --lenient")

    # verified-paper enforcement: every cited paper_key in proposals or report
    # must have verified=true (or 'title_softpass') in pool. Run verify_papers.py first.
    pool_papers = (pool or {}).get("papers", {}) if isinstance(pool, dict) else {}
    def _is_verified(key: str) -> bool:
        rec = pool_papers.get(key)
        if not isinstance(rec, dict):
            return False
        v_flag = rec.get("verified")
        return v_flag is True or v_flag == "title_softpass"

    cited_in_proposals: set[str] = set()
    for p in (proposals_doc or {}).get("proposals", []) if isinstance(proposals_doc, dict) else []:
        cited_in_proposals |= _collect_paper_keys_from_proposal(p) if isinstance(p, dict) else set()
    cited_in_report = _collect_paper_keys_from_report(report_text) if report_text else set()
    cited_keys = cited_in_proposals | cited_in_report

    for key in cited_keys & pool_keys:
        if key.startswith("title:") and _title_record_has_primary_identifier(pool_papers.get(key)):
            business(
                f"title:* citation {key!r} has a primary identifier; cite the DOI/arXiv/S2 key instead "
                "of creating a title_softpass alias")

    if args.require_verified_citations and pool_papers:
        # Sample one paper to detect whether verify_papers.py was run.
        any_verified_field = any("verified" in p for p in pool_papers.values() if isinstance(p, dict))
        if not any_verified_field:
            business("information_pool.json has no `verified` field on any paper — "
                     "run verify_papers.py before validate_artifacts.py")
        else:
            for key in cited_keys & pool_keys:
                if not _is_verified(key):
                    business(f"paper_key {key!r} cited but verified=false (likely hallucinated or unreachable); "
                             f"either remove the citation or document it under Limitations")

    # parent linkage
    for hid, h in hypotheses.items():
        parent = h.get("parent_seed_id")
        if not isinstance(parent, str) or not parent.strip():
            v.err(f"hypothesis {hid} missing parent_seed_id")
        elif parent not in seeds:
            v.err(f"hypothesis {hid} parent_seed_id={parent!r} not found among seeds")
    for iid, i in ideas.items():
        parent = i.get("parent_hypothesis_id")
        if not isinstance(parent, str) or not parent.strip():
            v.err(f"idea {iid} missing parent_hypothesis_id")
        elif parent not in hypotheses:
            v.err(f"idea {iid} parent_hypothesis_id={parent!r} not found among hypotheses")

    # citation coverage
    for sid, s in seeds.items():
        cited = _collect_paper_keys_from_proposal(s)
        in_pool = cited & pool_keys
        if pool_keys and len(in_pool) < args.min_citations_per_seed:
            business(f"seed {sid} cites only {len(in_pool)} pool papers; need >= {args.min_citations_per_seed}")
        # missing-from-pool keys
        missing = cited - pool_keys
        for mk in missing:
            business(f"seed {sid} cites paper_key {mk!r} not in information_pool.json")

    for hid, h in hypotheses.items():
        cited = _collect_paper_keys_from_proposal(h)
        for mk in cited - pool_keys:
            business(f"hypothesis {hid} cites paper_key {mk!r} not in information_pool.json")

    for iid, i in ideas.items():
        cited = _collect_paper_keys_from_proposal(i)
        for mk in cited - pool_keys:
            business(f"idea {iid} cites paper_key {mk!r} not in information_pool.json")

    # report sections
    if report_text:
        for pat in REQUIRED_REPORT_SECTIONS:
            if not pat.search(report_text):
                v.err(f"final_report.md missing required section matching: {pat.pattern!r}")
        for iid, idea in ideas.items():
            details = idea.get("details") or {}
            title = str(details.get("title") or "")
            section = _report_section_for_idea(report_text, iid, title)
            if not section:
                business(f"idea {iid} report section missing; final_report.md must expand every finalist idea")
                continue
            if _wordish_count(section) < 250:
                business(
                    f"idea {iid} report section too thin ({_wordish_count(section)} tokens); "
                    "include method, dataset construction, baselines, metrics, ablations, and risks")
            missing_depth = [
                name for name, pattern in REPORT_IDEA_DEPTH_PATTERNS.items()
                if not pattern.search(section)
            ]
            if missing_depth:
                business(
                    f"idea {iid} report section missing required depth fields: {', '.join(missing_depth)}")
        # report citations exist in pool
        for k in _collect_paper_keys_from_report(report_text):
            if pool_keys and k not in pool_keys:
                business(f"final_report.md cites paper_key {k!r} not in information_pool.json")

    # --- output ------------------------------------------------------------
    msg_lines: list[str] = []
    if v.errors:
        msg_lines.append("[validate_artifacts] ERRORS:")
        for e in v.errors:
            msg_lines.append(f"  - {e}")
    if v.warnings:
        msg_lines.append("[validate_artifacts] WARNINGS:")
        for w in v.warnings:
            msg_lines.append(f"  - {w}")
    if not v.errors and not v.warnings:
        msg_lines.append("[validate_artifacts] OK — all artifacts valid.")
    out = "\n".join(msg_lines)
    print(out, file=sys.stderr)
    if args.report:
        Path(args.report).write_text(out + "\n", encoding="utf-8")
    return 0 if v.ok() else 1


if __name__ == "__main__":
    sys.exit(main())
