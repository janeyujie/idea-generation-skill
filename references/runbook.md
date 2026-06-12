# Idea Generation Runbook

This runbook keeps the execution policy for `idea-generation`. Keep
`SKILL.md` as the entrypoint; use this file when running a full idea-generation
job or debugging stage behavior.

## Mental Model

```text
target -> directions -> task queue -> seed -> hypothesis -> idea -> report
```

- `direction`: a slice of the target topic worth investigating.
- `seed`: a specific, evidence-backed research gap.
- `hypothesis`: a falsifiable claim about how to address a seed.
- `idea`: a concrete paper proposal with method, data, baselines, ablations,
  risks, and validation plan.

## State Files

Use workspace artifacts as the state machine. Do not rely on hidden memory.

| File | Writer | Notes |
|---|---|---|
| `problem_anchor.json` | orchestrator | Frozen target and drift guard |
| `target_analysis.json` | orchestrator | Directions and novelty bar |
| `task_queue.json` | orchestrator | Pending/in-progress/completed task records |
| `information_pool.json` | `update_info_pool.py` | Paper/web evidence store |
| `proposals.json` | orchestrator | Seeds, hypotheses, and ideas |
| `final_report.md` | orchestrator | Reviewer-readable report |

`task_queue.json` should be small enough to inspect manually:

```json
{
  "pending": [],
  "in_progress": [],
  "completed": []
}
```

Each task should use this shape:

```json
{
  "task_id": "seeds_dir1_gap_scan",
  "stage": "seed",
  "description": "Find recent work and unresolved limitations for direction 1.",
  "agent_count": 2,
  "context": {"direction_id": "dir_1"}
}
```

Completed task results should summarize what the orchestrator needs next:

```json
{
  "task_id": "seeds_dir1_gap_scan",
  "paper_keys": ["arxiv:2401.12345"],
  "web_urls": [],
  "findings": [
    {
      "finding_type": "gap",
      "statement": "Specific, source-grounded finding.",
      "evidence_quality": "moderate",
      "source_key": "arxiv:2401.12345"
    }
  ],
  "new_gaps": [],
  "suggested_tasks": []
}
```

## Stage 0: Anchor And Scope

Write `problem_anchor.json` before search:

- `problem_statement`: frozen restatement of the user's target.
- `core_keywords`: 3-12 technical anchors used for drift checks.
- `out_of_scope`: tangential directions to avoid.
- `max_primary_claims`: usually 1-2.

Then run prior-memory lookup when the wiki is configured:

```bash
python3 "$SKILL_DIR/scripts/query_wiki.py" \
  --anchor problem_anchor.json --out wiki_digest.md
```

Write `target_analysis.json` with:

- `target_summary`
- `research_directions`: 3-6 directions with rationale and priority
- `contribution_shape`: `method`, `benchmark`, `evaluation`, `dataset`,
  `systems`, or `hybrid`
- `novelty_bar`
- `negative_space`: nearby ideas to reject as too obvious

If important user inputs are missing, ask once. If the user does not answer,
make explicit assumptions in `target_analysis.json`.

## Supervisor Loop

Run this loop inside each stage until the stage gate passes or the budget is
exhausted.

1. Reflect:
   - summarize progress in 2-3 sentences;
   - list concrete information gaps;
   - judge coverage and evidence quality;
   - decide `not_ready`, `nearly_ready`, or `ready_to_synthesize`.
2. Review the queue:
   - add tasks for new information gaps;
   - delete tasks made obsolete by completed evidence;
   - replace broad or duplicated tasks with narrower ones.
3. Act:
   - `TASK_REVIEW`: only mutate the queue and loop;
   - `DISPATCH`: move selected pending tasks to `in_progress`;
   - `SYNTHESIZE`: create or promote proposals for the current stage;
   - `FINISH`: only after the ideas stage passes.

Only the orchestrator mutates `task_queue.json`.

## Dispatch Model

For each dispatched `ResearchTask`, use Codex subagents in parallel when the
host supports agent-team execution.

Subagent prompt contract:

- Give one task, the current stage, relevant parent proposal IDs, and source
  constraints.
- Ask for search queries, source-backed findings, paper keys, unresolved
  uncertainties, and suggested follow-up tasks.
- Do not ask subagents to write shared artifacts.
- Do not pass the entire repository unless needed; keep context scoped.

The orchestrator merges all hit files sequentially:

```bash
python3 "$SKILL_DIR/scripts/update_info_pool.py" \
  --hits hits_task_<task_id>.json \
  --pool information_pool.json \
  --tag <stage>:<task_id>
```

Parallelize search execution and subagent analysis. Do not parallelize writes to
the same `information_pool.json`.

## Stage Gates

### Seed

Goal: identify evidence-backed research gaps.

A seed must include:

- `details.target_gap`
- `details.gap_type`
- `details.gap_evidence`
- `details.possible_approaches`
- `confidence`

Reject a seed if it says only "better performance", "more efficient", or
"combine A with B" without a concrete failure mode and citeable evidence.

### Hypothesis

Goal: promote strong seeds into falsifiable claims.

Promote only seeds that pass:

- novelty against nearest prior work;
- falsifiability through measurable failure conditions;
- tractability with plausible data, baselines, and compute.

A hypothesis must include `parent_seed_id`, `details.core_claim`,
`details.validation_plan` or `details.minimal_validation`,
`details.falsification_signal`, and cited `nearest_prior_work`.

### Idea

Goal: promote defensible hypotheses into paper-shaped proposals.

Each finalist idea must include:

- `title`
- `contribution_type`
- `novelty_claim`
- `nearest_prior_work`
- `research_question`
- `method_core`
- `datasets`
- `baselines`
- `metrics` or `success_criteria`
- `ablations`
- `key_risks`
- `kill_conditions`

Prefer one strong idea over several thin ones. If two ideas share the same
method and evaluation, merge them or drop the weaker one.

## Critique And Report

Run these checks before final reporting:

- novelty: what nearest prior work might make this incremental?
- evidence: which claims lack source-backed support?
- feasibility: what data, baseline, implementation, or metric is missing?
- kill argument: write a hostile rejection paragraph and 3-8 charges for every
  finalist idea, then answer each charge in `proposals[].revisions[]`.

`final_report.md` must contain:

1. Executive summary
2. Target & directions
3. Selected ideas
4. Evidence map
5. Limitations and next steps

Under **Selected ideas**, write one markdown subsection per finalist idea. The
heading must contain the `proposal_id` and, when available, the title. Each
subsection should let a reviewer judge the paper without opening
`proposals.json`.

Use inline citations such as `[arxiv:2401.12345]`. Every cited paper key must
exist in `information_pool.json`.

## Failure Handling

- No API keys or no public web access: declare offline mode, reduce
  `min_citations_per_seed` to 0, and mark speculative evidence clearly.
- Search returns no useful hits: broaden keywords twice, try survey-paper
  queries, then abandon the direction with rationale.
- Subagents disagree: keep the stage running, add a review note, and create a
  targeted follow-up task.
- Helper script error: read stderr, fix the input, and retry once. If one
  provider fails persistently, fall back to another and record the degradation.
- Schema validation failure: fix the artifact, not the schema.

## Helper Scripts

Run scripts with `python3 "$SKILL_DIR/scripts/<name>.py" --help`.

| Script | When to use |
|---|---|
| `query_wiki.py` | Start of run, after `problem_anchor.json` |
| `search_papers.py` | Main retrieval path |
| `expand_citations.py` | Citation expansion for known paper keys |
| `update_info_pool.py` | Merge every hit batch into `information_pool.json` |
| `verify_papers.py` | Verify all pool paper keys before validation |
| `validate_artifacts.py` | Schema, drift, citation, and quality gate |
| `publish_to_wiki.py` | Publish a successful run to the cross-run wiki |
