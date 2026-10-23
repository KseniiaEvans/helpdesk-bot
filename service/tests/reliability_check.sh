#!/usr/bin/env bash
# Приймальні перевірки Теми 7 (reliability) на запущеному стенді.
#
# Запуск з будь-якої папки:  bash service/tests/hw4_reliability_check.sh
#   BASE=http://localhost:8080   адреса сервісу
#   LAT_MAX=500                  поріг latency (мс) для збою на «гарячому» шляху
#   RESET=0                      не перезапускати service (тоді breaker може бути вже open)
#   NO_HALF_OPEN=1               додатково прогнати сценарій без half-open (~45 с,
#                                перезапускає service з BREAKER_HALF_OPEN=0 і повертає назад)
#
# Увага: скрипт робить `docker compose restart service`, бо стан circuit breaker
# живе в пам'яті процесу — інакше результати залежать від попередніх запусків.
set -u
cd "$(dirname "$0")/../.." || exit 1          # корінь репозиторію: там docker-compose.yml

BASE=${BASE:-http://localhost:8080}
LAT_MAX=${LAT_MAX:-500}
RESET=${RESET:-1}
NO_HALF_OPEN=${NO_HALF_OPEN:-0}

PASS=0; FAIL=0
ok() { echo "  ✅ $1"; PASS=$((PASS+1)); }
ko() { echo "  ❌ $1"; FAIL=$((FAIL+1)); }
check() { if [ "$1" = "$2" ]; then ok "$3"; else ko "$3 — очікував '$2', є '$1'"; fi; }

sql() { docker compose exec -T postgres psql -U llmops -d llmops -tAc "$1"; }
rds() { docker compose exec -T redis redis-cli "$@" 2>/dev/null; }
counter() { local v; v=$(rds GET stats:fallbacks); echo "${v:-0}"; }

TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
TS=$(date +%s)
LOG_SINCE=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# chat "текст" → заповнює CODE, CONTENT, RID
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

# рядок у requests саме для цього запиту
row() { sql "SELECT $1 FROM requests WHERE request_id = '$RID';"; }

# скільки подій такого типу записано в лог для цього запиту
events() {
  [ -n "$RID" ] || { echo "-"; return; }      # без request_id grep -F "" збіг би з усім
  docker compose logs service --since "$LOG_SINCE" 2>/dev/null \
    | grep -F "$RID" | grep -c "\"event\": \"$1\""
}
# подія без request_id (breaker_open/probe/closed пишуться на рівні моделі)
any_event() { docker compose logs service --since "$LOG_SINCE" 2>/dev/null \
                | grep -c "\"event\": \"$1\""; }
sleep_until() { local d=$(( $1 - $(date +%s) )); [ "$d" -gt 0 ] && sleep "$d"; return 0; }

# заглушка: власний текст, без вигаданих фактів (критерій Degradation з hw4.md)
check_stub() {
  [ "$CODE" = "200" ] && ok "HTTP 200, не 500" || ko "HTTP $CODE (очікував 200)"
  if [ -z "$CONTENT" ]; then ko "порожня відповідь"; return; fi
  case "$CONTENT" in
    *"Сервіс тимчасово недоступний"*) ko "текст стартерний: «${CONTENT}»" ;;
    *[0-9]*|*тікет*|*Тікет*|*зроблено*|*Зроблено*) ko "у заглушці вигаданий факт: «${CONTENT}»" ;;
    *) ok "ввічлива заглушка без вигаданих фактів" ;;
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
  echo "     (перезапуск service — скидаємо стан breaker)"
  docker compose restart service >/dev/null 2>&1
  wait_health || { ko "service не піднявся після рестарту"; exit 1; }
  LOG_SINCE=$(date -u +%Y-%m-%dT%H:%M:%SZ)
}

HAS_BREAKER=0; [ -f service/breaker.py ] && HAS_BREAKER=1

# ---------------------------------------------------------------------------
echo "== 0. Передумови"
[ "$(rds PING)" = "PONG" ] && ok "Redis піднятий" || ko "Redis недоступний"
wait_health && ok "service /health → 200" || { ko "service не відповідає на $BASE"; exit 1; }
reset_breakers

echo "== 1. Звичайне питання (базова лінія)"
chat "чим можеш допомогти? base-$TS"
check "$CODE" "200" "HTTP 200"
NORMAL="$CONTENT"
[ -n "$NORMAL" ] && ok "є відповідь: «${NORMAL}»" || ko "порожня відповідь"
check "$(row status)" "200" "у лозі status 200"
check "$(row model)" "mock-mini" "у лозі модель, що відповіла"

echo "== 2. Повна відмова: __fail_503 двічі"
C0=$(counter)
for n in 1 2; do
  chat "__fail_503 incident-$n-$TS"
  echo "   запит $n:"
  check_stub
  [ "$CONTENT" != "$NORMAL" ] || ko "заглушка збігається зі звичайною відповіддю"
  check "$(row status)" "503" "у лозі status 503"
  check "$(row model)" "mock-mini" "у лозі модель роутера (ніхто не відповів)"
  check "$(events llm_attempt_failed)" "2" "у лозі сервісу 2 невдалі спроби (mini → strong)"
done
LAT=$(row latency_ms)
if [ -n "$LAT" ] && [ "$LAT" -lt "$LAT_MAX" ]; then ok "другий збій: latency ${LAT} мс < ${LAT_MAX} мс (fast fail)"
else ko "другий збій: latency ${LAT:-?} мс ≥ ${LAT_MAX} мс"; fi
C1=$(counter)
check "$((C1-C0))" "2" "лічильник stats:fallbacks +2 (по одному переходу на запит)"

echo "== 3. Після інциденту — нормальна відповідь"
chat "чим можеш допомогти? after-$TS"
check "$CODE" "200" "HTTP 200"
[ -n "$CONTENT" ] && [ "$CONTENT" = "$NORMAL" ] && ok "та сама відповідь, що й до інциденту" \
  || ko "відповідь змінилась: «${CONTENT}»"
check "$(row status)" "200" "у лозі status 200"
check "$(row cache_status)" "miss" "дійшло до моделі, а не з кешу"

echo "== 4. Rate limit: __fail_429"
C0=$(counter)
chat "__fail_429 ratelimit-$TS"
check_stub
check "$(row status)" "429" "у лозі status 429 (статус провайдера, не 503)"
check "$(( $(counter) - C0 ))" "1" "лічильник stats:fallbacks +1"

echo "== 5. Слід: збої поруч зі звичайними 200"
st=$(sql "SELECT string_agg(DISTINCT status, ',' ORDER BY status) FROM requests
          WHERE created_at > now() - interval '10 minutes';")
for s in 200 429 503; do
  case ",$st," in *",$s,"*) ok "у requests за 10 хв є status $s" ;; *) ko "немає status $s (є: $st)" ;; esac
done
echo "     статуси за 10 хв:"
sql "SELECT '       ' || status || ': ' || count(*) FROM requests
     WHERE created_at > now() - interval '10 minutes' GROUP BY status ORDER BY status;"

echo "== 6. Код (рев'ю): у лог іде модель, що реально відповіла"
grep -q "answered_model = model" service/main.py && ok "answered_model = модель з ланцюга (chain[i])" \
  || ko "не знайшов присвоєння answered_model = model у циклі"
grep -Eq "answered_model or route_decision.model" service/main.py && ok "якщо ніхто не відповів — модель роутера" \
  || ko "не знайшов answered_model or route_decision.model"
grep -q "count_fallback" service/main.py && ok "count_fallback викликається в /chat" || ko "count_fallback не викликається"

# ---------------------------------------------------------------------------
if [ "$HAS_BREAKER" = "1" ]; then
  echo "== 7. Circuit breaker: 3 збої → open → half-open → closed"
  reset_breakers
  for n in 1 2 3; do chat "__fail_503 breaker-$n-$TS" >/dev/null; done
  [ "$(any_event breaker_open)" -ge 1 ] \
    && ok "після 3-го збою в лозі є breaker_open" || ko "немає breaker_open після 3 збоїв"

  C0=$(counter)
  HEALTHY="як скинути пароль у застосунку? probe-$TS"
  chat "$HEALTHY"
  echo "   одразу після 3-го збою (open):"
  check_stub
  check "$(row status)" "503" "у лозі status 503 — деградація без збою"
  [ "$(events breaker_skip)" != "-" ] && [ "$(events breaker_skip)" -ge 1 ] && ok "модель пропущена (breaker_skip)" || ko "немає breaker_skip"
  check "$(events llm_attempt_failed)" "0" "провайдер не викликався"
  LAT=$(row latency_ms)
  [ -n "$LAT" ] && [ "$LAT" -lt 100 ] && ok "відповідь миттєва: ${LAT} мс" || ko "latency ${LAT:-?} мс (очікував < 100)"
  check "$(( $(counter) - C0 ))" "0" "лічильник переходів не змінився (жодної спроби)"

  echo "   через 6 с (half-open, пробний запит):"
  sleep 6
  chat "$HEALTHY"                     # заглушка не кешується, тож той самий текст дійде до моделі
  check "$CODE" "200" "HTTP 200"
  case "$CONTENT" in *"тимчасові проблеми"*|"") ko "досі заглушка: «${CONTENT}»" ;; *) ok "нормальна відповідь: «${CONTENT}»" ;; esac
  check "$(row status)" "200" "у лозі status 200"
  [ "$(any_event breaker_probe)" -ge 1 ] \
    && ok "був пробний запит (breaker_probe)" || ko "немає breaker_probe"
  [ "$(any_event breaker_closed)" -ge 1 ] \
    && ok "breaker повернувся в closed" || ko "немає breaker_closed"

  if [ "$NO_HALF_OPEN" = "1" ]; then
    echo "== 8. Без half-open: відновлений провайдер заблокований весь період open"
    BREAKER_HALF_OPEN=0 docker compose up -d service >/dev/null 2>&1
    wait_health || { ko "service не піднявся з BREAKER_HALF_OPEN=0"; exit 1; }
    LOG_SINCE=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    for n in 1 2 3; do chat "__fail_503 nohalf-$n-$TS" >/dev/null; done
    T_OPEN=$(date +%s)
    HEALTHY="як скинути пароль? nohalf-$TS"
    for wait_to in 6 20; do
      sleep_until $(( T_OPEN + wait_to ))
      chat "$HEALTHY"
      check "$(row status)" "503" "через ${wait_to} с — досі заблоковано (status 503), хоча mock здоровий"
    done
    sleep_until $(( T_OPEN + 32 ))
    chat "$HEALTHY"
    check "$(row status)" "200" "після 30 с — модель знову доступна (status 200)"
    echo "     (повертаю BREAKER_HALF_OPEN за замовчуванням)"
    docker compose up -d service >/dev/null 2>&1
    wait_health || ko "service не піднявся після повернення налаштувань"
  else
    echo "   (сценарій без half-open пропущено — запусти з NO_HALF_OPEN=1)"
  fi
else
  echo "== 7. Circuit breaker — service/breaker.py немає, пропускаю (опційно)"
fi

echo
echo "Пройдено: $PASS, не пройдено: $FAIL"
[ "$FAIL" -eq 0 ]