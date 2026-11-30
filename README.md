# Дата-агент для ad-hoc аналитики по банковским данным (MVP, TRL 4)

Прототип аналитического дата-агента: загрузка Excel-выгрузок (`.xlsx`), профилирование качества данных, семантическая карточка, детерминированный read-only SQL-контур (`sqlglot` + SQLite `mode=ro` + `set_authorizer`), верификация чисел резюме («Факты / Гипотезы»), визуализация Plotly и экспорт в CSV/XLSX/PDF.

## Установка и настройка

```bash
python -m venv .venv
.venv\Scripts\activate      # Windows
pip install -r requirements.txt
pip install -r requirements-dev.txt
```

Скопируйте `.env.example` в `.env` и заполните `LLM_API_KEY` и `LLM_MODEL` (при необходимости `LLM_BASE_URL`).

## Инициализация БД, фикстуры и демо-отчёты

```bash
python scripts/init_db.py
python -m benchmarks.fixtures_generator
python scripts/seed_demo_reports.py
```

## Запуск интерфейса Streamlit

```bash
streamlit run ui/app.py
```

## Тесты, проверки и бенчмарк

```bash
pytest -q
ruff check .
python scripts/check_no_hardcode.py
python scripts/check_no_secrets.py
python -m benchmarks.runner --all
```

## Архитектура и лимиты

- `data_layer/` — импорт `.xlsx`, профилирование (8 кодов дефектов), карточка данных, реестр `AllowedSchema`, изолированные хранилища `meta.db` (WAL) и `datasets.db` (DELETE).
- `tools/` — AST-валидатор `sql_validator.py`, read-only исполнитель `sql_executor.py`, построитель графиков `chart_builder.py`, экспортёры `exporters/{csv,xlsx,pdf}_exporter.py`.
- `llm/` — OpenAI-совместимый клиент (`temperature=0`), системные промпты без хардкода, observability (`llm_call` + JSONL).
- `agent/` — детерминированные гарды, планировщик, рендер таблицы, верификация чисел `fact_checker.py`, 5-шаговый `AgentHarness` (лимит 5 шагов, 180 с).
- `ui/` — модульный интерфейс Streamlit (`app.py`, `sidebar.py`, `pages/`, `components/`).
- Лимиты импорта: ≤ 20 столбцов, ≤ 1 000 строк на лист, ≤ 20 МБ.
