#!/usr/bin/env bash
# Smoke checks for reliability (fallback, graceful degradation, circuit breaker)
# on a running stack.
#
# Run from any folder:  bash tests/smoke/reliability.sh
#   BASE=http://localhost:8080   service address
#   LAT_MAX=1500                 latency limit (ms) for a failure on the hot path: catches waiting
#                                for a timeout, not milliseconds (an error through LiteLLM alone
#                                takes ~170 ms, two failed attempts plus Postgres/Redis ~0.4-0.7 s)
#   RESET=0                      do not restart service (the breaker may already be open)
#   NO_HALF_OPEN=1               also run the scenario without half-open (~45 s,
#                                restarts service with BREAKER_HALF_OPEN=0 and back)
#
# Note: the script runs `docker compose restart service`, because circuit breaker state
# lives in process memory; otherwise results depend on previous runs.
#
# Ukrainian strings below are test data (requests to the bot and fragments of its
# expected answers): the bot and the mock provider answer in Ukrainian.
set -u
cd "$(dirname "$0")/../.." || exit 1          # repo root: docker-compose.yml lives there

BASE=${BASE:-http://localhost:8080}
LAT_MAX=${LAT_MAX:-1500}
RESET=${RESET:-1}
NO_HALF_OPEN=${NO_HALF_OPEN:-0}

PASS=0; FAIL=0
ok() { echo "  ✅ $1"; PASS=$((PASS+1)); }
ko() { echo "  ❌ $1"; FAIL=$((FAIL+1)); }
check() { if [ "$1" = "$2" ]; then ok "$3"; else ko "$3 : expected '$2', got '$1'"; fi; }

sql() { docker compose exec -T postgres psql -U llmops -d llmops -tAc "$1"; }
rds() { docker compose exec -T redis redis-cli "$@" 2>/dev/null; }
counter() { local v; v=$(rds GET stats:fallbacks); echo "${v:-0}"; }

TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
TS=$(date +%s)
LOG_SINCE=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# chat "text" → sets CODE, CONTENT, RID
chat() {
  local body
  body=$(python3 -c 'import json,sys; print(json.dumps({"message": sys.argv[1]}))' "$1")
  CODE=$(curl -s -o "$TMP/resp" -w '%{http_code}' -X POST "$BASE/chat" \
         -H 'Content-Type: application/json' -d "$body")
  CONTENT=$(python3 -c 'import json,sys
try: print(json.load(open(sys.argv[1])).get("content") or "")
except Exception: print("")' "$TMP/resp")
  RID=$(python3 -c 'import json,sys
try: print(json.load(open(sys.argv[1])).get("request_id") or "")
except Exception: print("")' "$TMP/resp")
}

# the requests row for exactly this request
row() { sql "SELECT $1 FROM requests WHERE request_id = '$RID';"; }

# how many events of this type the log has for this request
events() {
  [ -n "$RID" ] || { echo "-"; return; }      # without request_id, grep -F "" would match everything
  docker compose logs service --since "$LOG_SINCE" 2>/dev/null \
    | grep -F "$RID" | grep -c "\"event\": \"$1\""
}
# events without request_id (breaker_open/probe/closed are logged per model)
any_event() { docker compose logs service --since "$LOG_SINCE" 2>/dev/null \
                | grep -c "\"event\": \"$1\""; }
sleep_until() { local d=$(( $1 - $(date +%s) )); [ "$d" -gt 0 ] && sleep "$d"; return 0; }

# stub answer: our own text with no made-up facts (graceful degradation)
check_stub() {
  [ "$CODE" = "200" ] && ok "HTTP 200, not 500" || ko "HTTP $CODE (expected 200)"
  if [ -z "$CONTENT" ]; then ko "empty answer"; return; fi
  case "$CONTENT" in
    *"Сервіс тимчасово недоступний"*) ko "starter template text: '${CONTENT}'" ;;
    *[0-9]*|*тікет*|*Тікет*|*зроблено*|*Зроблено*) ko "made-up fact in the stub: '${CONTENT}'" ;;
    *) ok "polite stub without made-up facts" ;;
  esac
}

wait_health() {
  for _ in $(seq 1 60); do
    [ "$(curl -s -o /dev/null -w '%{http_code}' "$BASE/health")" = "200" ] && return 0
    sleep 1
  done
  return 1
}

reset_breakers() {
  [ "$RESET" = "1" ] || return 0
  echo "     (restarting service to reset breaker state)"
  docker compose restart service >/dev/null 2>&1
  wait_health || { ko "service did not come up after restart"; exit 1; }
  LOG_SINCE=$(date -u +%Y-%m-%dT%H:%M:%SZ)
}

HAS_BREAKER=0; [ -f service/app/llm/breaker.py ] && HAS_BREAKER=1

# ---------------------------------------------------------------------------
echo "== 0. Prerequisites"
[ "$(rds PING)" = "PONG" ] && ok "Redis is up" || ko "Redis is unavailable"
wait_health && ok "service /health → 200" || { ko "service does not respond at $BASE"; exit 1; }
reset_breakers

echo "== 1. Regular question (baseline)"
chat "чим можеш допомогти? base-$TS"
check "$CODE" "200" "HTTP 200"
NORMAL="$CONTENT"
[ -n "$NORMAL" ] && ok "got an answer: '${NORMAL}'" || ko "empty answer"
check "$(row status)" "200" "log row has status 200"
check "$(row model)" "mock-mini" "log row has the model that answered"

echo "== 2. Full outage: __fail_503 twice"
C0=$(counter)
for n in 1 2; do
  chat "__fail_503 incident-$n-$TS"
  echo "   request $n:"
  check_stub
  [ "$CONTENT" != "$NORMAL" ] || ko "the stub equals the normal answer"
  check "$(row status)" "503" "log row has status 503"
  check "$(row model)" "mock-mini" "log row has the router's model (nobody answered)"
  check "$(events llm_attempt_failed)" "2" "service log has 2 failed attempts (mini → strong)"
done
LAT=$(row latency_ms)
if [ -n "$LAT" ] && [ "$LAT" -lt "$LAT_MAX" ]; then ok "second failure: latency ${LAT} ms < ${LAT_MAX} ms (fast fail)"
else ko "second failure: latency ${LAT:-?} ms ≥ ${LAT_MAX} ms"; fi
C1=$(counter)
check "$((C1-C0))" "2" "stats:fallbacks counter +2 (one transition per request)"

echo "== 3. After the incident: a normal answer"
chat "чим можеш допомогти? after-$TS"
check "$CODE" "200" "HTTP 200"
[ -n "$CONTENT" ] && [ "$CONTENT" = "$NORMAL" ] && ok "same answer as before the incident" \
  || ko "the answer changed: '${CONTENT}'"
check "$(row status)" "200" "log row has status 200"
check "$(row cache_status)" "miss" "reached the model, not the cache"

echo "== 4. Rate limit: __fail_429"
C0=$(counter)
chat "__fail_429 ratelimit-$TS"
check_stub
check "$(row status)" "429" "log row has status 429 (provider status, not 503)"
check "$(( $(counter) - C0 ))" "1" "stats:fallbacks counter +1"

echo "== 5. Trace: failures next to regular 200s"
st=$(sql "SELECT string_agg(DISTINCT status, ',' ORDER BY status) FROM requests
          WHERE created_at > now() - interval '10 minutes';")
for s in 200 429 503; do
  case ",$st," in *",$s,"*) ok "requests has status $s in the last 10 min" ;; *) ko "no status $s (found: $st)" ;; esac
done
echo "     statuses in the last 10 min:"
sql "SELECT '       ' || status || ': ' || count(*) FROM requests
     WHERE created_at > now() - interval '10 minutes' GROUP BY status ORDER BY status;"

# ---------------------------------------------------------------------------
if [ "$HAS_BREAKER" = "1" ]; then
  echo "== 6. Circuit breaker: 3 failures → open → half-open → closed"
  reset_breakers
  for n in 1 2 3; do chat "__fail_503 breaker-$n-$TS" >/dev/null; done
  [ "$(any_event breaker_open)" -ge 1 ] \
    && ok "breaker_open logged after the 3rd failure" || ko "no breaker_open after 3 failures"

  C0=$(counter)
  HEALTHY="як скинути пароль у застосунку? probe-$TS"
  chat "$HEALTHY"
  echo "   right after the 3rd failure (open):"
  check_stub
  check "$(row status)" "503" "log row has status 503: degraded without calling the provider"
  [ "$(events breaker_skip)" != "-" ] && [ "$(events breaker_skip)" -ge 1 ] && ok "model skipped (breaker_skip)" || ko "no breaker_skip"
  check "$(events llm_attempt_failed)" "0" "provider was not called"
  LAT=$(row latency_ms)
  [ -n "$LAT" ] && [ "$LAT" -lt 100 ] && ok "instant answer: ${LAT} ms" || ko "latency ${LAT:-?} ms (expected < 100)"
  check "$(( $(counter) - C0 ))" "0" "fallback counter unchanged (no attempts)"

  echo "   after 6 s (half-open, probe request):"
  sleep 6
  chat "$HEALTHY"                     # stubs are not cached, so the same text reaches the model
  check "$CODE" "200" "HTTP 200"
  case "$CONTENT" in *"тимчасові проблеми"*|"") ko "still the stub: '${CONTENT}'" ;; *) ok "normal answer: '${CONTENT}'" ;; esac
  check "$(row status)" "200" "log row has status 200"
  [ "$(any_event breaker_probe)" -ge 1 ] \
    && ok "probe request happened (breaker_probe)" || ko "no breaker_probe"
  [ "$(any_event breaker_closed)" -ge 1 ] \
    && ok "breaker went back to closed" || ko "no breaker_closed"

  if [ "$NO_HALF_OPEN" = "1" ]; then
    echo "== 7. Without half-open: a recovered provider stays blocked for the whole open period"
    BREAKER_HALF_OPEN=0 docker compose up -d service >/dev/null 2>&1
    wait_health || { ko "service did not come up with BREAKER_HALF_OPEN=0"; exit 1; }
    LOG_SINCE=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    for n in 1 2 3; do chat "__fail_503 nohalf-$n-$TS" >/dev/null; done
    T_OPEN=$(date +%s)
    HEALTHY="як скинути пароль? nohalf-$TS"
    for wait_to in 6 20; do
      sleep_until $(( T_OPEN + wait_to ))
      chat "$HEALTHY"
      check "$(row status)" "503" "after ${wait_to} s: still blocked (status 503) although the mock is healthy"
    done
    sleep_until $(( T_OPEN + 32 ))
    chat "$HEALTHY"
    check "$(row status)" "200" "after 30 s: the model is available again (status 200)"
    echo "     (restoring the default BREAKER_HALF_OPEN)"
    docker compose up -d service >/dev/null 2>&1
    wait_health || ko "service did not come up after restoring settings"
  else
    echo "   (scenario without half-open skipped; run with NO_HALF_OPEN=1)"
  fi
else
  echo "== 6. Circuit breaker: no service/app/llm/breaker.py, skipping (optional)"
fi

echo
echo "Passed: $PASS, failed: $FAIL"
[ "$FAIL" -eq 0 ]