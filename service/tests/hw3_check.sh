#!/usr/bin/env bash
# Приймальні перевірки HW3 на запущеному стенді.
# Запуск: docker compose up -d (з Redis!) → bash hw3_check.sh
set -u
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

echo "== 0. Передумови"
[ "$(rds PING)" = "PONG" ] && ok "Redis піднятий" || ko "Redis недоступний — кеш не працюватиме"
code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$BASE/chat" \
  -H 'Content-Type: application/json' -d '{"message":"hello"}')
[ "$code" = "200" ] && ok "запит без conversation_id → 200" || ko "запит без conversation_id → HTTP $code"

echo "== 1. Кеш: повтор не йде в модель"
H0=$(rds GET cache:hits); H0=${H0:-0}
M0=$(rds GET cache:misses); M0=${M0:-0}
MSG="login help $TS"
chat "{\"message\":\"$MSG\"}" >/dev/null
chat "{\"message\":\"$MSG\"}" >/dev/null
st=$(sql "SELECT string_agg(cache_status, ',') FROM (SELECT cache_status FROM requests ORDER BY created_at DESC LIMIT 2) t;")
[ "$st" = "hit,miss" ] && ok "останні два запити: hit, miss" || ko "очікував hit,miss — є '$st'"
zero=$(sql "SELECT (prompt_tokens=0 AND completion_tokens=0 AND cost_usd=0) FROM requests ORDER BY created_at DESC LIMIT 1;")
[ "$zero" = "t" ] && ok "у hit: 0 токенів і cost_usd = 0" || ko "у свіжішого рядка токени/вартість не нульові"

echo "== 2. Лічильники"
H1=$(rds GET cache:hits); M1=$(rds GET cache:misses)
[ $((H1-H0)) -eq 1 ] && ok "hits +1" || ko "hits змінився на $((H1-H0))"
[ $((M1-M0)) -eq 1 ] && ok "misses +1" || ko "misses змінився на $((M1-M0))"

echo "== 3. Ключ кешу містить промпт (негативна перевірка)"
read ACTIVE OTHER < <(curl -s "$BASE/prompts" | python3 -c "
import sys, json
ps = json.load(sys.stdin)
act = next(p['version'] for p in ps if p['active'])
oth = next((p['version'] for p in ps if not p['active']), '')
print(act, oth)")
if [ -z "$OTHER" ]; then
  ko "немає другої версії промпта для перевірки"
else
  curl -s -X POST "$BASE/prompts/$OTHER/activate" -H 'X-Actor: hw3-check' >/dev/null
  chat "{\"message\":\"$MSG\"}" >/dev/null
    row=$(sql "SELECT prompt_version || '|' || CASE WHEN prompt_tokens > 0 THEN 't' ELSE 'f' END FROM requests ORDER BY created_at DESC LIMIT 1;")
  [ "$row" = "$OTHER|t" ] && ok "після зміни промпта — miss ($OTHER)" || ko "очікував '$OTHER|t' — є '$row'"
  curl -s -X POST "$BASE/prompts/$ACTIVE/activate" -H 'X-Actor: hw3-check' >/dev/null
  echo "     (повернуто $ACTIVE)"
fi

echo "== 4. Інструмент: «Де моє замовлення #123?»"
resp=$(chat '{"message":"Where is my order #123?"}')
content=$(echo "$resp" | field content)
tool=$(echo "$resp" | field tool)
echo "     content: $content"
[ "$tool" = "lookup_order" ] && ok "tool = lookup_order" || ko "tool = '$tool'"
echo "$content" | grep -q "статус:" && ok "у відповіді є результат інструмента" || ko "результату інструмента немає"
chat '{"message":"Where is my order #123?"}' >/dev/null
st=$(sql "SELECT cache_status FROM requests ORDER BY created_at DESC LIMIT 1;")
[ "$st" = "miss" ] && ok "відповідь з інструментом не кешується" || ko "відповідь з інструментом взята з кешу"

echo "== 5. Ідемпотентність (опційно)"
t1=$(chat "{\"message\":\"refund please\",\"conversation_id\":\"$CONV\"}" | field content | grep -o 'T-[0-9a-f]*')
t2=$(chat "{\"message\":\"refund please\",\"conversation_id\":\"$CONV\"}" | field content | grep -o 'T-[0-9a-f]*')
[ -n "$t1" ] && [ "$t1" = "$t2" ] && ok "одна розмова, та сама дія → один тікет ($t1)" || ko "тікети різні: '$t1' vs '$t2'"
CONV2=$(uuidgen | tr 'A-Z' 'a-z')
t3=$(chat "{\"message\":\"refund please\",\"conversation_id\":\"$CONV2\"}" | field content | grep -o 'T-[0-9a-f]*')
[ -n "$t3" ] && [ "$t3" != "$t1" ] && ok "інша розмова → новий тікет ($t3)" || ko "інша розмова отримала той самий тікет"
t4=$(chat '{"message":"refund please"}' | field content | grep -o 'T-[0-9a-f]*')
t5=$(chat '{"message":"refund please"}' | field content | grep -o 'T-[0-9a-f]*')
[ -n "$t4" ] && [ "$t4" != "$t5" ] && ok "без conversation_id → різні тікети (межа request_id)" || ko "без conversation_id: '$t4' vs '$t5'"

echo
echo "Пройдено: $PASS, не пройдено: $FAIL"
[ "$FAIL" -eq 0 ]