# semantic_probe.py — semantic cache threshold calibration.
#
# Labeled pairs live in semantic_pairs.jsonl next to this script:
#   match  - the same answer fits both questions, the cache SHOULD hit
#   differ - different answers, a hit here is a false hit (the user gets a wrong answer)
#   never  - personal or tool answers: they never go into the cache, so they are shown
#            in --show-pairs but left out of the metrics
#
# For every variant the script counts false hits and hits per threshold and picks one by
# the rule: zero false hits on the dataset, then the most hits.
#
# Run from service/ with the stack up:
#   set -a && source ../.env && set +a
#   GATEWAY_URL=http://localhost:4000 python -m scripts.semantic_probe
#   python -m scripts.semantic_probe --variants gem-768 --show-pairs
#
# Embeddings are cached in .embeddings_cache.json next to this script, so a rerun only
# calls the API for new texts. Delete that file to embed everything again.
#
# Requests are paced to --rpm (default 90, under the free-tier 100 RPM). Retries count
# against the daily limit too: a fresh run of all three variants is ~360 requests.
import argparse
import asyncio
import json
import logging
import math
import os
import time
from pathlib import Path

import httpx

from app.cache.response import normalize
from app.cache.semantic import cosine, embed

logging.getLogger("httpx").setLevel(logging.WARNING)  # hide "HTTP Request: ..." lines

GATEWAY = os.getenv("GATEWAY_URL", "http://localhost:4000")
LITELLM_MASTER_KEY = os.environ["LITELLM_MASTER_KEY"]

HERE = Path(__file__).parent
DATASET = HERE / "semantic_pairs.jsonl"
CACHE_FILE = HERE / ".embeddings_cache.json"

# (column name, model in the gateway, dimensions, extra request fields)
VARIANTS = [
    ("gem-768", "gemini-embedding", 768, None),
    ("gem-768-sim", "gemini-embedding", 768, {"task_type": "SEMANTIC_SIMILARITY"}),
    ("gem-3072-sim", "gemini-embedding", 3072, {"task_type": "SEMANTIC_SIMILARITY"}),
    # ("granite", "granite-embedding", 768, None),  # uncomment when Ollama is up and running
]

MATCH, DIFFER, NEVER = "match", "differ", "never"
REQUESTS_PER_MINUTE = 90       # free tier allows 100 RPM: keep a margin
RETRY_DELAYS_S = (2, 10, 30)   # a 429 anyway: wait and try the same text again
MAX_FAILED_IN_A_ROW = 3        # then stop the variant: the gateway or the quota is the problem
SHOW_BOUNDARY = 3              # boundary pairs printed per variant
MAX_TABLE_ROWS = 15            # threshold table size per variant


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Calibrate the semantic cache threshold on labeled pairs.")
    p.add_argument("--dataset", type=Path, default=DATASET, help="jsonl file with pairs")
    p.add_argument("--variants", nargs="+", metavar="NAME",
                   help="run only these variants, e.g. --variants gem-768")
    p.add_argument("--show-pairs", action="store_true", help="print the similarity of every pair")
    p.add_argument("--rpm", type=int, default=REQUESTS_PER_MINUTE,
                   help=f"max embedding requests per minute (default {REQUESTS_PER_MINUTE})")
    return p.parse_args()


def load_pairs(path: Path) -> list[dict]:
    pairs = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        pair = json.loads(line)
        if not pair.get("a") or not pair.get("b") or pair.get("expect") not in (MATCH, DIFFER, NEVER):
            raise SystemExit(f"{path.name}:{n}: a pair needs 'a', 'b' and 'expect' = match | differ | never")
        pairs.append(pair)
    return pairs


def cache_key(variant, text: str) -> str:
    # everything that changes the vector goes into the key, like in the response cache
    _, model, dims, extra = variant
    return f"{model}|{dims}|{json.dumps(extra, sort_keys=True)}|{normalize(text)}"


_next_request_at = 0.0   # monotonic time when the next request may go out


async def pace(rpm: int) -> None:
    """Wait so that requests go out no faster than rpm per minute (shared by all variants)."""
    global _next_request_at
    wait = _next_request_at - time.monotonic()
    if wait > 0:
        await asyncio.sleep(wait)
    _next_request_at = time.monotonic() + 60 / rpm


async def embed_missing(http: httpx.AsyncClient, cache: dict, variant, texts: list[str], rpm: int) -> None:
    """Embed the texts that are not in the cache yet. A text that keeps failing stays missing."""
    name, model, dims, extra = variant
    todo = {cache_key(variant, t): t for t in texts if cache_key(variant, t) not in cache}
    print(f"{name}: з кешу {len(texts) - len(todo)}, ембединг для {len(todo)} нових текстів"
          + (f" (~{math.ceil(len(todo) / rpm)} хв при {rpm} запитах/хв)" if todo else ""))

    failed_in_a_row = 0
    for i, (key, text) in enumerate(todo.items(), start=1):
        for delay in (0, *RETRY_DELAYS_S):
            await asyncio.sleep(delay)
            await pace(rpm)
            e = await embed(http, GATEWAY, model, normalize(text), dims, timeout_s=15, extra=extra)
            if e is not None:
                # 7 decimals: the cosine moves by ~1e-7, the cache file gets about 2x smaller
                cache[key] = [round(x, 7) for x in e.vector]
                failed_in_a_row = 0
                break
        else:
            failed_in_a_row += 1
            if failed_in_a_row == MAX_FAILED_IN_A_ROW:
                print(f"\n  {name}: {MAX_FAILED_IN_A_ROW} тексти поспіль без ембедингу — зупиняю цей варіант."
                      " Перевір gateway, ключ і квоту (лог embedding_error вище);"
                      " отримане збережено в кеші, наступний запуск продовжить.")
                return
        print(f"\r  {i}/{len(todo)}", end="", flush=True)
    if todo:
        print()


def similarity(cache: dict, variant, pair: dict) -> float | None:
    va, vb = cache.get(cache_key(variant, pair["a"])), cache.get(cache_key(variant, pair["b"]))
    return cosine(va, vb) if va is not None and vb is not None else None


def pick_threshold(differ: list[float]) -> float:
    """Lowest threshold with zero false hits: just above the most similar differ pair.

    Hits can only go down as the threshold goes up, so the lowest such threshold
    also gives the most hits.
    """
    return math.floor(max(differ) * 1000 + 1) / 1000   # 3 decimals, strictly above max(differ)


def print_pair(s: float, p: dict) -> None:
    note = f"  [{p['note']}]" if p.get("note") else ""
    print(f"    {s:.3f}  {p['id']}  {p['a']!r} ↔ {p['b']!r}{note}")


def report(name: str, pairs: list[dict], sims: list[float | None]) -> dict | None:
    scored = [(s, p) for s, p in zip(sims, pairs) if p["expect"] != NEVER]
    skipped = sum(s is None for s, _ in scored)
    match = sorted([(s, p) for s, p in scored if s is not None and p["expect"] == MATCH],
                   key=lambda x: x[0])
    differ = sorted([(s, p) for s, p in scored if s is not None and p["expect"] == DIFFER],
                    key=lambda x: x[0], reverse=True)

    print(f"\n== {name}: {len(match)} match, {len(differ)} differ"
          + (f", {skipped} без ембедингу (пропущено)" if skipped else ""))
    if not match or not differ:
        print("  замало даних: потрібна хоча б одна пара match і одна differ")
        return None

    m = [s for s, _ in match]
    d = [s for s, _ in differ]

    # the trade-off zone: between the weakest match and the strongest differ pair,
    # in steps of 0.01 or wider, so the table stays within ~15 rows
    lo = math.floor((min(min(m), max(d)) - 0.01) * 100) / 100
    hi = math.ceil((max(min(m), max(d)) + 0.01) * 100) / 100
    step = max(0.01, math.ceil((hi - lo) / MAX_TABLE_ROWS * 100) / 100)
    rows = math.ceil((hi - lo) / step - 1e-9)
    print("  поріг   хибні влучання   влучання (match)")
    for t in [round(lo + i * step, 2) for i in range(rows)] + [hi]:   # hi is always the last row
        print(f"  {t:.2f}   {sum(s >= t for s in d):>6} / {len(d):<6}   {sum(s >= t for s in m):>4} / {len(m)}")

    t = pick_threshold(d)
    hits = sum(s >= t for s in m)
    print(f"  вибір: {t:.3f} → 0 хибних влучань, влучань {hits}/{len(m)} ({hits / len(m):.0%})")
    if hits == 0:
        print("  без хибних влучань цей варіант не дає жодного влучання: semantic cache на ньому не працює")

    print("  найсхожіші differ — саме вони задають поріг:")
    for s, p in differ[:SHOW_BOUNDARY]:
        print_pair(s, p)
    print("  найменш схожі match — вони першими стають промахами:")
    for s, p in match[:SHOW_BOUNDARY]:
        print_pair(s, p)
    return {"threshold": t, "hits": hits, "match": len(m)}


def print_pairs(pairs: list[dict], variants, sims: dict) -> None:
    print("  ".join(f"{v[0]:>12}" for v in variants) + "  expect  пара")
    for i, p in enumerate(pairs):
        cells = [f"{sims[v[0]][i]:>12.3f}" if sims[v[0]][i] is not None else f"{'fail':>12}"
                 for v in variants]
        print("  ".join(cells) + f"  {p['expect']:<6}  {p['a']!r} ↔ {p['b']!r}")


async def main() -> None:
    args = parse_args()
    known = [v[0] for v in VARIANTS]
    unknown = set(args.variants or []) - set(known)
    if unknown:
        raise SystemExit(f"невідомі варіанти: {', '.join(sorted(unknown))}; є: {', '.join(known)}")
    variants = [v for v in VARIANTS if not args.variants or v[0] in args.variants]

    pairs = load_pairs(args.dataset)
    texts = sorted({t for p in pairs for t in (p["a"], p["b"])})
    print(f"{args.dataset.name}: {len(pairs)} пар, {len(texts)} унікальних текстів")

    cache = json.loads(CACHE_FILE.read_text()) if CACHE_FILE.exists() else {}
    try:
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {LITELLM_MASTER_KEY}"}) as http:
            for v in variants:
                await embed_missing(http, cache, v, texts, args.rpm)
    finally:
        CACHE_FILE.write_text(json.dumps(cache))   # keep the progress after Ctrl+C or an error

    sims = {v[0]: [similarity(cache, v, p) for p in pairs] for v in variants}
    if args.show_pairs:
        print()
        print_pairs(pairs, variants, sims)

    results = {v[0]: report(v[0], pairs, sims[v[0]]) for v in variants}

    print("\n== підсумок (правило: 0 хибних влучань, потім найбільше влучань)")
    for name, r in results.items():
        if r:
            print(f"  {name:>12}: поріг {r['threshold']:.3f}, влучань {r['hits']}/{r['match']}")


asyncio.run(main())
