# Incident Runbook — Helpdesk bot

Покрокові інструкції для відомих збоїв. Кожен сценарій — чотири кроки:
**Симптом → Підтвердження → Дія → Перевірка відновлення.**

Ранбук живе поруч із кодом: змінилась система (ендпоінт, назва плитки, команда) —
оновлюємо цей файл у тому самому PR.

---

## 0. Перед стартом

Усі команди виконуються **з кореня репозиторію**. Хости задаються двома змінними:

```bash
# стандартні порти
export SVC=http://localhost:8080
export GW=http://localhost:4000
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
curl -s -o /dev/null -w "%{http_code}\n" -X POST $GW/v1/chat/completions -H "Content-Type: application/json" -d '{"model":"mock","messages":[{"role":"user","content":"hi"}]}'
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
curl -s -o /dev/null -w "%{http_code}\n" -X POST $GW/v1/chat/completions -H "Content-Type: application/json" -d '{"model":"mock","messages":[{"role":"user","content":"hi"}]}'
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
| **Підтвердження** | Яка версія промпта відповідала й коли її активували (команди нижче). Чи збігається початок скарг з активацією? Прогнати evals — чи ловлять вони регресію? |
| **Дія** | Rollback промпта на попередню версію однією командою (нижче). |
| **Перевірка відновлення** | У нових записах лога — попередня `prompt_version`; evals проходять поріг; скарги спадають. Кейс, на якому зламалось, — у `evals/golden.jsonl`. |

```bash
# Підтвердження: версія в останніх записах і історія активацій
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT prompt_version, count(*), min(created_at)::time(0) AS first_seen FROM requests WHERE created_at > now() - interval '1 hour' GROUP BY prompt_version;"
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT activated_at::time(0), from_version, to_version, action, actor FROM prompt_activations ORDER BY activated_at DESC LIMIT 5;"
curl -s $SVC/prompts

# Evals проти запущеного стека (той самий поріг, що в CI)
pip install -r evals/requirements.txt
SERVICE_URL=$SVC python evals/run.py --dataset evals/golden.jsonl --threshold 19

# Дія: rollback на робочу версію (v2)
curl -s -X POST $SVC/prompts/v2/activate -H "X-Actor: oncall"
```

Відтворити можна, активувавши зламану версію: `curl -s -X POST $SVC/prompts/v1/activate -H "X-Actor: demo"`
→ evals падають нижче порогу → rollback командою вище → evals знову зелені.
У UI те саме — кнопка «зробити активною» на картці **Prompt registry**.

---

## Сценарій 3. Зростання витрат

| Крок | Що робимо |
|---|---|
| **Симптом** | Плитка **Вартість сьогодні** росте швидше звичного / смужка бюджету наближається до ліміту (на 80% сервіс сам переходить в economy-режим, на 100% — hard stop із заготовленою відповіддю). |
| **Підтвердження** | Три зрізи лога (нижче): яка модель, яка версія промпта, чи впав cache-hit. |
| **Дія** | Залежно від причини: більше запитів пішло на `mock-strong` → перевірити routing (`route_reason`); виріс `avg prompt_tokens` після нової версії → rollback промпта (сценарій 2); впав cache-hit → перевірити Redis (`docker compose exec -T redis redis-cli ping`). |
| **Перевірка відновлення** | Зрізи повернулися до звичних пропорцій; **Вартість сьогодні** росте у звичному темпі; **Cache-hit** повернувся до норми. |

```bash
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT model, count(*), sum(cost_usd) AS usd FROM requests WHERE created_at::date = CURRENT_DATE GROUP BY model ORDER BY usd DESC NULLS LAST;"
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT prompt_version, count(*), round(avg(prompt_tokens)) AS avg_prompt_tokens, sum(cost_usd) AS usd FROM requests WHERE created_at::date = CURRENT_DATE GROUP BY prompt_version;"
docker compose exec -T postgres psql -U llmops -d llmops -c "SELECT date_trunc('hour', created_at) AS h, count(*), round(avg(CASE WHEN cache_status='hit' THEN 1.0 ELSE 0 END)*100,1) AS cache_hit_pct, sum(cost_usd) AS usd FROM requests WHERE created_at > now() - interval '24 hours' GROUP BY h ORDER BY h;"
curl -s $SVC/cost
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
