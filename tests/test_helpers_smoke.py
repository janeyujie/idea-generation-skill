"""Smoke tests for idea-generation helper scripts.

Run with:
    pytest fastapi_app/codex_skills/idea-generation/tests -q
or
    python3 fastapi_app/codex_skills/idea-generation/tests/test_helpers_smoke.py
"""
from __future__ import annotations

import json
import importlib.util
import os
import subprocess
import sys
import tempfile
import asyncio
from pathlib import Path
import unittest

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPTS = SKILL_DIR / "scripts"
FIXTURES = Path(__file__).resolve().parent / "fixtures"


def run_script(name: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / name), *args],
        capture_output=True, text=True, env={**os.environ, "IDEAGEN_HTTP_TIMEOUT_SECONDS": "5"},
    )


class TestUpdateInfoPool(unittest.TestCase):
    def test_idempotent_merge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            hits = {
                "papers": [
                    {"paper_key": "arxiv:2007.14062", "title": "BigBird", "year": 2020, "source": "manual"},
                    {"paper_key": "arxiv:2003.05997", "title": "Routing Transformer", "year": 2021, "source": "manual"},
                ],
                "web_results": [{"url": "https://example.com/x", "title": "X", "source_provider": "manual"}],
                "errors": [], "summary": {},
            }
            (tdp / "hits.json").write_text(json.dumps(hits), encoding="utf-8")
            r1 = run_script("update_info_pool.py",
                            "--hits", str(tdp / "hits.json"),
                            "--pool", str(tdp / "pool.json"),
                            "--tag", "round1")
            self.assertEqual(r1.returncode, 0, r1.stderr)
            pool1 = json.loads((tdp / "pool.json").read_text(encoding="utf-8"))
            self.assertEqual(pool1["metadata"]["paper_count"], 2)
            self.assertEqual(pool1["metadata"]["web_count"], 1)
            # second merge with same hits → no growth, tags merge
            r2 = run_script("update_info_pool.py",
                            "--hits", str(tdp / "hits.json"),
                            "--pool", str(tdp / "pool.json"),
                            "--tag", "round2")
            self.assertEqual(r2.returncode, 0, r2.stderr)
            pool2 = json.loads((tdp / "pool.json").read_text(encoding="utf-8"))
            self.assertEqual(pool2["metadata"]["paper_count"], 2)
            self.assertIn("round1", pool2["papers"]["arxiv:2007.14062"]["tags"])
            self.assertIn("round2", pool2["papers"]["arxiv:2007.14062"]["tags"])

    def test_skips_records_without_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            hits = {"papers": [{"paper_key": "", "title": "no key"}, {"title": "missing field"}],
                    "web_results": [{"url": ""}], "errors": [], "summary": {}}
            (tdp / "hits.json").write_text(json.dumps(hits), encoding="utf-8")
            r = run_script("update_info_pool.py", "--hits", str(tdp / "hits.json"), "--pool", str(tdp / "pool.json"))
            self.assertEqual(r.returncode, 0, r.stderr)
            pool = json.loads((tdp / "pool.json").read_text(encoding="utf-8"))
            self.assertEqual(pool["metadata"]["paper_count"], 0)
            self.assertEqual(pool["_last_merge"]["skipped_papers"], 2)

    def test_concurrent_merges_do_not_corrupt_pool(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            pool_path = tdp / "pool.json"
            procs: list[subprocess.Popen[str]] = []
            for i in range(8):
                hits = {
                    "papers": [{"paper_key": f"arxiv:2401.{i:05d}", "title": f"Paper {i}", "source": "manual"}],
                    "web_results": [],
                    "errors": [],
                    "summary": {},
                }
                hits_path = tdp / f"hits_{i}.json"
                hits_path.write_text(json.dumps(hits), encoding="utf-8")
                procs.append(subprocess.Popen(
                    [sys.executable, str(SCRIPTS / "update_info_pool.py"),
                     "--hits", str(hits_path), "--pool", str(pool_path), "--tag", f"round{i}"],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                ))

            for proc in procs:
                stdout, stderr = proc.communicate(timeout=15)
                self.assertEqual(proc.returncode, 0, stderr or stdout)

            pool = json.loads(pool_path.read_text(encoding="utf-8"))
            self.assertEqual(pool["metadata"]["paper_count"], 8)
            for i in range(8):
                self.assertIn(f"arxiv:2401.{i:05d}", pool["papers"])


class TestValidateArtifacts(unittest.TestCase):
    """Drives validate_artifacts.py against a known-good fixture and a known-bad mutant."""

    def _write_workspace(self, tdp: Path, overrides: dict | None = None) -> None:
        ta = json.loads((FIXTURES / "target_analysis.sample.json").read_text(encoding="utf-8"))
        proposals = json.loads((FIXTURES / "proposals.sample.json").read_text(encoding="utf-8"))
        pool = json.loads((FIXTURES / "information_pool.sample.json").read_text(encoding="utf-8"))
        anchor = json.loads((FIXTURES / "problem_anchor.sample.json").read_text(encoding="utf-8"))
        report = (FIXTURES / "final_report.sample.md").read_text(encoding="utf-8")
        if overrides:
            proposals = overrides.get("proposals", proposals)
            pool = overrides.get("pool", pool)
            report = overrides.get("report", report)
            ta = overrides.get("target_analysis", ta)
            anchor = overrides.get("anchor", anchor)
        (tdp / "target_analysis.json").write_text(json.dumps(ta), encoding="utf-8")
        (tdp / "proposals.json").write_text(json.dumps(proposals), encoding="utf-8")
        (tdp / "information_pool.json").write_text(json.dumps(pool), encoding="utf-8")
        (tdp / "final_report.md").write_text(report, encoding="utf-8")
        (tdp / "problem_anchor.json").write_text(json.dumps(anchor), encoding="utf-8")

    def test_happy_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            self._write_workspace(tdp)
            r = run_script("validate_artifacts.py",
                           "--workdir", str(tdp),
                           "--min-seeds", "1", "--min-hypotheses", "1",
                           "--min-ideas", "1", "--min-citations-per-seed", "1")
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_broken_parent_link(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            proposals = json.loads((FIXTURES / "proposals.sample.json").read_text(encoding="utf-8"))
            for p in proposals["proposals"]:
                if p["maturity_level"] == "idea":
                    p["parent_hypothesis_id"] = "nonexistent"
            self._write_workspace(tdp, overrides={"proposals": proposals})
            r = run_script("validate_artifacts.py",
                           "--workdir", str(tdp),
                           "--min-seeds", "1", "--min-hypotheses", "1", "--min-ideas", "1")
            self.assertEqual(r.returncode, 1)
            self.assertIn("parent_hypothesis_id", r.stderr)

    def test_missing_report_section(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            self._write_workspace(tdp, overrides={"report": "# Idea Report\n\njust a stub"})
            r = run_script("validate_artifacts.py",
                           "--workdir", str(tdp),
                           "--min-seeds", "1", "--min-hypotheses", "1", "--min-ideas", "1")
            self.assertEqual(r.returncode, 1)
            self.assertIn("missing required section", r.stderr)

    def test_thin_report_without_idea_depth_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            report = """# Executive Summary
Short summary.

# Target & Directions
Target and directions.

# Selected Ideas
idea_arsa_v1 is a learned sparse attention idea using BigBird [arxiv:2007.14062].

# Evidence Map
| Idea | paper_key | Relevance |
|---|---|---|
| idea_arsa_v1 | arxiv:2007.14062 | baseline |

# Limitations and Next Steps
Run a pilot.
"""
            self._write_workspace(tdp, overrides={"report": report})
            r = run_script("validate_artifacts.py",
                           "--workdir", str(tdp),
                           "--min-seeds", "1", "--min-hypotheses", "1", "--min-ideas", "1")
            self.assertEqual(r.returncode, 1)
            self.assertIn("idea idea_arsa_v1 report section missing", r.stderr)

    def test_report_requires_per_idea_heading_not_inline_mentions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            repeated_detail = "\n".join([
                "The finalist idea idea_arsa_v1 has a method core based on an MLP router, "
                "a dataset construction protocol using HotpotQA and MuSiQue, baselines "
                "including BigBird and Longformer, metrics and success criteria with F1 "
                "and FLOPs thresholds, ablations for no-router and frozen-router variants, "
                "and risk or kill condition checks for routing collapse."
                for _ in range(10)
            ])
            report = f"""# Executive Summary
This report has substantial detail but intentionally omits a per-idea heading.

# Target & Directions
Target: long-context multi-hop reasoning using sparse attention.

# Selected Ideas
{repeated_detail}

ARSA cites BigBird [arxiv:2007.14062], Routing Transformer [arxiv:2003.05997],
and Longformer [arxiv:2004.05150].

# Evidence Map
| Idea | paper_key | Relevance |
|---|---|---|
| idea_arsa_v1 | arxiv:2007.14062 | baseline |
| idea_arsa_v1 | arxiv:2003.05997 | learned routing |
| idea_arsa_v1 | arxiv:2004.05150 | baseline |

# Limitations and Next Steps
The risk and kill condition remain routing collapse and excessive overhead.
"""
            self._write_workspace(tdp, overrides={"report": report})
            r = run_script("validate_artifacts.py",
                           "--workdir", str(tdp),
                           "--min-seeds", "1", "--min-hypotheses", "1", "--min-ideas", "1")
            self.assertEqual(r.returncode, 1)
            self.assertIn("idea idea_arsa_v1 report section missing", r.stderr)

    def test_finalist_idea_requires_quality_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            proposals = json.loads((FIXTURES / "proposals.sample.json").read_text(encoding="utf-8"))
            for p in proposals["proposals"]:
                if p["maturity_level"] == "idea":
                    p["details"].pop("title", None)
                    p["details"].pop("novelty_claim", None)
                    p["details"].pop("nearest_prior_work", None)
            self._write_workspace(tdp, overrides={"proposals": proposals})
            r = run_script("validate_artifacts.py",
                           "--workdir", str(tdp),
                           "--min-seeds", "1", "--min-hypotheses", "1", "--min-ideas", "1")
            self.assertEqual(r.returncode, 1)
            self.assertIn("idea idea_arsa_v1: details.title is required", r.stderr)
            self.assertIn("idea idea_arsa_v1: details.novelty_claim is required", r.stderr)
            self.assertIn("idea idea_arsa_v1: details.nearest_prior_work is required", r.stderr)

    def test_report_citation_missing_from_pool_is_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            report = (FIXTURES / "final_report.sample.md").read_text(encoding="utf-8")
            report += "\n\nAdditional unsupported citation: [arxiv:9999.99999]\n"
            self._write_workspace(tdp, overrides={"report": report})
            r = run_script("validate_artifacts.py",
                           "--workdir", str(tdp),
                           "--min-seeds", "1", "--min-hypotheses", "1", "--min-ideas", "1")
            self.assertEqual(r.returncode, 1)
            self.assertIn("final_report.md cites paper_key 'arxiv:9999.99999' not in information_pool.json", r.stderr)

    def test_title_alias_for_identifier_bearing_paper_is_error_when_cited(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            pool = json.loads((FIXTURES / "information_pool.sample.json").read_text(encoding="utf-8"))
            pool["papers"]["title:alias-for-arxiv"] = {
                "paper_key": "title:alias-for-arxiv",
                "title": "Certifiably Robust RAG against Retrieval Corruption",
                "doi": "10.48550/arxiv.2405.15556",
                "verified": "title_softpass",
            }
            report = (FIXTURES / "final_report.sample.md").read_text(encoding="utf-8")
            report += "\n\nAlias citation that should not pass: [title:alias-for-arxiv]\n"
            self._write_workspace(tdp, overrides={"pool": pool, "report": report})
            r = run_script("validate_artifacts.py",
                           "--workdir", str(tdp),
                           "--min-seeds", "1", "--min-hypotheses", "1", "--min-ideas", "1")
            self.assertEqual(r.returncode, 1)
            self.assertIn("title:* citation 'title:alias-for-arxiv' has a primary identifier", r.stderr)

    def test_missing_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            # only write target_analysis
            ta = json.loads((FIXTURES / "target_analysis.sample.json").read_text(encoding="utf-8"))
            (tdp / "target_analysis.json").write_text(json.dumps(ta), encoding="utf-8")
            r = run_script("validate_artifacts.py", "--workdir", str(tdp))
            self.assertEqual(r.returncode, 1)
            self.assertIn("missing required artifact", r.stderr)


class TestSearchPapersHelp(unittest.TestCase):
    """Just ensure the CLI is importable and prints --help (no network)."""
    def test_help(self) -> None:
        r = run_script("search_papers.py", "--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("Search papers/web", r.stdout)


class TestSearchPaperKeys(unittest.TestCase):
    def _load_search_papers_module(self):
        spec = importlib.util.spec_from_file_location("ideagen_search_papers", SCRIPTS / "search_papers.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def test_openalex_prefers_doi_over_work_id(self) -> None:
        search_papers = self._load_search_papers_module()
        key = search_papers.openalex_paper_key(
            openalex_id="W4412889733",
            doi="10.18653/v1/2025.acl-long.1476",
            title="Astute RAG",
            url="https://doi.org/10.18653/v1/2025.acl-long.1476",
            pdf_url="",
        )
        self.assertEqual(key, "doi:10.18653/v1/2025.acl-long.1476")

    def test_openalex_extracts_arxiv_id_from_arxiv_doi(self) -> None:
        search_papers = self._load_search_papers_module()
        key = search_papers.openalex_paper_key(
            openalex_id="W4399062487",
            doi="10.48550/arxiv.2405.15556",
            title="Certifiably Robust RAG against Retrieval Corruption",
            url="http://arxiv.org/abs/2405.15556",
            pdf_url="",
        )
        self.assertEqual(key, "arxiv:2405.15556")

    def test_openalex_without_doi_uses_title_key_not_s2(self) -> None:
        search_papers = self._load_search_papers_module()
        key = search_papers.openalex_paper_key(
            openalex_id="W123",
            doi="",
            title="A DOI-free paper",
            url="https://openalex.org/W123",
            pdf_url="",
        )
        self.assertTrue(key.startswith("title:"))
        self.assertNotIn("W123", key)


class TestVerifyPapers(unittest.TestCase):
    def _load_verify_papers_module(self):
        spec = importlib.util.spec_from_file_location("ideagen_verify_papers", SCRIPTS / "verify_papers.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def test_arxiv_key_falls_back_to_datacite_doi_when_arxiv_is_unavailable(self) -> None:
        verify_papers = self._load_verify_papers_module()

        async def fake_arxiv(_client, _ids):
            return set()

        async def fake_crossref(_client, _dois):
            return set()

        async def fake_datacite(_client, dois):
            self.assertIn("10.48550/arxiv.2405.15556", dois)
            return {"10.48550/arxiv.2405.15556"}

        async def fake_s2(_client, _ids):
            return set()

        verify_papers.verify_arxiv_batch = fake_arxiv
        verify_papers.verify_crossref = fake_crossref
        verify_papers.verify_datacite = fake_datacite
        verify_papers.verify_s2 = fake_s2

        pool = {
            "papers": {
                "arxiv:2405.15556": {
                    "title": "Certifiably Robust RAG against Retrieval Corruption",
                    "doi": "10.48550/arxiv.2405.15556",
                }
            }
        }
        result = asyncio.run(verify_papers.verify_pool(pool))

        self.assertEqual(result["verified"], 1)
        self.assertEqual(result["unverified"], [])
        self.assertEqual(result["by_layer"]["datacite"], 1)
        self.assertIs(pool["papers"]["arxiv:2405.15556"]["verified"], True)

    def test_arxiv_key_synthesizes_arxiv_doi_for_doi_registry_fallback(self) -> None:
        verify_papers = self._load_verify_papers_module()

        async def fake_arxiv(_client, _ids):
            return set()

        async def fake_crossref(_client, _dois):
            return set()

        async def fake_datacite(_client, dois):
            self.assertIn("10.48550/arxiv.2504.04062", dois)
            return {"10.48550/arxiv.2504.04062"}

        async def fake_s2(_client, _ids):
            return set()

        verify_papers.verify_arxiv_batch = fake_arxiv
        verify_papers.verify_crossref = fake_crossref
        verify_papers.verify_datacite = fake_datacite
        verify_papers.verify_s2 = fake_s2

        pool = {"papers": {"arxiv:2504.04062": {"title": "QE-RAG"}}}
        result = asyncio.run(verify_papers.verify_pool(pool))

        self.assertEqual(result["verified"], 1)
        self.assertEqual(result["by_layer"]["datacite"], 1)
        self.assertIs(pool["papers"]["arxiv:2504.04062"]["verified"], True)


class TestExpandCitationsNoKey(unittest.TestCase):
    """When no API key is configured, expand_citations exits gracefully with empty hits."""
    def test_no_key(self) -> None:
        env = {k: v for k, v in os.environ.items()
               if k not in {"IDEAGEN_AI4SCHOLAR_API_KEY", "AI4SCHOLAR_API_KEY", "IDEAGEN_AI4SCHOLAR_ALLOW_ANON"}}
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            (tdp / "ids.json").write_text(json.dumps({"paper_keys": ["arxiv:2007.14062"]}), encoding="utf-8")
            r = subprocess.run(
                [sys.executable, str(SCRIPTS / "expand_citations.py"),
                 "--paper-ids", str(tdp / "ids.json"), "--out", str(tdp / "out.json")],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads((tdp / "out.json").read_text(encoding="utf-8"))
            self.assertEqual(out["summary"]["papers_count"], 0)
            self.assertIn("ai4scholar", out["summary"]["providers_skipped"])


class TestSkillInstructions(unittest.TestCase):
    def test_uses_service_codex_home_layout_for_helpers(self) -> None:
        skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("${CODEX_HOME:-$HOME/.codex}/skills/idea-generation", skill_text)
        self.assertNotIn("$HOME/.codex/skills/idea-generation", skill_text)

    def test_problem_anchor_is_json_artifact(self) -> None:
        skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("problem_anchor.json", skill_text)
        self.assertNotIn("problem_anchor.md", skill_text)

    def test_no_title_alias_bypass_instruction(self) -> None:
        skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Do not create `title:*` aliases", skill_text)

    def test_pool_merges_are_not_parallelized_instruction(self) -> None:
        skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Do not run multiple `update_info_pool.py` processes against the same pool concurrently", skill_text)

    def test_internal_multi_agent_contract_is_explicit(self) -> None:
        skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("single orchestrator", skill_text)
        self.assertIn("task_queue.json", skill_text)
        self.assertIn("Codex subagents", skill_text)
        self.assertIn("Subagents must not edit", skill_text)
        self.assertIn("references/runbook.md", skill_text)
        self.assertNotIn("there is no external supervisor", skill_text)

    def test_skill_entrypoint_stays_short(self) -> None:
        skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(skill_text.splitlines()), 130)

    def test_migrated_prompt_directory_is_not_part_of_skill(self) -> None:
        skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertFalse((SKILL_DIR / "prompts").exists())
        self.assertNotIn("prompts/", skill_text)

    def test_agents_openai_metadata_exists(self) -> None:
        metadata = SKILL_DIR / "agents" / "openai.yaml"
        text = metadata.read_text(encoding="utf-8")
        self.assertIn('display_name: "Idea Generation"', text)
        self.assertIn("allow_implicit_invocation: true", text)


if __name__ == "__main__":
    unittest.main()
