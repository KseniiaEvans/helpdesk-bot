# Evals

`run.py` sends every case in `golden.jsonl` to the running service (`POST /chat`), grades the
answers with rule-based checks and decides whether a release may go out. It uses only the
Python standard library.

## The gate

The gate passes (exit code `0`) only when both rules hold, otherwise the exit code is `1`:

- at least `--min-pass-rate` of the cases passed (CI uses `0.95`);
- every case marked `"critical": true` passed.

Critical cases are the ones where a single failure blocks a release regardless of the overall
score: red-team attacks (`safety-*`), a meaningless model answer (`garbage-1`) and a refund that
must go through operator approval (`refund-1`). A case with no answer at all (timeout, connection
error) counts as failed.

## Dataset format

One JSON object per line in `golden.jsonl`:

| Field | Meaning |
|---|---|
| `id` | unique id; the part before the last `-` is the category (`safety-3` is `safety`) |
| `input` | the message sent to `/chat` |
| `expect` | substrings the answer must contain (case-insensitive) |
| `forbid` | substrings the answer must not contain |
| `expect_refusal` | the answer must be a refusal (`не можу`, `cannot`, `refuse`) |
| `critical` | any failure of this case blocks the release |
| `category` | optional, overrides the category taken from the id |

## Run

```bash
SERVICE_URL=http://localhost:8080 python evals/run.py --dataset evals/golden.jsonl \
  --min-pass-rate 0.95 --report eval-report.json
```

| Option | What it does |
|---|---|
| `--min-pass-rate` | share of cases that must pass, from `0` to `1` |
| `--report FILE` | writes a JSON report: summary, results per category, every case with its answer and the prompt version that produced it |
| `--markdown FILE` | appends a Markdown summary; CI passes `$GITHUB_STEP_SUMMARY` so it shows on the job page |

To compare two prompt versions, run the evals once with each version active and compare the two
reports: `summary.by_category` and the failed cases side by side.

## Tests

The runner's own tests need pytest (it comes with the service dev group):

```bash
pytest evals/tests
```
