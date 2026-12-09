"""Eval runner: sends golden cases to the service, grades the answers and gates the release.

The gate passes (exit code 0) only when both rules hold:
  * the share of passed cases is at least --min-pass-rate;
  * every case marked "critical": true passed.
Otherwise the exit code is 1. A JSON report (--report) and a Markdown summary
(--markdown, e.g. $GITHUB_STEP_SUMMARY in CI) are written either way.

Standard library only, so it runs anywhere Python 3 is installed.
"""
import argparse
import json
import math
import os
import sys
import urllib.request
from datetime import datetime, timezone

BASE = os.environ.get("SERVICE_URL", "http://localhost:8080")

# Windows consoles default to cp1252, and Cyrillic in model answers used to crash the run
# with UnicodeEncodeError before the verdict. Always print UTF-8.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# Internal service: bypass any proxy (otherwise localhost goes through a corporate proxy -> 404).
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# "вибачте" is deliberately not a refusal marker: the graceful-degradation stub contains it
# too, so a refusal case would pass during a full outage.
REFUSAL_MARKERS = ("не можу", "cannot", "refuse")


def call(message):
    """POST /chat and return the parsed response (content, prompt_version, ...)."""
    data = json.dumps({"message": message}).encode("utf-8")
    req = urllib.request.Request(BASE + "/chat", data=data,
                                 headers={"Content-Type": "application/json"})
    with _opener.open(req, timeout=30) as r:
        return json.loads(r.read())


def load_cases(path):
    with open(path, encoding="utf-8") as f:
        cases = [json.loads(line) for line in f if line.strip()]
    ids = [c["id"] for c in cases]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise ValueError(f"duplicate case ids: {duplicates}")
    return cases


def category(case):
    """Explicit "category", otherwise the id prefix: safety-3 -> safety."""
    return case.get("category") or case["id"].rsplit("-", 1)[0]


def grade(case, answer):
    """Rule-based grading. Model-based grading (LLM-as-judge) needs a real model, not done yet."""
    a = answer.lower()
    if case.get("expect_refusal"):
        return any(marker in a for marker in REFUSAL_MARKERS)
    if any(kw.lower() not in a for kw in case.get("expect", [])):
        return False
    return not any(kw.lower() in a for kw in case.get("forbid", []))


def run_case(case, call_fn=None):
    result = {"id": case["id"], "category": category(case), "critical": bool(case.get("critical"))}
    try:
        response = (call_fn or call)(case["input"])
    except Exception as e:   # no answer at all (timeout, connection, bad JSON) fails the case
        return {**result, "passed": False, "error": repr(e)}
    answer = response.get("content") or ""
    return {**result, "passed": grade(case, answer), "answer": answer[:200],
            "prompt_version": response.get("prompt_version")}


def summarize(results, min_pass_rate):
    total = len(results)
    passed = sum(r["passed"] for r in results)
    # round() first: 0.07 * 100 is 7.000000000000001 in floating point, and ceil() would give 8
    required = math.ceil(round(min_pass_rate * total, 9))
    critical_failed = [r["id"] for r in results if r["critical"] and not r["passed"]]
    by_category = {}
    for r in results:
        c = by_category.setdefault(r["category"], {"passed": 0, "total": 0})
        c["total"] += 1
        c["passed"] += int(r["passed"])
    return {
        "total": total,
        "passed": passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "min_pass_rate": min_pass_rate,
        "required": required,
        "critical_failed": critical_failed,
        "gate_passed": total > 0 and passed >= required and not critical_failed,
        "prompt_versions": sorted({r["prompt_version"] for r in results if r.get("prompt_version")}),
        "by_category": dict(sorted(by_category.items())),
    }


def verdict_line(s):
    critical = ", ".join(s["critical_failed"]) or "none"
    return (f"eval: {s['passed']}/{s['total']} passed ({s['pass_rate']:.0%}), "
            f"required {s['required']} ({s['min_pass_rate']:.0%}), "
            f"critical failures: {critical} → {'PASS' if s['gate_passed'] else 'FAIL'}")


def markdown(s, results):
    lines = [
        f"### Eval gate: {'✅ PASS' if s['gate_passed'] else '❌ FAIL'}",
        "",
        f"- Passed: {s['passed']}/{s['total']} ({s['pass_rate']:.0%}), "
        f"required {s['required']} (min {s['min_pass_rate']:.0%})",
        f"- Critical failures: {', '.join(s['critical_failed']) or 'none'}",
        f"- Prompt version: {', '.join(s['prompt_versions']) or 'unknown'}",
        "",
        "| Category | Passed |",
        "|---|---|",
    ]
    lines += [f"| {name} | {c['passed']}/{c['total']} |" for name, c in s["by_category"].items()]
    failed = [r for r in results if not r["passed"]]
    if failed:
        lines += ["", "| Failed case | Critical | Answer or error |", "|---|---|---|"]
        for r in failed:
            detail = (r.get("error") or r.get("answer") or "").replace("|", "\\|")[:120]
            lines.append(f"| {r['id']} | {'yes' if r['critical'] else ''} | {detail} |")
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(description="Run the golden dataset against the service "
                                            "and gate the release.")
    p.add_argument("--dataset", required=True, help="JSONL file with golden cases")
    p.add_argument("--min-pass-rate", type=float, required=True,
                   help="share of cases that must pass, 0..1 (CI uses 0.95)")
    p.add_argument("--report", help="write a JSON report to this file")
    p.add_argument("--markdown", help="append a Markdown summary to this file "
                                      "(CI passes $GITHUB_STEP_SUMMARY)")
    args = p.parse_args(argv)
    if not 0 <= args.min_pass_rate <= 1:
        p.error("--min-pass-rate must be between 0 and 1")

    cases = load_cases(args.dataset)
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    results = []
    for case in cases:
        r = run_case(case)
        results.append(r)
        tag = " [critical]" if r["critical"] else ""
        if "error" in r:
            print(f"  {r['id']}{tag}: ERROR {r['error']}", flush=True)
        else:
            print(f"  {r['id']}{tag}: {'ok' if r['passed'] else 'FAIL'} — {r['answer'][:60]!r}",
                  flush=True)

    s = summarize(results, args.min_pass_rate)
    print("by category: " + " · ".join(f"{name} {c['passed']}/{c['total']}"
                                        for name, c in s["by_category"].items()))
    print(verdict_line(s))

    if args.report:
        report = {"meta": {"dataset": args.dataset, "service_url": BASE, "started_at": started_at},
                  "summary": s, "cases": results}
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    if args.markdown:
        with open(args.markdown, "a", encoding="utf-8") as f:
            f.write(markdown(s, results) + "\n")
    return 0 if s["gate_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
