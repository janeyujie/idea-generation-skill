"""expand_citations — fetch outgoing references / TLDRs for a small set of
seed paper_keys via Semantic Scholar / ai4scholar Graph API.

Usage:
    python3 expand_citations.py --paper-ids paper_ids.json --out expanded_hits.json

Input (paper_ids.json):
    {"paper_keys": ["arxiv:2401.12345", "s2:abc123def..."]}
or simply: ["arxiv:2401.12345", ...]

Output (expanded_hits.json) matches search_papers.py shape:
    {"papers": [...], "web_results": [], "errors": [...], "summary": {...}}

Falls back gracefully when no API key is configured: returns empty hits + a
summary note (codex can then issue web_search/web_fetch instead).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import asdict
from typing import Any

try:
    import httpx
except ImportError:
    print("[expand_citations] ERROR: install httpx first", file=sys.stderr)
    sys.exit(2)

# Reuse PaperCandidate / build_paper_key from search_papers
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from search_papers import PaperCandidate, build_paper_key  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="[expand_citations] %(message)s")
log = logging.getLogger("expand_citations")

USER_AGENT = "PaperPilot-IdeaGeneration/1.0"
TIMEOUT = float(os.getenv("IDEAGEN_HTTP_TIMEOUT_SECONDS", "30"))


def _split_key(paper_key: str) -> tuple[str, str]:
    """Return (kind, value) where kind is 'arxiv' / 's2' / 'doi' / 'title'."""
    if ":" not in paper_key:
        return ("title", paper_key)
    kind, _, value = paper_key.partition(":")
    return (kind.lower(), value)


async def _fetch_paper(client: httpx.AsyncClient, paper_key: str) -> tuple[PaperCandidate, list[PaperCandidate]]:
    """Fetch a single paper plus its outgoing references (top 20).

    Returns (root_paper, references). On failure, returns a stub root and [].
    """
    api_key = os.getenv("IDEAGEN_AI4SCHOLAR_API_KEY", "").strip() or os.getenv("AI4SCHOLAR_API_KEY", "").strip()
    base = os.getenv("IDEAGEN_AI4SCHOLAR_BASE_URL", "https://api.semanticscholar.org/graph/v1").rstrip("/")
    headers = {"User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        headers["x-api-key"] = api_key

    kind, value = _split_key(paper_key)
    if kind == "arxiv":
        ident = f"ARXIV:{value}"
    elif kind == "s2":
        ident = value
    elif kind == "doi":
        ident = f"DOI:{value}"
    else:
        # title — best-effort search; not guaranteed
        return (PaperCandidate(paper_key=paper_key, title=""), [])

    fields = "paperId,externalIds,title,abstract,tldr,citationCount,year,venue,authors,openAccessPdf,url"
    refs_fields = "paperId,externalIds,title,abstract,citationCount,year,venue,authors"

    try:
        root_resp, refs_resp = await asyncio.gather(
            client.get(f"{base}/paper/{ident}", params={"fields": fields}, headers=headers),
            client.get(f"{base}/paper/{ident}/references",
                       params={"fields": refs_fields, "limit": 20}, headers=headers),
        )
    except Exception as e:
        log.warning("fetch failed for %s: %s", paper_key, e)
        return (PaperCandidate(paper_key=paper_key, title=""), [])

    if root_resp.status_code != 200:
        log.warning("root paper status=%d for %s", root_resp.status_code, paper_key)
        return (PaperCandidate(paper_key=paper_key, title=""), [])

    root = _normalize(root_resp.json())
    refs: list[PaperCandidate] = []
    if refs_resp.status_code == 200:
        for entry in (refs_resp.json() or {}).get("data") or []:
            cited = entry.get("citedPaper") if isinstance(entry, dict) else None
            if isinstance(cited, dict):
                refs.append(_normalize(cited))
    return (root, refs)


def _normalize(it: dict[str, Any]) -> PaperCandidate:
    eids = it.get("externalIds") or {}
    arxiv = (eids.get("ArXiv") or eids.get("arxiv") or "")
    doi = (eids.get("DOI") or eids.get("doi") or "")
    pid = str(it.get("paperId") or "")
    title = str(it.get("title") or "")
    tldr = it.get("tldr") or {}
    return PaperCandidate(
        paper_key=build_paper_key(arxiv, pid, doi, title),
        title=title,
        abstract=str(it.get("abstract") or ""),
        tldr=str(tldr.get("text") or "") if isinstance(tldr, dict) else "",
        arxiv_id=arxiv,
        doi=doi,
        citation_count=int(it.get("citationCount") or 0),
        year=it.get("year"),
        venue=str(it.get("venue") or ""),
        authors=", ".join(
            a.get("name", "") for a in (it.get("authors") or [])[:5]
            if isinstance(a, dict) and a.get("name")
        ),
        url=str(it.get("url") or ""),
        pdf_url=str((it.get("openAccessPdf") or {}).get("url") or ""),
        source="ai4scholar:references",
    )


async def run(paper_keys: list[str]) -> dict[str, Any]:
    api_key = os.getenv("IDEAGEN_AI4SCHOLAR_API_KEY", "").strip() or os.getenv("AI4SCHOLAR_API_KEY", "").strip()
    if not api_key and not os.getenv("IDEAGEN_AI4SCHOLAR_ALLOW_ANON", "").strip():
        return {
            "papers": [],
            "web_results": [],
            "errors": [{"provider": "ai4scholar", "query": ",".join(paper_keys),
                        "error": "no API key; set IDEAGEN_AI4SCHOLAR_API_KEY or use web_fetch in codex"}],
            "summary": {"papers_count": 0, "web_count": 0, "providers_used": [], "providers_skipped": ["ai4scholar"]},
        }

    all_papers: dict[str, PaperCandidate] = {}
    errors: list[dict[str, str]] = []

    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
        results = await asyncio.gather(
            *[_fetch_paper(client, pk) for pk in paper_keys],
            return_exceptions=True,
        )
    for paper_key, res in zip(paper_keys, results):
        if isinstance(res, Exception):
            errors.append({"provider": "ai4scholar", "query": paper_key, "error": f"{type(res).__name__}: {res}"})
            continue
        root, refs = res
        if root.title:
            all_papers.setdefault(root.paper_key, root)
        for r in refs:
            if r.title:
                all_papers.setdefault(r.paper_key, r)

    return {
        "papers": [asdict(p) for p in all_papers.values()],
        "web_results": [],
        "errors": errors,
        "summary": {
            "papers_count": len(all_papers),
            "web_count": 0,
            "providers_used": ["ai4scholar:references"] if all_papers else [],
            "providers_skipped": [],
        },
    }


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Expand citations via Semantic Scholar references API.")
    ap.add_argument("--paper-ids", required=True, help="Path to JSON with {paper_keys:[...]} or [...]")
    ap.add_argument("--out", required=True)
    return ap.parse_args()


def load_keys(path: str) -> list[str]:
    data = json.loads(open(path, "r", encoding="utf-8").read())
    if isinstance(data, dict):
        keys = data.get("paper_keys") or data.get("paper_ids") or []
    else:
        keys = data
    return [k for k in keys if isinstance(k, str) and k.strip()]


def main() -> int:
    args = parse_args()
    keys = load_keys(args.paper_ids)
    if not keys:
        print("[expand_citations] no paper_keys provided; nothing to do", file=sys.stderr)
        return 0
    result = asyncio.run(run(keys))
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    s = result["summary"]
    print(f"[expand_citations] papers={s['papers_count']} used={s['providers_used']} "
          f"skipped={s['providers_skipped']} errors={len(result['errors'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
