"""verify_papers — anti-hallucination citation verifier.

Borrowed from ARIS Policy D1 (Pre-Search Verification Protocol). Three-layer
fallback: arXiv batch API → CrossRef → Semantic Scholar. Verifies that every
paper_key in `information_pool.json` resolves to a real paper. Unverifiable
entries are TAGGED `[UNVERIFIED]`, never dropped, never silently fabricated.

Why this exists:
- Sakana AI Scientist v2 was empirically shown (arXiv:2502.14297) to fabricate
  plausible-looking arXiv IDs and DOIs. Our skill could regress similarly if
  codex's web_search returns hallucinated `paper_key`s and we never check.
- Helper scripts have to do this — codex itself can't reliably batch-verify
  40 IDs with retry across 3 providers in one turn.

Usage:
    python3 verify_papers.py --pool information_pool.json
    python3 verify_papers.py --pool information_pool.json --report verify_report.json
    python3 verify_papers.py --pool information_pool.json --strict   # exit 1 if any unverified

Layered behavior:
    1. Group keys by prefix (arxiv: / doi: / s2: / title:).
    2. arXiv batch API (40 IDs/req) for arxiv:* keys.
    3. CrossRef/DataCite for doi:* keys (no key needed). arxiv:* keys also
       fall back to their 10.48550/arxiv.<id> DOI when arXiv is rate limited.
    4. Semantic Scholar GET /paper/{id} for s2:* keys (uses
       IDEAGEN_AI4SCHOLAR_API_KEY when present).
    5. title:* keys are softly accepted (no public verifier; flag for review).

Output (default to stderr; --report writes JSON):
    {
      "checked": N,
      "verified": M,
      "unverified": [<paper_key>, ...],
      "by_layer": {"arxiv": K, "crossref": L, "datacite": M, "s2": ...},
      "errors": [{"paper_key": "...", "error": "..."}]
    }

The pool itself is mutated in-place: each verified paper gains
`"verified": true` plus optional `"verified_at": "<iso>"`. Unverified papers
gain `"verified": false` (kept in pool for human review).
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    import httpx
except ImportError:
    print("[verify_papers] ERROR: httpx not installed", file=sys.stderr)
    sys.exit(2)

USER_AGENT = "PaperPilot-IdeaGeneration-Verifier/1.0 (mailto:research@paperpilot.io)"
TIMEOUT = float(os.getenv("IDEAGEN_HTTP_TIMEOUT_SECONDS", "30"))
VERIFY_CONCURRENCY = int(os.getenv("IDEAGEN_VERIFY_CONCURRENCY", "8"))
ARXIV_BATCH_SIZE = 40  # arXiv API allows up to 40 IDs per request

ARXIV_KEY_RE = re.compile(r"^arxiv:([\w./-]+)$", re.IGNORECASE)
DOI_KEY_RE = re.compile(r"^doi:(.+)$", re.IGNORECASE)
S2_KEY_RE = re.compile(r"^s2:([\w]+)$", re.IGNORECASE)
ARXIV_VERSION_RE = re.compile(r"v\d+$", re.IGNORECASE)
MODERN_ARXIV_ID_RE = re.compile(r"^\d{4}\.\d{4,5}$")
OLD_ARXIV_ID_RE = re.compile(r"^[a-z-]+(?:\.[A-Z]{2})?/\d{7}$", re.IGNORECASE)


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def normalize_doi(raw: Any) -> str:
    """Normalize DOI-ish strings from OpenAlex/CrossRef/S2 records."""
    if not isinstance(raw, str):
        return ""
    doi = raw.strip()
    if not doi:
        return ""
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi, flags=re.IGNORECASE)
    doi = re.sub(r"^doi:\s*", "", doi, flags=re.IGNORECASE)
    return doi.strip().lower()


def arxiv_doi_fallback(arxiv_id: str, paper: Any) -> str:
    """Return a DOI registry fallback for an arXiv key, if plausible."""
    if isinstance(paper, dict):
        doi = normalize_doi(paper.get("doi"))
        if doi:
            return doi
    clean_id = ARXIV_VERSION_RE.sub("", arxiv_id.strip())
    if MODERN_ARXIV_ID_RE.match(clean_id) or OLD_ARXIV_ID_RE.match(clean_id):
        return f"10.48550/arxiv.{clean_id.lower()}"
    return ""


async def verify_arxiv_batch(client: httpx.AsyncClient, ids: list[str]) -> set[str]:
    """Return the set of arxiv IDs that the arXiv API confirms exist."""
    if not ids:
        return set()
    verified: set[str] = set()
    # arXiv accepts comma-separated id_list of up to 40 IDs.
    for i in range(0, len(ids), ARXIV_BATCH_SIZE):
        chunk = ids[i:i + ARXIV_BATCH_SIZE]
        try:
            r = await client.get(
                "http://export.arxiv.org/api/query",
                params={"id_list": ",".join(chunk), "max_results": len(chunk)},
                headers={"User-Agent": USER_AGENT},
            )
            r.raise_for_status()
            # Parse atom entries; each <entry><id>http://arxiv.org/abs/XXX</id>
            for m in re.finditer(r"<id>http://arxiv\.org/abs/([\w./-]+?)(?:v\d+)?</id>", r.text):
                verified.add(m.group(1))
        except Exception as e:
            print(f"[verify_papers] arxiv batch failed: {e}", file=sys.stderr)
    return verified


async def verify_crossref(client: httpx.AsyncClient, dois: list[str]) -> set[str]:
    unique_dois = list(dict.fromkeys(d for d in dois if d))
    sem = asyncio.Semaphore(VERIFY_CONCURRENCY)

    async def one(doi: str) -> str:
        try:
            async with sem:
                r = await client.get(
                    f"https://api.crossref.org/works/{quote(doi, safe='')}",
                    headers={"User-Agent": USER_AGENT},
                )
                if r.status_code == 200:
                    return doi
        except Exception:
            pass
        return ""

    return {doi for doi in await asyncio.gather(*(one(d) for d in unique_dois)) if doi}


async def verify_datacite(client: httpx.AsyncClient, dois: list[str]) -> set[str]:
    """Verify DOI existence through DataCite, which hosts arXiv 10.48550 DOIs."""
    unique_dois = list(dict.fromkeys(d for d in dois if d))
    sem = asyncio.Semaphore(VERIFY_CONCURRENCY)

    async def one(doi: str) -> str:
        try:
            async with sem:
                r = await client.get(
                    f"https://api.datacite.org/dois/{quote(doi, safe='')}",
                    headers={"User-Agent": USER_AGENT},
                )
                if r.status_code == 200:
                    return doi
        except Exception:
            pass
        return ""

    return {doi for doi in await asyncio.gather(*(one(d) for d in unique_dois)) if doi}


async def verify_s2(client: httpx.AsyncClient, ids: list[str]) -> set[str]:
    verified: set[str] = set()
    api_key = os.getenv("IDEAGEN_AI4SCHOLAR_API_KEY", "").strip() or os.getenv("AI4SCHOLAR_API_KEY", "").strip()
    base = os.getenv("IDEAGEN_AI4SCHOLAR_BASE_URL", "https://api.semanticscholar.org/graph/v1").rstrip("/")
    headers = {"User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        headers["x-api-key"] = api_key
    for sid in ids:
        try:
            r = await client.get(f"{base}/paper/{sid}", params={"fields": "paperId"}, headers=headers)
            if r.status_code == 200 and (r.json() or {}).get("paperId"):
                verified.add(sid)
        except Exception:
            pass
    return verified


async def verify_pool(pool: dict[str, Any]) -> dict[str, Any]:
    papers: dict[str, Any] = pool.get("papers") or {}
    if not papers:
        return {"checked": 0, "verified": 0, "unverified": [], "by_layer": {}, "errors": []}

    arxiv_ids: list[str] = []
    doi_ids: list[str] = []
    s2_ids: list[str] = []
    title_keys: list[str] = []
    other_keys: list[str] = []
    key_to_id: dict[str, str] = {}
    arxiv_key_to_doi: dict[str, str] = {}

    for key, paper in papers.items():
        m = ARXIV_KEY_RE.match(key)
        if m:
            ax = m.group(1)
            arxiv_ids.append(ax)
            key_to_id[key] = ax
            fallback_doi = arxiv_doi_fallback(ax, paper)
            if fallback_doi:
                doi_ids.append(fallback_doi)
                arxiv_key_to_doi[key] = fallback_doi
            continue
        m = DOI_KEY_RE.match(key)
        if m:
            d = normalize_doi(m.group(1))
            doi_ids.append(d)
            key_to_id[key] = d
            continue
        m = S2_KEY_RE.match(key)
        if m:
            sid = m.group(1)
            s2_ids.append(sid)
            key_to_id[key] = sid
            continue
        if key.startswith("title:"):
            title_keys.append(key)
            continue
        other_keys.append(key)

    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
        verified_ax, verified_crossref_doi, verified_datacite_doi, verified_s2 = await asyncio.gather(
            verify_arxiv_batch(client, arxiv_ids),
            verify_crossref(client, doi_ids),
            verify_datacite(client, doi_ids),
            verify_s2(client, s2_ids),
        )
    verified_doi = verified_crossref_doi | verified_datacite_doi

    verified_keys: set[str] = set()
    by_layer = {"arxiv": 0, "crossref": 0, "datacite": 0, "s2": 0, "title_softpass": 0}

    for key, ext_id in key_to_id.items():
        if key.lower().startswith("arxiv:") and ext_id in verified_ax:
            verified_keys.add(key)
            by_layer["arxiv"] += 1
        elif key.lower().startswith("arxiv:") and arxiv_key_to_doi.get(key) in verified_doi:
            verified_keys.add(key)
            if arxiv_key_to_doi[key] in verified_crossref_doi:
                by_layer["crossref"] += 1
            else:
                by_layer["datacite"] += 1
        elif key.lower().startswith("doi:") and ext_id in verified_doi:
            verified_keys.add(key)
            if ext_id in verified_crossref_doi:
                by_layer["crossref"] += 1
            else:
                by_layer["datacite"] += 1
        elif key.lower().startswith("s2:") and ext_id in verified_s2:
            verified_keys.add(key)
            by_layer["s2"] += 1

    # title:* keys cannot be verified externally; soft-accept with a flag
    for key in title_keys:
        verified_keys.add(key)
        by_layer["title_softpass"] += 1

    # Mutate the pool in-place
    now = _now()
    for key, paper in papers.items():
        if key in verified_keys:
            paper["verified"] = True
            if key not in title_keys:
                paper["verified_at"] = now
            else:
                paper["verified"] = "title_softpass"
        else:
            paper["verified"] = False
            paper["verified_at"] = now

    unverified = sorted(k for k in papers.keys() if k not in verified_keys)

    return {
        "checked": len(papers),
        "verified": len(verified_keys),
        "unverified": unverified,
        "by_layer": by_layer,
        "errors": [],
        "title_softpass_keys": title_keys,
        "other_unparseable_keys": other_keys,
    }


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Verify paper_keys in information_pool.json against arXiv / CrossRef / S2.")
    ap.add_argument("--pool", required=True, help="Path to information_pool.json")
    ap.add_argument("--report", default="", help="Optional: write JSON report to this path")
    ap.add_argument("--strict", action="store_true", help="Exit 1 if ANY paper_key fails to verify")
    ap.add_argument("--require-rate", type=float, default=0.0,
                    help="Float in [0,1]: minimum verified/checked ratio to accept (default 0.0)")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    pool_path = Path(args.pool)
    if not pool_path.is_file():
        print(f"[verify_papers] pool not found: {pool_path}", file=sys.stderr)
        return 2

    pool = json.loads(pool_path.read_text(encoding="utf-8"))
    result = asyncio.run(verify_pool(pool))
    pool_path.write_text(json.dumps(pool, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.report:
        Path(args.report).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    rate = result["verified"] / result["checked"] if result["checked"] else 1.0
    print(f"[verify_papers] checked={result['checked']} verified={result['verified']} "
          f"unverified={len(result['unverified'])} rate={rate:.2%} layers={result['by_layer']}",
          file=sys.stderr)

    if result["unverified"]:
        print(f"[verify_papers] unverified keys: {result['unverified'][:10]}{'...' if len(result['unverified'])>10 else ''}",
              file=sys.stderr)

    if args.strict and result["unverified"]:
        return 1
    if rate < args.require_rate:
        print(f"[verify_papers] rate {rate:.2%} < required {args.require_rate:.2%}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
