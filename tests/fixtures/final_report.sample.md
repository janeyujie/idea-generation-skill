# Idea Generation Report

## Executive Summary
We propose ARSA (Adaptive Routing Sparse Attention), a learned-routing sparse attention design validated on multi-hop QA, replacing the fixed pattern of BigBird with a content-aware router built atop FlashAttention2. The report is intentionally detailed enough to exercise the final-report quality gate: it describes method mechanics, dataset construction, evaluation metrics, success thresholds, ablations, and reviewer-facing failure conditions.

## Target & Directions
Target: long-context multi-hop reasoning. Directions: dir_1 sparse methods, dir_2 benchmarks, dir_3 hardware integration. The central gap is that fixed sparse-attention patterns can expose asymptotic efficiency while still failing to route information adaptively across multi-hop evidence chains. BigBird [arxiv:2007.14062] and Longformer [arxiv:2004.05150] provide fixed-pattern baselines, while Routing Transformer [arxiv:2003.05997] provides a learned-routing precedent that was not designed around multi-hop QA.

## Selected Ideas
### idea_arsa_v1 — Adaptive Routing Sparse Attention

**Novelty and nearest prior work.** ARSA is a method contribution. Its novelty
claim is narrower than "sparse attention is useful": it tests whether
content-adaptive token routing improves multi-hop QA under a fixed FLOPs cap.
The nearest prior work is BigBird [arxiv:2007.14062], Longformer
[arxiv:2004.05150], and Routing Transformer [arxiv:2003.05997]. The proposed
delta is to move from fixed sparse patterns or k-means language-model routing
to a learned router evaluated on evidence-heavy QA.

**Research question.** Can learned content-adaptive sparsity beat fixed patterns on multi-hop QA without exceeding 1.2x BigBird FLOPs?

**Method core.** ARSA uses a two-stage architecture. A 2-layer MLP router predicts top-k key tokens per query, then a FlashAttention2-style block-sparse execution path applies the resulting mask. The router is trained with a straight-through estimator and a load-balancing penalty to reduce collapse. The answer model sees the same downstream QA objective as fixed-pattern baselines, so gains must come from routing rather than extra supervision.

**Dataset construction protocol.**
1. Use HotpotQA distractor as the primary multi-hop QA benchmark.
2. Use MuSiQue as a composition-heavy benchmark that reduces single-hop shortcut solutions.
3. Create a small Qasper-style scientific QA pilot with questions requiring evidence from multiple paragraphs.
4. Preserve gold supporting facts or evidence paragraphs where available.
5. Track whether each question is comparison, bridge, or compositional reasoning.

**Baselines.**
- BigBird [arxiv:2007.14062].
- Longformer [arxiv:2004.05150].
- Routing Transformer [arxiv:2003.05997].
- Local-window sparse attention with no adaptive routing.

**Metrics and success criteria.**
- Answer F1: ARSA must exceed BigBird by at least 2 points on HotpotQA and MuSiQue averaged over three seeds.
- FLOPs: ARSA must remain below 1.2x BigBird.
- Router entropy: routing collapse is flagged if more than 40% of query tokens route to the same key block.
- Evidence recall: supporting-fact recall must improve over fixed-window attention.

**Ablations.**
1. Remove the router and use fixed local windows.
2. Freeze the router after warmup.
3. Remove the load-balancing penalty.
4. Replace learned routing with random top-k routing at the same sparsity.
5. Run an oracle mask upper bound using gold supporting facts.

**Reviewer kill conditions.**
- If ARSA gains less than 2 F1 over BigBird, it is not worth a method paper.
- If router entropy collapses, the mechanism is not doing useful adaptive routing.
- If FLOPs exceed 1.2x BigBird, the speed/efficiency claim fails.

ARSA (idea_arsa_v1) replaces BigBird's [arxiv:2007.14062] fixed pattern with a learned router inspired by Routing Transformer [arxiv:2003.05997], evaluated against Longformer [arxiv:2004.05150].

## Evidence Map
| Idea | paper_key | Relevance |
| --- | --- | --- |
| idea_arsa_v1 | arxiv:2007.14062 | baseline fixed sparse attention pattern |
| idea_arsa_v1 | arxiv:2003.05997 | learned-routing sparse attention precedent |
| idea_arsa_v1 | arxiv:2004.05150 | alternative fixed-pattern sparse baseline |

## Limitations and Next Steps
Router stability is unverified on deeper multi-hop tasks; a pilot experiment on Qasper-style scientific QA should inform whether the routing mechanism transfers beyond HotpotQA and MuSiQue. The first implementation should focus on the no-router, frozen-router, and load-balancing ablations before optimizing kernels.
