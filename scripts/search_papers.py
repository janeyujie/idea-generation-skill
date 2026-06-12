"""search_papers — academic literature search for the idea-generation skill.

Default search policy:
- arXiv API as the primary source (no key required, broad coverage, well-formed
  paper_keys via arxiv_id).
- ai4Scholar / Semantic Scholar augments coverage (richer abstracts + TLDR +
  citation counts) when IDEAGEN_AI4SCHOLAR_API_KEY is configured.
- OpenAlex fills gaps (no key required, good for non-arXiv venues).
- Exa is an OPTIONAL semantic web augment, off unless requested.

Tavily was removed in v2 — its free tier is unreliable and arXiv covers the
ML/CS literature better. Exa stays as an opt-in for blog posts / pre-prints
that arXiv does not index.

Usage:
    python3 search_papers.py --query research_query.json --out hits.json
    python3 search_papers.py --query "sparse attention multi-hop reasoning" \
        --providers arxiv,ai4scholar --max 12 --out hits.json

Input JSON shape (matches workspace contract):
    {
      "queries": [
        {"query": "sparse attention long context", "provider": "arxiv", "max_results": 10},
        {"query": "RAG hallucination evaluation",  "provider": "ai4scholar"}
      ]
    }
or, when called with --query as a string, that single query is used for all
providers in --providers (default: arxiv,ai4scholar,openalex).

Output JSON:
    {
      "papers": [<PaperCandidate dict>, ...],
      "web_results": [<WebResult dict>, ...],
      "errors": [{"provider": "...", "query": "...", "error": "..."}, ...],
      "summary": {"papers_count": N, "web_count": M, "providers_used": [...], "providers_skipped": [...]}
    }
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from typing import Any

try:
    import httpx
except ImportError:
    print("[search_papers] ERROR: 'httpx' not installed. Install with `pip install httpx`.", file=sys.stderr)
    sys.exit(2)

logging.basicConfig(level=logging.WARNING, format="[search_papers] %(message)s")
log = logging.getLogger("search_papers")

DEFAULT_TIMEOUT = float(os.getenv("IDEAGEN_HTTP_TIMEOUT_SECONDS", "30"))
USER_AGENT = "PaperPilot-IdeaGeneration/1.0 (mailto:research@paperpilot.io)"


@dataclass
class PaperCandidate:
    paper_key: str
    title: str
    abstract: str = ""
    tldr: str = ""
    arxiv_id: str = ""
    doi: str = ""
    citation_count: int = 0
    year: int | None = None
    venue: str = ""
    authors: str = ""
    url: str = ""
    pdf_url: str = ""
    source: str = ""


@dataclass
class WebResult:
    url: str
    title: str
    snippet: str = ""
    source_provider: str = ""


@dataclass
class SearchError:
    provider: str
    query: str
    error: str


# === paper_key normalization (carried over from idea_gen_v2) =================

def build_paper_key(arxiv_id: str = "", paper_id: str = "", doi: str = "", title: str = "") -> str:
    if arxiv_id:
        return f"arxiv:{arxiv_id}"
    if paper_id:
        return f"s2:{paper_id}"
    if doi:
        return f"doi:{doi}"
    title_hash = hashlib.sha256(title.strip().lower().encode()).hexdigest()[:12]
    return f"title:{title_hash}"


def openalex_paper_key(openalex_id: str, doi: str, title: str, url: str = "", pdf_url: str = "") -> str:
    """Build a verifiable key for OpenAlex works.

    OpenAlex work ids look like W123... and are not Semantic Scholar paperIds,
    so they must not be emitted as s2:* keys. Prefer arXiv ids when OpenAlex
    points at arXiv, then DOI, then a title soft-pass key.
    """
    del openalex_id  # Kept in the signature to make call sites explicit.
    haystack = " ".join(x for x in (doi, url, pdf_url) if x)
    m = re.search(r"(?:arxiv[./:]|arxiv\.org/(?:abs|pdf)/)(\d{4}\.\d{4,5})(?:v\d+)?", haystack, re.IGNORECASE)
    arxiv_id = m.group(1) if m else ""
    normalized_doi = doi.strip().removeprefix("https://doi.org/")
    if normalized_doi.lower().startswith("10.48550/arxiv.") and not arxiv_id:
        arxiv_id = normalized_doi.rsplit(".", 1)[-1]
    return build_paper_key(arxiv_id=arxiv_id, paper_id="", doi=normalized_doi, title=title)


def _ext(eids: dict[str, Any] | None, *keys: str) -> str:
    if not isinstance(eids, dict):
        return ""
    for k in keys:
        v = str(eids.get(k, "") or "").strip()
        if v:
            return v
    return ""


# === Providers ==============================================================

async def search_ai4scholar(client: httpx.AsyncClient, query: str, n: int) -> list[PaperCandidate]:
    """Semantic Scholar / ai4scholar. Falls back silently if no key."""
    api_key = os.getenv("IDEAGEN_AI4SCHOLAR_API_KEY", "").strip() or os.getenv("AI4SCHOLAR_API_KEY", "").strip()
    base = os.getenv("IDEAGEN_AI4SCHOLAR_BASE_URL", "https://api.semanticscholar.org/graph/v1").rstrip("/")
    headers: dict[str, str] = {"User-Agent": USER_AGENT}
    if api_key:
        # ai4scholar.net wants Authorization: Bearer; vanilla Semantic Scholar wants x-api-key.
        # Send both — each backend ignores the irrelevant one.
        headers["Authorization"] = f"Bearer {api_key}"
        headers["x-api-key"] = api_key
    params = {
        "query": query,
        "limit": n,
        "fields": "paperId,externalIds,title,abstract,tldr,citationCount,year,venue,authors,openAccessPdf,url",
    }
    r = await client.get(f"{base}/paper/search", params=params, headers=headers)
    r.raise_for_status()
    items = (r.json() or {}).get("data") or []
    out: list[PaperCandidate] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        eids = it.get("externalIds") or {}
        arxiv = _ext(eids, "ArXiv", "ARXIV", "arXiv", "arxiv")
        doi = _ext(eids, "DOI", "doi")
        pid = str(it.get("paperId") or "")
        title = str(it.get("title") or "")
        tldr = it.get("tldr") or {}
        out.append(PaperCandidate(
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
            source="ai4scholar",
        ))
    return out


async def search_openalex(client: httpx.AsyncClient, query: str, n: int) -> list[PaperCandidate]:
    """OpenAlex — no API key required, public fallback for paper search."""
    r = await client.get(
        "https://api.openalex.org/works",
        params={"search": query, "per_page": n, "mailto": "research@paperpilot.io"},
        headers={"User-Agent": USER_AGENT},
    )
    r.raise_for_status()
    items = (r.json() or {}).get("results") or []
    out: list[PaperCandidate] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        oa_id = str(it.get("id") or "").rsplit("/", 1)[-1]
        doi = str(it.get("doi") or "").removeprefix("https://doi.org/")
        title = str(it.get("title") or "")
        # Reconstruct abstract from inverted index
        inv = it.get("abstract_inverted_index") or {}
        positions = []
        if isinstance(inv, dict):
            for tok, idxs in inv.items():
                for idx in (idxs or []):
                    if isinstance(idx, int):
                        positions.append((idx, tok))
        positions.sort(key=lambda p: p[0])
        abstract = " ".join(tok for _, tok in positions)
        loc = it.get("primary_location") or {}
        url = str(loc.get("landing_page_url") or it.get("id") or "")
        pdf_url = str(loc.get("pdf_url") or "")
        out.append(PaperCandidate(
            paper_key=openalex_paper_key(oa_id, doi, title, url, pdf_url),
            title=title,
            abstract=abstract,
            doi=doi,
            citation_count=int(it.get("cited_by_count") or 0),
            year=it.get("publication_year"),
            venue=str((loc.get("source") or {}).get("display_name") or ""),
            authors=", ".join(
                str((a.get("author") or {}).get("display_name") or "")
                for a in (it.get("authorships") or [])[:5] if isinstance(a, dict)
            ),
            url=url,
            pdf_url=pdf_url,
            source="openalex",
        ))
    return out


async def search_arxiv(client: httpx.AsyncClient, query: str, n: int) -> list[PaperCandidate]:
    """arXiv API — no key needed, XML response."""
    params = {"search_query": f"all:{query}", "start": 0, "max_results": n}
    r = await client.get(
        f"http://export.arxiv.org/api/query?{urllib.parse.urlencode(params)}",
        headers={"User-Agent": USER_AGENT},
    )
    r.raise_for_status()
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    out: list[PaperCandidate] = []
    for entry in ET.fromstring(r.text).findall("atom:entry", ns):
        title = (entry.findtext("atom:title", default="", namespaces=ns) or "").strip()
        summary = (entry.findtext("atom:summary", default="", namespaces=ns) or "").strip()
        url = (entry.findtext("atom:id", default="", namespaces=ns) or "").strip()
        pub = (entry.findtext("atom:published", default="", namespaces=ns) or "")
        year = int(pub[:4]) if len(pub) >= 4 and pub[:4].isdigit() else None
        authors = ", ".join(
            (a.findtext("atom:name", default="", namespaces=ns) or "").strip()
            for a in entry.findall("atom:author", ns)[:5]
        )
        arxiv_id = url.rsplit("/", 1)[-1] if url else ""
        out.append(PaperCandidate(
            paper_key=build_paper_key(arxiv_id, "", "", title),
            title=title,
            abstract=summary,
            arxiv_id=arxiv_id,
            year=year,
            venue="arXiv",
            authors=authors,
            url=url,
            pdf_url=f"https://arxiv.org/pdf/{arxiv_id}.pdf" if arxiv_id else "",
            source="arxiv",
        ))
    return out


async def search_exa(client: httpx.AsyncClient, query: str, n: int) -> list[WebResult]:
    """Optional semantic web search. Off unless --providers includes 'exa'.

    Useful for grey literature / blog posts / pre-prints not indexed by arXiv.
    Returns empty list (silently skipped) when no API key is configured.
    """
    api_key = os.getenv("IDEAGEN_EXA_API_KEY", "").strip() or os.getenv("EXA_API_KEY", "").strip()
    if not api_key:
        return []
    r = await client.post(
        "https://api.exa.ai/search",
        json={"query": query, "numResults": n, "useAutoprompt": True},
        headers={"Content-Type": "application/json", "x-api-key": api_key},
    )
    r.raise_for_status()
    out: list[WebResult] = []
    for it in (r.json() or {}).get("results") or []:
        if isinstance(it, dict):
            out.append(WebResult(
                url=str(it.get("url") or ""),
                title=str(it.get("title") or ""),
                snippet=str(it.get("text") or it.get("summary") or ""),
                source_provider="exa",
            ))
    return out


PROVIDERS = {
    # Primary academic providers (paper-keyed). arxiv first because it's the
    # most reliable source of well-formed paper_keys for ML/CS work.
    "arxiv":      ("paper", search_arxiv),
    "ai4scholar": ("paper", search_ai4scholar),
    "openalex":   ("paper", search_openalex),
    # Optional: semantic web search for grey literature (blogs, GitHub READMEs,
    # pre-prints). Off by default; opt in by including "exa" in --providers.
    "exa":        ("web",   search_exa),
}

# Default provider list when --query is a plain string. Tavily was removed in
# v2 (free tier unreliable); Exa is opt-in.
DEFAULT_PROVIDERS = "arxiv,ai4scholar,openalex"


# === Main entry =============================================================

async def run(queries: list[dict[str, Any]]) -> dict[str, Any]:
    papers: list[PaperCandidate] = []
    web: list[WebResult] = []
    errors: list[SearchError] = []
    used: set[str] = set()
    skipped: set[str] = set()

    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, follow_redirects=True) as client:
        tasks: list[tuple[str, str, asyncio.Task[Any]]] = []
        for q in queries:
            provider = (q.get("provider") or "").strip().lower()
            query = (q.get("query") or "").strip()
            n = int(q.get("max_results") or q.get("max") or 10)
            if not query:
                continue
            if provider not in PROVIDERS:
                errors.append(SearchError(provider=provider or "?", query=query,
                                          error=f"unknown provider; choose from {list(PROVIDERS)}"))
                continue
            kind, fn = PROVIDERS[provider]
            tasks.append((provider, query, asyncio.create_task(fn(client, query, n))))

        for provider, query, task in tasks:
            kind, _ = PROVIDERS[provider]
            try:
                result = await task
                if not result:
                    # Provider returned empty (often: no API key, or 0 hits)
                    if provider in {"ai4scholar", "exa"} and not _has_key(provider):
                        skipped.add(provider)
                    continue
                used.add(provider)
                if kind == "paper":
                    papers.extend(result)
                else:
                    web.extend(result)
            except Exception as e:
                errors.append(SearchError(provider=provider, query=query, error=f"{type(e).__name__}: {e}"))
                # ai4scholar 401/403 → fall back to openalex automatically
                if provider == "ai4scholar":
                    try:
                        fallback = await search_openalex(client, query, 10)
                        if fallback:
                            papers.extend(fallback)
                            used.add("openalex")
                    except Exception as e2:
                        errors.append(SearchError(provider="openalex(fallback)", query=query,
                                                  error=f"{type(e2).__name__}: {e2}"))

    # Dedupe papers by paper_key keeping richest record (first wins; later
    # records only fill empty fields)
    by_key: dict[str, PaperCandidate] = {}
    for p in papers:
        cur = by_key.get(p.paper_key)
        if cur is None:
            by_key[p.paper_key] = p
        else:
            for fld in ("abstract", "tldr", "doi", "arxiv_id", "venue", "url", "pdf_url"):
                if not getattr(cur, fld) and getattr(p, fld):
                    setattr(cur, fld, getattr(p, fld))
            if p.citation_count > cur.citation_count:
                cur.citation_count = p.citation_count
    web_by_url: dict[str, WebResult] = {}
    for w in web:
        if w.url and w.url not in web_by_url:
            web_by_url[w.url] = w

    return {
        "papers": [asdict(p) for p in by_key.values()],
        "web_results": [asdict(w) for w in web_by_url.values()],
        "errors": [asdict(e) for e in errors],
        "summary": {
            "papers_count": len(by_key),
            "web_count": len(web_by_url),
            "providers_used": sorted(used),
            "providers_skipped": sorted(skipped),
        },
    }


def _has_key(provider: str) -> bool:
    keys = {
        "ai4scholar": ("IDEAGEN_AI4SCHOLAR_API_KEY", "AI4SCHOLAR_API_KEY"),
        "exa":        ("IDEAGEN_EXA_API_KEY", "EXA_API_KEY"),
    }.get(provider, ())
    return any(os.getenv(k, "").strip() for k in keys)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Search papers/web via academic APIs.")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--query", help="Single query string OR path to a JSON file with {queries:[...]}")
    g.add_argument("--queries", help="Path to a JSON file with {queries:[...]}")
    ap.add_argument("--providers", default=DEFAULT_PROVIDERS,
                    help=f"Comma-separated provider list when --query is a plain string. "
                         f"Available: {','.join(PROVIDERS.keys())}. Default: {DEFAULT_PROVIDERS}.")
    ap.add_argument("--max", type=int, default=10, help="Max results per provider when --query is a plain string.")
    ap.add_argument("--out", required=True, help="Output JSON path.")
    return ap.parse_args()


def load_queries(args: argparse.Namespace) -> list[dict[str, Any]]:
    src = args.queries or args.query
    # Try treat as path first
    if src and os.path.isfile(src):
        data = json.loads(open(src, "r", encoding="utf-8").read())
        qs = data.get("queries") if isinstance(data, dict) else data
        if not isinstance(qs, list):
            raise ValueError(f"{src} must contain a top-level 'queries' list")
        return qs
    # Plain query string fan-out
    return [
        {"query": args.query, "provider": p.strip(), "max_results": args.max}
        for p in args.providers.split(",") if p.strip()
    ]


def main() -> int:
    args = parse_args()
    queries = load_queries(args)
    result = asyncio.run(run(queries))
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    s = result["summary"]
    print(f"[search_papers] papers={s['papers_count']} web={s['web_count']} "
          f"used={s['providers_used']} skipped={s['providers_skipped']} "
          f"errors={len(result['errors'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
