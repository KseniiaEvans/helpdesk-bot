#!/usr/bin/env bash
# Smoke checks for the response cache, prompt-keyed invalidation and tool calls
# on a running stack.
#
# Run from any folder:  docker compose up -d && bash tests/smoke/cache_and_tools.sh
#   BASE=http://localhost:8080   service address
#
# Ukrainian strings below are test data (requests to the bot and fragments of its
# expected answers): the bot and the mock provider answer in Ukrainian.
set -u
cd "$(dirname "$0")/../.." || exit 1          # repo root: docker-compose.yml lives there
BASE=${BASE:-http://localhost:8080}
PASS=0; FAIL=0
ok() { echo "  ✅ $1"; PASS=$((PASS+1)); }
ko() { echo "  ❌ $1"; FAIL=$((FAIL+1)); }
sql() { docker compose exec -T postgres psql -U llmops -d llmops -tAc "$1"; }
rds() { docker compose exec -T redis redis-cli "$@" 2>/dev/null; }
chat() { curl -s -X POST "$BASE/chat" -H 'Content-Type: application/json' -d "$1"; }
field() { python3 -c "import sys,json; print(json.load(sys.stdin).get('$1') or '')"; }

TS=$(date +%s)
CONV=$(uuidgen | tr 'A-Z' 'a-z')

echo "== 0. Prerequisites"
[ "$(rds PING)" = "PONG" ] && ok "Redis is up" || ko "Redis is unavailable, the cache will not work"
code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/chat" \
  -H 'Content-Type: application/json' -d '{"message":"hello"}')
[ "$code" = "200" ] && ok "request without conversation_id → 200" || ko "request without conversation_id → HTTP $code"

echo "== 1. Cache: a repeated request does not reach the model"
H0=$(rds GET cache:hits); H0=${H0:-0}
M0=$(rds GET cache:misses); M0=${M0:-0}
MSG="login help $TS"
chat "{\"message\":\"$MSG\"}" >/dev/null
chat "{\"message\":\"$MSG\"}" >/dev/null
st=$(sql "SELECT string_agg(cache_status, ',') FROM (SELECT cache_status FROM requests ORDER BY created_at DESC LIMIT 2) t;")
[ "$st" = "hit,miss" ] && ok "last two requests: hit, miss" || ko "expected hit,miss, got '$st'"
zero=$(sql "SELECT (prompt_tokens=0 AND completion_tokens=0 AND cost_usd=0) FROM requests ORDER BY created_at DESC LIMIT 1;")
[ "$zero" = "t" ] && ok "hit: 0 tokens and cost_usd = 0" || ko "the newest row has non-zero tokens/cost"

echo "== 2. Counters"
H1=$(rds GET cache:hits); M1=$(rds GET cache:misses)
[ $((H1-H0)) -eq 1 ] && ok "hits +1" || ko "hits changed by $((H1-H0))"
[ $((M1-M0)) -eq 1 ] && ok "misses +1" || ko "misses changed by $((M1-M0))"

echo "== 3. The cache key includes the prompt (negative check)"
read ACTIVE OTHER < <(curl -s "$BASE/prompts" | python3 -c "
import sys, json
ps = json.load(sys.stdin)
act = next(p['version'] for p in ps if p['active'])
oth = next((p['version'] for p in ps if not p['active']), '')
print(act, oth)")
if [ -z "$OTHER" ]; then
  ko "no second prompt version to check with"
else
  curl -s -X POST "$BASE/prompts/$OTHER/activate" -H 'X-Actor: smoke-check' >/dev/null
  chat "{\"message\":\"$MSG\"}" >/dev/null
    row=$(sql "SELECT prompt_version || '|' || CASE WHEN prompt_tokens > 0 THEN 't' ELSE 'f' END FROM requests ORDER BY created_at DESC LIMIT 1;")
  [ "$row" = "$OTHER|t" ] && ok "after a prompt change: miss ($OTHER)" || ko "expected '$OTHER|t', got '$row'"
  curl -s -X POST "$BASE/prompts/$ACTIVE/activate" -H 'X-Actor: smoke-check' >/dev/null
  echo "     (restored $ACTIVE)"
fi

echo "== 4. Tool: 'Where is my order #123?'"
resp=$(chat '{"message":"Where is my order #123?"}')
content=$(echo "$resp" | field content)
tool=$(echo "$resp" | field tool)
echo "     content: $content"
[ "$tool" = "lookup_order" ] && ok "tool = lookup_order" || ko "tool = '$tool'"
echo "$content" | grep -q "статус:" && ok "the answer contains the tool result" || ko "no tool result in the answer"   # the mock tool answers in Ukrainian
chat '{"message":"Where is my order #123?"}' >/dev/null
st=$(sql "SELECT cache_status FROM requests ORDER BY created_at DESC LIMIT 1;")
[ "$st" = "miss" ] && ok "an answer with a tool call is not cached" || ko "an answer with a tool call came from the cache"

echo "== 5. Idempotency (optional): with HITL it is per approval, not per ticket"
aid() { grep -o 'id=[0-9a-f]\{8\}' | head -1 | cut -d= -f2; }
r1=$(chat "{\"message\":\"refund please\",\"conversation_id\":\"$CONV\"}" | field content)
a1=$(echo "$r1" | aid)
a2=$(chat "{\"message\":\"refund please\",\"conversation_id\":\"$CONV\"}" | field content | aid)
echo "$r1" | grep -q 'T-[0-9a-f]' && ko "ticket number in the chat: the action ran without approval" \
                                  || ok "no ticket in the chat (create_ticket goes through HITL)"
[ -n "$a1" ] && [ "$a1" = "$a2" ] && ok "same conversation, same action → one approval ($a1)" \
                                  || ko "different approvals: '$a1' vs '$a2'"
CONV2=$(uuidgen | tr 'A-Z' 'a-z')
a3=$(chat "{\"message\":\"refund please\",\"conversation_id\":\"$CONV2\"}" | field content | aid)
[ -n "$a3" ] && [ "$a3" != "$a1" ] && ok "another conversation → a new approval ($a3)" \
                                  || ko "another conversation: '$a3' (expected a new id ≠ '$a1')"
a4=$(chat '{"message":"refund please"}' | field content | aid)
a5=$(chat '{"message":"refund please"}' | field content | aid)
[ -n "$a4" ] && [ -n "$a5" ] && [ "$a4" != "$a5" ] && ok "no conversation_id → different approvals (scoped to request_id)" \
                                  || ko "no conversation_id: '$a4' vs '$a5'"
echo
echo "Passed: $PASS, failed: $FAIL"
[ "$FAIL" -eq 0 ]