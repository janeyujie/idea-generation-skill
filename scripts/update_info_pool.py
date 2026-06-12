"""update_info_pool — idempotent merge of new search hits into the running
information_pool.json.

Codex calls this after EVERY batch of new hits (from search_papers.py,
expand_citations.py, or hand-curated results from web_search). Dedup rules:
- papers: by paper_key (later record only fills empty fields, never overwrites)
- web_results: by url

Usage:
    python3 update_info_pool.py --hits hits.json --pool information_pool.json
    python3 update_info_pool.py --hits hits.json --pool information_pool.json --tag "seeds-round1"

If the pool file does not exist, it is created. The pool file shape:
    {
      "papers": {<paper_key>: {<PaperCandidate dict + ingested_at + tags>}},
      "web_results": {<url>: {<WebResult dict + ingested_at + tags>}},
      "metadata": {"updated_at": "<iso>", "merge_count": N, "paper_count": M, "web_count": K}
    }

This file is the canonical citation source — every paper_key cited in
proposals/final_report MUST exist here.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import sys
import tempfile
from typing import Any


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _load_json(path: str, default: Any) -> Any:
    if not os.path.isfile(path):
        return default
    try:
        return json.loads(open(path, "r", encoding="utf-8").read())
    except json.JSONDecodeError as e:
        print(f"[update_info_pool] ERROR: {path} is not valid JSON: {e}", file=sys.stderr)
        sys.exit(2)


def _write_json_atomic(path: str, data: Any) -> None:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".information_pool.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _merge_paper(existing: dict[str, Any], new: dict[str, Any], tag: str) -> dict[str, Any]:
    """Fill empty fields in existing from new; do not overwrite non-empty.

    Update citation_count to the max of the two; merge tags.
    """
    merged = dict(existing)
    for k, v in new.items():
        if k in {"ingested_at", "tags"}:
            continue
        cur = merged.get(k)
        if cur in (None, "", 0, []) and v not in (None, "", [], 0):
            merged[k] = v
    if "citation_count" in new and isinstance(new.get("citation_count"), int):
        merged["citation_count"] = max(int(merged.get("citation_count") or 0), int(new["citation_count"]))
    tags = set(merged.get("tags") or [])
    if tag:
        tags.add(tag)
    merged["tags"] = sorted(tags)
    merged.setdefault("ingested_at", _now_iso())
    return merged


def _merge_web(existing: dict[str, Any], new: dict[str, Any], tag: str) -> dict[str, Any]:
    merged = dict(existing)
    for k, v in new.items():
        if k in {"ingested_at", "tags"}:
            continue
        cur = merged.get(k)
        if cur in (None, "") and v not in (None, ""):
            merged[k] = v
    tags = set(merged.get("tags") or [])
    if tag:
        tags.add(tag)
    merged["tags"] = sorted(tags)
    merged.setdefault("ingested_at", _now_iso())
    return merged


def update_pool(pool: dict[str, Any], hits: dict[str, Any], tag: str) -> dict[str, Any]:
    if "papers" not in pool or not isinstance(pool["papers"], dict):
        pool["papers"] = {}
    if "web_results" not in pool or not isinstance(pool["web_results"], dict):
        pool["web_results"] = {}

    new_paper_keys: list[str] = []
    new_urls: list[str] = []
    skipped_papers = 0
    skipped_web = 0

    for paper in (hits.get("papers") or []):
        if not isinstance(paper, dict):
            continue
        key = (paper.get("paper_key") or "").strip()
        if not key:
            skipped_papers += 1
            continue
        record = dict(paper)
        record["ingested_at"] = _now_iso()
        if tag:
            record["tags"] = [tag]
        if key in pool["papers"]:
            pool["papers"][key] = _merge_paper(pool["papers"][key], record, tag)
        else:
            pool["papers"][key] = record
            new_paper_keys.append(key)

    for web in (hits.get("web_results") or []):
        if not isinstance(web, dict):
            continue
        url = (web.get("url") or "").strip()
        if not url:
            skipped_web += 1
            continue
        record = dict(web)
        record["ingested_at"] = _now_iso()
        if tag:
            record["tags"] = [tag]
        if url in pool["web_results"]:
            pool["web_results"][url] = _merge_web(pool["web_results"][url], record, tag)
        else:
            pool["web_results"][url] = record
            new_urls.append(url)

    meta = pool.get("metadata") or {}
    meta["updated_at"] = _now_iso()
    meta["merge_count"] = int(meta.get("merge_count") or 0) + 1
    meta["paper_count"] = len(pool["papers"])
    meta["web_count"] = len(pool["web_results"])
    pool["metadata"] = meta

    pool["_last_merge"] = {
        "tag": tag,
        "added_papers": len(new_paper_keys),
        "added_web": len(new_urls),
        "skipped_papers": skipped_papers,
        "skipped_web": skipped_web,
        "added_paper_keys": new_paper_keys[:50],
        "added_urls": new_urls[:50],
    }
    return pool


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Merge search hits into information_pool.json (idempotent).")
    ap.add_argument("--hits", required=True, help="Path to hits.json (output of search_papers.py)")
    ap.add_argument("--pool", required=True, help="Path to information_pool.json (created if missing)")
    ap.add_argument("--tag", default="", help="Optional tag to attach to merged records (e.g. 'seeds-r1')")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    if not os.path.isfile(args.hits):
        print(f"[update_info_pool] ERROR: hits file not found: {args.hits}", file=sys.stderr)
        return 2
    hits = _load_json(args.hits, {})
    if not isinstance(hits, dict):
        print(f"[update_info_pool] ERROR: hits file must be a dict, got {type(hits).__name__}", file=sys.stderr)
        return 2
    os.makedirs(os.path.dirname(os.path.abspath(args.pool)) or ".", exist_ok=True)
    lock_path = f"{args.pool}.lock"
    with open(lock_path, "a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        pool = _load_json(args.pool, {"papers": {}, "web_results": {}, "metadata": {}})
        if not isinstance(pool, dict):
            print(f"[update_info_pool] ERROR: pool file must be a dict, got {type(pool).__name__}", file=sys.stderr)
            return 2
        pool = update_pool(pool, hits, args.tag)
        _write_json_atomic(args.pool, pool)
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    last = pool["_last_merge"]
    print(f"[update_info_pool] tag={last['tag']!r} +papers={last['added_papers']} "
          f"+web={last['added_web']} | total papers={pool['metadata']['paper_count']} "
          f"web={pool['metadata']['web_count']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
