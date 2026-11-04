# Starter repository

Те, що студент клонує на першому уроці й дороблює до capstone.

**➡ Повний гайд для студента (вимоги, запуск, кожна папка, troubleshooting): [GETTING_STARTED.md](GETTING_STARTED.md).**
**➡ Домашні завдання — окремий файл на кожен тиждень: [homework/](homework/README.md).**
**➡ Інцидент-ранбук (збій провайдера 503, регресія якості, ріст витрат) з командами для відтворення: [INCIDENT_RUNBOOK.md](INCIDENT_RUNBOOK.md).**

## Що дається готовим, що добудовує студент

| Компонент | Дається готовим | Студент добудовує |
|---|---|---|
| UI (Angular) | готові в'юхи: Chat + Console/Observability | не змінює |
| App service (.NET) | skeleton | control plane: routing, fallback, cost, policies |
| Observability API (.NET) | skeleton | агрегати з Postgres (traces, p95, cost, error-taxonomy) у Console-в'юху |
| Gateway (LiteLLM) | базовий конфіг | моделі/провайдери, порядок fallback |
| Mock provider | готовий | використовує для тестів і failure-сценаріїв |
| Postgres | базова схема | розширює під logs / cost / prompt records |
| Eval runner (Python) | skeleton | dataset, graders, пороги |
| CI (GitHub Actions) | шаблон `.github/workflows/eval-gate.yml` | eval gate |
| Redis / дашборди | опційний шаблон | Redis — обов'язковий кеш; дашборди — профіль `monitoring` |

## Запуск (мінімальний стек)

```sh
docker compose up --build
```

Піднімаються: UI (`:4200`), сервіс (`:8080`), LiteLLM (`:4000`), Postgres, mock provider.
Для mock реальні ключі не потрібні. Redis — обов'язковий сервіс стеку (кеш відповідей і лічильники), піднімається разом з усім.

Зовнішні дашборди (опційно): `docker compose --profile monitoring up --build -d` → Grafana на http://localhost:3000, Prometheus (і алерти) на http://localhost:9090/alerts.

Якщо стандартні порти зайняті: `docker compose -f docker-compose.yml -f demo-ports.yml up --build -d` → UI :4300, сервіс :8180, gateway :4100, Postgres :25432, Redis :26379, Prometheus :19090, Grafana :13000.
Для оцінки якості (model-based evals): `cp gateway/.env.example gateway/.env` і заповнити ключі.
