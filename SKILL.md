---
name: idea-generation
description: Use when the user asks for publishable research ideas, research gaps, falsifiable hypotheses, proposal generation, literature-grounded idea discovery, paper idea brainstorming, or a final research-idea report from a target topic.
---
# Idea Generation

Generate literature-grounded research ideas through a three-stage ladder:

```text
seed -> hypothesis -> idea
```

Use one single orchestrator to own shared artifacts. The orchestrator maintains
the task queue, dispatches bounded research tasks to Codex subagents when the
host supports agent-team execution, merges evidence, and decides when each
stage is ready to synthesize.

## Non-Negotiables

- Freeze the target in `problem_anchor.json` before search; do not let later
  ideas drift away from its `core_keywords`.
- Every seed, hypothesis, and idea must cite paper keys that exist in
  `information_pool.json`. Never invent citations.
- Do not hand-edit `information_pool.json`; merge hit files with
  `scripts/update_info_pool.py`.
- Do not run multiple `update_info_pool.py` processes against the same pool concurrently.
  Parallelize searches and subagent research only, then merge hit files sequentially.
- Do not create `title:*` aliases for papers that already have arXiv, DOI, or
  S2 identifiers.
- Final ideas must be paper-shaped: title, contribution type, novelty claim,
  nearest prior work, method, datasets, baselines, metrics, ablations, risks,
  and kill conditions.

## Paths

```bash
SKILL_DIR="${CODEX_HOME:-$HOME/.codex}/skills/idea-generation"
```

In this repository the source copy is
`fastapi_app/codex_skills/idea-generation`; the Paper2Any runtime copies it to
`$CODEX_HOME/skills/idea-generation`.

## Required Artifacts

Write these files in the task output directory:

| File | Purpose |
|---|---|
| `problem_anchor.json` | Frozen target, keywords, out-of-scope guard |
| `target_analysis.json` | Target summary and 3-6 research directions |
| `task_queue.json` | Current pending/in-progress/completed research tasks |
| `information_pool.json` | Deduped paper/web evidence keyed by `paper_key` |
| `proposals.json` | Seeds, hypotheses, and ideas using `maturity_level` |
| `final_report.md` | Human-readable report sourced from `proposals.json` |
| `verify_report.json` | Citation verification result |

## Core Loop

Read `references/runbook.md` for the detailed task model, stage gates, and
failure handling.

1. Anchor: write `problem_anchor.json`, then optionally run `query_wiki.py`.
2. Scope: write `target_analysis.json` with research directions and reject
   obviously out-of-scope branches.
3. For each stage, run the same supervisor loop:
   - reflect on coverage, gaps, and quality;
   - update `task_queue.json` with add/delete/replace operations;
   - dispatch ready tasks to Codex subagents in parallel when available;
   - merge returned hits sequentially into `information_pool.json`;
   - synthesize only from pooled evidence and completed task findings.
4. Stage order:
   - `seed`: evidence-backed gaps and possible approaches;
   - `hypothesis`: falsifiable claims promoted from seeds;
   - `idea`: paper-shaped proposals promoted from hypotheses.
5. Stress-test finalist ideas with novelty, evidence, feasibility, and
   adversarial kill-argument checks. Revise or drop weak ideas.
6. Report: write `final_report.md` from `proposals.json`, not from memory.
7. Verify:

```bash
python3 "$SKILL_DIR/scripts/verify_papers.py" \
  --pool information_pool.json --report verify_report.json
python3 "$SKILL_DIR/scripts/validate_artifacts.py" \
  --workdir . \
  --min-seeds <min_seeds> \
  --min-hypotheses <min_hypotheses> \
  --min-ideas <min_ideas> \
  --min-citations-per-seed <min_citations_per_seed>
```

Fix every validation failure. Do not weaken schemas or silence the validator.
After validation exits 0, publish memory with `publish_to_wiki.py` when the run
should be reusable by future idea-generation tasks.

## Subagent Contract

Subagents are research workers, not artifact owners.

- The orchestrator creates `ResearchTask` items with `task_id`, `stage`,
  `description`, `agent_count`, and `context`.
- Subagents may search, inspect sources, summarize evidence, and propose
  findings.
- Subagents must return source keys, hit files, findings, uncertainties, and
  suggested follow-up tasks.
- Subagents must not edit `task_queue.json`, `information_pool.json`,
  `proposals.json`, or `final_report.md`.
- If the host has no subagent support, run the same tasks sequentially in the
  orchestrator.

## Output Summary

End the chat reply with:

1. Run mode: online with API keys, public web, or offline.
2. Counts: seeds, hypotheses, ideas, cited papers in pool.
3. Three to five headline idea titles.
4. Any unmet gates and why.
5. Pointer to `final_report.md`.
