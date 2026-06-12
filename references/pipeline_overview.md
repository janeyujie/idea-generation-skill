---
purpose: Maintainer overview of the slim idea-generation skill.
audience: Maintainers extending or debugging this skill.
---

# Idea Generation Pipeline Overview

## Origin

This skill was distilled from `paperagent`
`backend/src/modules/idea_gen_v2`. The upstream module used a LangGraph
workflow with supervisor, dispatch, synthesis, critique, validation, and report
nodes. The skill keeps the intellectual model but drops the graph harness and
the migrated prompt library.

## Preserved Core

```text
target -> task queue -> seed -> hypothesis -> idea -> report
```

The central invariant is evidence discipline: every seed, hypothesis, and idea
must cite paper keys that exist in `information_pool.json`.

## Runtime Model

The Codex-side orchestrator owns all shared artifacts:

- `problem_anchor.json`
- `target_analysis.json`
- `task_queue.json`
- `information_pool.json`
- `proposals.json`
- `final_report.md`

The orchestrator runs the supervisor loop in-message:

1. reflect on progress and gaps;
2. review the task queue with add/delete/replace operations;
3. dispatch bounded research tasks to subagents when available;
4. merge returned hits sequentially into the pool;
5. synthesize or promote proposals when the stage is ready.

Subagents are optional execution workers. They may search, summarize, and return
evidence, but they must not write shared artifacts or decide stage transitions.

## Helper-Script Boundary

Helpers exist only for deterministic or external operations:

- `search_papers.py`: arXiv/OpenAlex/ai4Scholar/Exa search wrapper.
- `expand_citations.py`: Semantic Scholar citation expansion.
- `update_info_pool.py`: idempotent JSON merge and dedupe.
- `verify_papers.py`: paper-key verification.
- `validate_artifacts.py`: schema and quality gate.
- `query_wiki.py` / `publish_to_wiki.py`: optional cross-run memory.

Judgment stays in the orchestrator: task planning, relevance interpretation,
gap identification, hypothesis construction, idea synthesis, critique,
revision, and final report writing.

## Artifact Contract

`proposals.json` intentionally keeps the skill-facing artifact shape used by
the validator:

- hypotheses link with `parent_seed_id`;
- ideas link with `parent_hypothesis_id`;
- finalist ideas expose paper-shaped fields such as `method_core`, `datasets`,
  `baselines`, `metrics`, `ablations`, `key_risks`, and `kill_conditions`.

This differs from some upstream Pydantic field names, but it is more direct for
Codex-generated run artifacts and current validation tests.

## Known Limits

- No separate validation/mini-experiment stage is bundled.
- `task_queue.json` is a lightweight artifact, not a full LangGraph state.
- The skill no longer ships a `prompts/` directory; stage behavior should be
  expressed in `SKILL.md`, this overview, and `references/runbook.md`.
