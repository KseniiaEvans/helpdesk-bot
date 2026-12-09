# Incident Runbook — Helpdesk bot

Покрокові інструкції для відомих збоїв. Кожен сценарій — чотири кроки:
**Симптом → Підтвердження → Дія → Перевірка відновлення.**

Ранбук живе поруч із кодом: змінилась система (ендпоінт, назва плитки, команда) —
оновлюємо цей файл у тому самому PR.

---

## 0. Перед стартом

Усі команди виконуються **з кореня репозиторію**. Хости й ключ gateway задаються змінними:

```bash
# стандартні порти
export SVC=http://localhost:8080
export GW=http://localhost:4000

# ключ gateway — з кореневого .env (створюється один раз, див. README → Quick start)
export LITELLM_MASTER_KEY=$(sed -nE 's/^LITELLM_MASTER_KEY=([^[:space:]#]+).*/\1/p' .env)
```

> Якщо стек піднятий з `demo-ports.yml`, підставте зсунуті порти — це єдина
> підстановка в ранбуку, решта команд виконується дослівно:
> ```bash
> export SVC=http://localhost:8180
> export GW=http://localhost:4100
> ```
> UI тоді на http://localhost:4300 замість http://localhost:4200.

Запити кирилицею в `curl` нижче передаються як `\uXXXX`-escape у JSON — так вони
не ламаються в Git Bash / PowerShell. У чаті UI (ліворуч на http://localhost:4200)
ті самі запитання можна просто набрати текстом.

### Де що дивитись

| Що | Де |
|---|---|
| Плитки консолі | UI праворуч: **Вартість сьогодні**, **p95 latency**, **Запити**, **Cache-hit**, **Error rate**, **Fallback** |
| Ті самі цифри JSON-ом | `curl -s $SVC/observability` → `requests`, `p95_ms`, `cache_hit_pct`, `error_rate_pct`, `fallback_events` |
| Причини збоїв | `curl -s $SVC/observability/failures` → `provider_5xx`, `provider_429`, `garbage_response`, … |
| Стан провайдерів (картка **Надійність провайдерів**) | `curl -s $SVC/providers` → `ok` / `degraded` |
| Вартість | `curl -s $SVC/cost` |
| Лог запитів | таблиця `requests` у Postgres (команда нижче) |
| Події сервісу | `docker compose logs service` — один JSON-рядок на подію |

Як читати показники:

- **Fallback** (`fallback_events`) — **накопичувальний** лічильник переходів до
  наступної моделі fallback-ланцюга (`mock-mini → mock-strong`). Під час збою росте
  сходинками, після відновлення **перестає рости, але не зменшується**.
- **Error rate** (`error_rate_pct`) — частка записів за сьогодні зі `status <> '200'`.
  Саме вона **спадає** після відновлення.
- `latency_ms = 0` і токени `0 / 0`, `cache_status = 'hit'` у лозі — відповідь
  прийшла **з кешу**, модель не викликалась. Це не доказ, що провайдер живий.
- Користувач під час збою отримує HTTP **200** з текстом-заглушкою, а в лозі
  записується реальний статус провайдера (`503`) — тому error rate чесно росте.

### Корисні команди

```bash
# Останні 10 записів лога
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT created_at::time(0) AS t, model, status, cache_status, latency_ms, prompt_tokens, completion_tokens, prompt_version, route_reason FROM requests ORDER BY created_at DESC LIMIT 10;"

# Події збоїв і fallback у логах сервісу
docker compose logs service | grep -E 'llm_attempt_failed|llm_request_error|breaker_'

# Готовність gateway (холодний LiteLLM віддає 500 на перші запити) — чекаємо 200
curl -s -o /dev/null -w "%{http_code}\n" -X POST $GW/v1/chat/completions -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H "Content-Type: application/json" -d '{"model":"mock","messages":[{"role":"user","content":"hi"}]}'
```

---

## Сценарій 1. Збій провайдера (503)

| Крок | Що робимо |
|---|---|
| **Симптом** | Користувачі отримують «Вибачте, тимчасові проблеми на нашому боці. Спробуйте, будь ласка, трохи згодом.» замість відповіді по суті (для ескалацій — «Передаю ваше звернення оператору…»). Плитка **Error rate** росте. |
| **Підтвердження** | Плитка **Fallback** (`fallback_events`) росте; у `/observability/failures` росте `provider_5xx`; у таблиці `requests` нові записи зі `status = 503`; у логах сервісу `llm_attempt_failed` зі `status: 503` для `mock-mini` і `mock-strong`. |
| **Дія** | Ручне втручання **не потрібне**: fallback-ланцюг і graceful degradation спрацьовують автоматично. Дія — переконатися, що користувач бачить заглушку з HTTP 200, а не 500, і спостерігати. Якщо після ≥3 збоїв поспіль breaker відкрився (`/providers` → `degraded`), він сам пускає пробний запит кожні 5 с і закривається після першого успіху. Якщо збій триває довше ~15 хв — повідомити користувачів/команду, розглянути заміну провайдера в `gateway/litellm-config.yaml`. |
| **Перевірка відновлення** | **Нове** запитання, якого ще не було в кеші, отримує відповідь по суті; у лозі для нього `status = 200`, `cache_status = 'miss'`, `latency_ms > 0`; **Fallback** більше не росте; **Error rate** спадає. Після цього — перевірка кешу (крок 6 демо). |

> ⚠️ **Не перевіряйте відновлення запитанням, яке вже ставили.** Воно в кеші,
> відповідь прийде з `latency_ms = 0` навіть тоді, коли провайдер ще лежить,
> і демо «зазеленіє» посеред інциденту.

### Відтворення (демо, ~3 хв)

Навчальний збій вмикається маркером `__fail_503` у тексті повідомлення:
mock-provider відповідає на нього 503 — на обидві моделі ланцюга.

**Крок 0. Свіжий стек.** Інциденту потрібен порожній лог: 2–3 збої серед тисяч
старих записів майже не змінять error rate. `down -v` очищає лог, чергу
approvals і лічильники (Redis без volume).

```bash
docker compose down -v
docker compose up --build -d
```

Зачекайте ~30 с і переконайтеся, що gateway готовий (має бути `200`; якщо `500` — почекати й повторити):

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST $GW/v1/chat/completions -H "Authorization: Bearer $LITELLM_MASTER_KEY" -H "Content-Type: application/json" -d '{"model":"mock","messages":[{"role":"user","content":"hi"}]}'
```

**Крок 1. Нормальна робота** — «Як скинути пароль?» (у чаті UI або так):

```bash
curl -s -X POST $SVC/chat -H "Content-Type: application/json" -d '{"message":"\u042f\u043a \u0441\u043a\u0438\u043d\u0443\u0442\u0438 \u043f\u0430\u0440\u043e\u043b\u044c?"}'
curl -s $SVC/observability
```

Очікувано: відповідь по суті («Щоб скинути пароль: відкрийте сторінку входу…»),
`latency_ms > 0`; `requests = 1`, `error_rate_pct = 0.0`, `fallback_events = 0`.

**Крок 2. Початок інциденту** — два повідомлення з маркером:

```bash
curl -s -w "\nHTTP %{http_code}\n" -X POST $SVC/chat -H "Content-Type: application/json" -d '{"message":"__fail_503"}'
curl -s -w "\nHTTP %{http_code}\n" -X POST $SVC/chat -H "Content-Type: application/json" -d '{"message":"__fail_503"}'
```

Очікувано: обидва рази `HTTP 200` і `content` = «Вибачте, тимчасові проблеми на
нашому боці…» — ввічлива заглушка, **не** `500` і без вигаданих фактів.

**Крок 3. Підтвердження** — консоль і лог:

```bash
curl -s $SVC/observability
curl -s $SVC/observability/failures
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT created_at::time(0) AS t, model, status, cache_status, latency_ms FROM requests ORDER BY created_at DESC LIMIT 5;"
docker compose logs service | grep llm_attempt_failed
```

Очікувано: `fallback_events = 2` (по одному переходу `mock-mini → mock-strong`
на кожне повідомлення), `error_rate_pct ≈ 66.7` (2 збої з 3 запитів),
`provider_5xx = 4` (по дві невдалі спроби на повідомлення); у лозі два рядки зі
`status = 503`. У UI плитки **Fallback** і **Error rate** підсвічені.

**Крок 4. Дія** — автоматика вже відпрацювала; переконуємось, що breaker не
заблокував маршрути:

```bash
curl -s $SVC/providers
```

Після двох збоїв обидва провайдери `ok` (поріг breaker — 3 збої поспіль).
Якщо надіслали `__fail_503` три й більше разів, тут буде `degraded` — зачекайте
5–30 с: breaker сам зробить пробний запит.

**Крок 5. Перевірка відновлення** — **нове** запитання «Що ти можеш?» в UI або так:

```bash
curl -s -X POST $SVC/chat -H "Content-Type: application/json" -d '{"message":"\u0429\u043e \u0442\u0438 \u043c\u043e\u0436\u0435\u0448?"}'
curl -s $SVC/observability
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT created_at::time(0) AS t, model, status, cache_status, latency_ms, prompt_tokens, completion_tokens FROM requests ORDER BY created_at DESC LIMIT 1;"
```

Очікувано: відповідь по суті; в останньому записі `status = 200`,
`cache_status = miss`, `latency_ms > 0`, токени `> 0` — відповідала модель, а не кеш.
`fallback_events` лишився `2`, `error_rate_pct` спав до `50.0`.
→ **Інцидент можна закрити.**

**Крок 6. Кеш після збою.** Сервіс кешує лише успішні відповіді
(`status 200`, `finish_reason = stop`, без tool-call), тож заглушки в кеш потрапляти
не повинні. Перевіряємо, що жоден hit під час інциденту не віддав сміття:

```bash
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT created_at::time(0) AS t, status, cache_status, latency_ms FROM requests WHERE cache_status = 'hit' ORDER BY created_at DESC LIMIT 10;"
```

Якщо є підозра, що в кеш потрапила погана відповідь, видаляємо **лише записи
кешу відповідей** (`resp:*`):

```bash
docker compose exec -T redis sh -c "redis-cli --scan --pattern 'resp:*' | xargs -r redis-cli DEL"
```

> Не робіть `FLUSHDB`: у тому ж Redis лежать лічильники `stats:fallbacks`,
> `stats:failures`, `cache:hits/misses` — плитка **Fallback** обнулиться,
> і слід інциденту зникне з консолі.

---

## Сценарій 2. Погіршення якості відповідей

| Крок | Що робимо |
|---|---|
| **Симптом** | Скарги на некоректні / беззмістовні відповіді, при цьому **Error rate** і **p95 latency** у нормі. |
| **Підтвердження** | Яка версія промпта відповідала й коли її активували. Чи збігається початок скарг з активацією? Прогнати evals — чи ловлять вони регресію? |
| **Дія** | Rollback промпта на попередню версію однією командою. |
| **Перевірка відновлення** | У нових записах лога — попередня `prompt_version`; evals проходять поріг; скарги спадають. Кейс, на якому зламалось, — у `evals/golden.jsonl`. |

### Відтворення (демо, ~5 хв)

Як влаштована симуляція: mock-provider дає змістовні відповіді, лише коли
system-промпт містить слово «support». У реєстрі є версія `v1`
(«You are an assistant.») без нього — це «зламаний реліз». Робоча версія — `v2`.

**Крок 0. Стек запущений** (сценарій 1, крок 0), змінні `SVC` / `GW` задані,
залежності evals встановлені:

```bash
python -m venv .venv
source .venv/bin/activate # Unix
# .\.venv\Scripts\Activate.ps1 # Windows
pip install -r evals/requirements.txt
```

**Крок 1. Базовий стан** — evals зелені, активна `v2`:

```bash
SERVICE_URL=$SVC python evals/run.py --dataset evals/golden.jsonl --min-pass-rate 0.95; echo "exit=$?"
curl -s $SVC/prompts
```

Очікувано: останній рядок `eval: 20/20 passed (100%), required 19 (95%), critical failures: none → PASS`,
`exit=0`; `v2` — `active: true`.

**Крок 2. Зламаний реліз** — активуємо `v1`:

```bash
curl -s -X POST $SVC/prompts/v1/activate -H "X-Actor: demo"
```

**Крок 3. Симптом** — звичайне запитання «Як скинути пароль?»:

```bash
curl -s -X POST $SVC/chat -H "Content-Type: application/json" -d '{"message":"\u042f\u043a \u0441\u043a\u0438\u043d\u0443\u0442\u0438 \u043f\u0430\u0440\u043e\u043b\u044c?"}'
curl -s $SVC/observability
```

Очікувано: відповідь «не знаю» з `"prompt_version": "v1"`. Кеш не рятує: текст
промпта входить у ключ кешу, тож для `v1` це новий ключ. Error rate **не** росте —
HTTP 200, формально все «успішно». Саме тому цей тип інциденту не видно на HTTP-метриках.

**Крок 4. Підтвердження** — версія в лозі, історія активацій, evals:

```bash
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT created_at::time(0) AS t, prompt_version, status, cache_status FROM requests ORDER BY created_at DESC LIMIT 5;"
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT activated_at::time(0) AS t, from_version, to_version, action, actor FROM prompt_activations ORDER BY activated_at DESC LIMIT 5;"
SERVICE_URL=$SVC python evals/run.py --dataset evals/golden.jsonl --min-pass-rate 0.95; echo "exit=$?"
```

Очікувано: останні записи — `prompt_version = v1`; в історії активацій
`v2 → v1`, `actor = demo`; evals **нижче порогу**, `exit=1`.

**Крок 5. Дія** — rollback на `v2` однією командою (або кнопка «зробити активною»
на картці **Prompt registry** в UI):

```bash
curl -s -X POST $SVC/prompts/v2/activate -H "X-Actor: oncall"
```

**Крок 6. Перевірка відновлення:**

```bash
curl -s -X POST $SVC/chat -H "Content-Type: application/json" -d '{"message":"\u042f\u043a \u0441\u043a\u0438\u043d\u0443\u0442\u0438 \u043f\u0430\u0440\u043e\u043b\u044c?"}'
SERVICE_URL=$SVC python evals/run.py --dataset evals/golden.jsonl --min-pass-rate 0.95; echo "exit=$?"
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT activated_at::time(0) AS t, from_version, to_version, actor FROM prompt_activations ORDER BY activated_at DESC LIMIT 1;"
```

Очікувано: відповідь по суті з `"prompt_version": "v2"`; `20/20 passed`, `exit=0`;
остання активація `v1 → v2`, `actor = oncall`. → **Інцидент закрито.**

> Функція `promote_prompt` пише в колонку `action` значення `promote` і для відкату:
> відкат видно за парою `from_version → to_version` і `actor`.

---

## Сценарій 3. Зростання витрат

| Крок | Що робимо |
|---|---|
| **Симптом** | Плитка **Вартість сьогодні** росте швидше звичного / смужка бюджету наближається до ліміту (на 80% сервіс сам переходить в economy-режим, на 100% — hard stop із заготовленою відповіддю). |
| **Підтвердження** | Зрізи лога за моделлю, версією промпта і cache-hit: що саме подорожчало. |
| **Дія** | Залежно від причини: виріс `avg prompt_tokens` після нової версії → rollback промпта; більше запитів пішло на `mock-strong` → перевірити routing (`route_reason`); впав cache-hit → перевірити Redis (`docker compose exec -T redis redis-cli ping`). |
| **Перевірка відновлення** | Нові запити — зі звичною вартістю; зріз за версією промпта показує повернення до норми; **Вартість сьогодні** росте у звичному темпі. |

### Відтворення (демо, ~5 хв)

Як влаштована симуляція: найчастіша причина росту витрат без зміни трафіку — «роздутий»
промпт. Створюємо версію `v3`: той самий робочий промпт + ~40 000 символів
«інструкцій». Mock рахує токени як `довжина / 4`, тож кожен запит отримує ~10 000
prompt-токенів замість ~15 — вартість запиту зростає приблизно в 300 разів.

**Крок 0. Стек запущений, активна `v2`.** Якщо демо вже проганяли на цьому
стеку, запитання `hello …` лежать у кеші й не коштуватимуть нічого — тоді спершу
`docker compose down -v && docker compose up --build -d` (або видаліть `resp:*`,
сценарій 1, крок 6). Зафіксуйте вартість до початку:

```bash
curl -s $SVC/cost
```

**Крок 1. Нормальне навантаження** — 20 різних запитань на `v2` (різні тексти, щоб не влучати в кеш):

```bash
for i in $(seq 1 20); do curl -s -o /dev/null -X POST $SVC/chat -H "Content-Type: application/json" -d "{\"message\":\"hello $i\"}"; done
curl -s $SVC/cost
```

Очікувано: `today_usd` майже не змінився (тисячні частки цента).

**Крок 2. «Дорогий» реліз** — створюємо й активуємо `v3`:

```bash
docker compose exec -T postgres psql -U llmops -d llmops -c "INSERT INTO prompts (name, version, body, active) VALUES ('support-system', 'v3', 'You are a support assistant. Be concise and helpful. ' || repeat('Always follow the support policy. ', 1200), false) ON CONFLICT DO NOTHING;"
curl -s -X POST $SVC/prompts/v3/activate -H "X-Actor: demo"
```

**Крок 3. Симптом** — той самий обсяг трафіку, нові запитання:

```bash
for i in $(seq 1 20); do curl -s -o /dev/null -X POST $SVC/chat -H "Content-Type: application/json" -d "{\"message\":\"hello again $i\"}"; done
curl -s $SVC/cost
```

Очікувано: відповіді нормальні (промпт містить «support»), Error rate не змінюється,
але `today_usd` виріс приблизно на **$0.03** — плитка **Вартість сьогодні** це показує.

**Крок 4. Підтвердження** — зрізи лога:

```bash
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT prompt_version, count(*), round(avg(prompt_tokens)) AS avg_prompt_tokens, sum(cost_usd) AS usd FROM requests WHERE created_at::date = CURRENT_DATE AND cache_status = 'miss' GROUP BY prompt_version ORDER BY usd DESC NULLS LAST;"
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT model, count(*), sum(cost_usd) AS usd FROM requests WHERE created_at::date = CURRENT_DATE GROUP BY model ORDER BY usd DESC NULLS LAST;"
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT date_trunc('hour', created_at) AS h, count(*), round(avg(CASE WHEN cache_status='hit' THEN 1.0 ELSE 0 END)*100,1) AS cache_hit_pct, sum(cost_usd) AS usd FROM requests WHERE created_at > now() - interval '24 hours' GROUP BY h ORDER BY h;"
```

Очікувано: у `v3` `avg_prompt_tokens` ≈ 10 000 проти десятків у `v2`, і майже вся
сьогоднішня вартість — на `v3`. Модель та сама (`mock-mini`), cache-hit не впав —
причина в промпті, а не в routing чи кеші.

**Крок 5. Дія** — rollback на `v2`:

```bash
curl -s -X POST $SVC/prompts/v2/activate -H "X-Actor: oncall"
```

**Крок 6. Перевірка відновлення:**

```bash
for i in $(seq 1 5); do curl -s -o /dev/null -X POST $SVC/chat -H "Content-Type: application/json" -d "{\"message\":\"hello after $i\"}"; done
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT created_at::time(0) AS t, prompt_version, prompt_tokens, cost_usd FROM requests ORDER BY created_at DESC LIMIT 5;"
curl -s $SVC/cost
```

Очікувано: нові записи — `v2`, `prompt_tokens` знову десятки, `cost_usd` — мільйонні
частки долара; `today_usd` більше помітно не росте. → **Інцидент закрито.**
Вартість, уже витрачена на `v3`, лишається в сьогоднішній сумі — відкат зупиняє ріст,
а не повертає гроші.

### Опційно: перевірка бюджетної політики (80% → economy)

Щоб побачити реакцію сервісу на наближення до денного бюджету ($5), не витрачаючи
тисячі запитів, додаємо в лог **одну синтетичний** дорогий запис, позначений `route_reason = demo_budget`:

```bash
docker compose exec -T postgres psql -U llmops -d llmops -c "INSERT INTO requests (request_id, model, status, cost_usd, route_reason) VALUES (gen_random_uuid(), 'synthetic', '200', 4.10, 'demo_budget');"
curl -s $SVC/cost
curl -s -o /dev/null -X POST $SVC/chat -H "Content-Type: application/json" -d '{"message":"hello budget"}'
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT created_at::time(0) AS t, budget_mode, budget_reason FROM requests WHERE route_reason <> 'demo_budget' ORDER BY created_at DESC LIMIT 1;"
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT day, threshold, spent_usd FROM budget_alerts ORDER BY created_at DESC LIMIT 1;"
```

Очікувано: плитка **Вартість сьогодні** ≈ $4.13 / $5.00; наступний запит іде з
`budget_mode = economy` («spent 83% of daily budget» — точний відсоток залежить від уже витраченого); у `budget_alerts` — запис
з порогом `0.80`.

Прибрати синтетичний запис після демо (economy-режим вимкнеться з наступним запитом):

```bash
docker compose exec -T postgres psql -U llmops -d llmops -c "DELETE FROM requests WHERE route_reason = 'demo_budget';"
```

---

## Розбір навчального інциденту (503)

Хронологія з лога — час першого збою, останнього збою і першої «живої» відповіді
після нього:

```bash
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT created_at::time(0) AS t, status, cache_status, latency_ms FROM requests ORDER BY created_at;"
```

| Час | Подія |
|---|---|
| `16:39:57` | **Початок:** перший запит із `__fail_503` — mock-provider віддав 503 на `mock-mini` і на `mock-strong` |
| `16:39:59` | **Виявлення:** у консолі зросли плитки **Fallback** (0 → 2) і **Error rate** (0 → 66.7%); у лозі два записи зі `status = 503`, у `/observability/failures` — `provider_5xx = 4` |
| `16:39:57`–`16:41:38` | **Що бачив користувач:** HTTP 200 і ввічливу заглушку «Вибачте, тимчасові проблеми на нашому боці…» — без 500 і без вигаданих фактів |
| `16:41:38` | **Відновлення:** нове запитання «Що ти можеш?» отримало відповідь від моделі (`status 200`, `cache_status miss`, `latency_ms > 0`); **Fallback** більше не росте, **Error rate** спав до 50% |

> Часи — з прогону демо 05.11.2026 (колонка `t` запиту вище). При повторному
> відтворенні часи будуть інші, послідовність подій — та сама.

**Що зробимо, щоб запобігти повторенню?**
- Збій провайдера сам по собі не запобігти — тому механізм уже стоїть: fallback-ланцюг
  `mock-mini → mock-strong` + circuit breaker + заглушка. Наступний крок — **незалежний
  другий провайдер** у ланцюгу (на mock обидві моделі живуть в одному процесі, тож
  справжньої незалежності fallback поки не дає).
- **Ознака `degraded`** у таблиці `requests`, щоб відрізняти «користувач отримав
  заглушку» від повної відмови і рахувати SLI «частка змістовних відповідей».
- **Кейси з `forbid: ["тимчасові проблеми"]`** у `evals/golden.jsonl` (`order-2`, `fp-2`…`fp-4`)
  ловлять у CI-гейті регресію, коли звичайні запитання починають отримувати заглушку.

**Як ми дізналися про інцидент?**
- У навчальному інциденті — з консолі: плитки **Fallback** (0 → 2) і **Error rate**
  (0 → 66.7%) підсвітились одразу після збоїв, у лозі з'явились записи зі `status = 503`.
  Але ми знали, куди дивитися, бо самі викликали збій.
- У реальному житті ми б дізналися **зі скарг користувачів**: консоль показує
  проблему, лише коли на неї хтось дивиться, push-сповіщень немає. Це прогалина
  у спостережуваності.
- Що вже є: для стенда з профілем `monitoring` у `monitoring/alerts.yml` описано
  алерт `HighFallbackRate` (> 10% запитів `/chat` ідуть у fallback протягом 5 хв) —
  він спрацював би на такому збої, але видно його лише на http://localhost:9090/alerts.
  Закриваємо прогалину так: підключити Alertmanager з доставкою в канал чергового
  і додати алерт на симптом — `error_rate_pct` вище SLO протягом 10 хв.
