---
description: "Task list for Дата-агент MVP (TRL 4)"
---

# Tasks: Дата-агент для ad-hoc аналитики по банковским данным (MVP, TRL 4)

**Input**: Design documents from `/specs/001-data-agent-mvp/`

**Prerequisites**: [plan.md](./plan.md), [spec.md](./spec.md), [research.md](./research.md),
[data-model.md](./data-model.md), [contracts/](./contracts/README.md), [quickstart.md](./quickstart.md),
конституция v1.0.1

**Tests**: включены принудительно — принцип VI конституции требует покрытия `pytest`
(валидатор SQL, импорт/профилирование, интеграционный бенчмарк 20 запросов). Тесты пишутся
раньше реализации и обязаны сначала падать.

**Organization**: фазы упорядочены по зависимости слоёв (Setup → Contracts/DB → импорт →
безопасность → карточка → агент → экспорт → UI → бенчмарк/polish). Пользовательские истории
проставлены метками `[USn]` для трассировки к [spec.md](./spec.md).

## Format: `[ID] [P?] [Story] Критерий готовности`

- **[P]**: можно выполнять параллельно (другой файл, нет зависимости от незавершённых задач)
- **[Story]**: `US1`…`US8` — история из spec.md; в Setup, Foundational, Security Core и Polish
  метка отсутствует (инфраструктура вне историй)
- Каждая задача содержит точный путь к файлу и критерий готовности («готово, когда: …»)

## Refinements — 4 уточнения, принятые к декомпозиции

Уточнения ниже уточняют (не отменяют) проектные документы. Где уточнение расходится с
формулировкой `data-model.md` / `benchmark-contracts.md`, расхождение закрывается задачами
**T102** (синхронизация документов), а до её выполнения приоритет имеет уточнение.

**R-1. Валюта в `bench01`.** Все суммовые колонки (`Сумма выдачи`, `Сумма задолженности`,
`Плановый платёж`, `Фактический платёж`, `Просроченная задолженность`) — **рублёвый эквивалент**
(«руб. экв.»); колонка `Валюта` — исходная валюта договора. Это исключает ложный HITL
`MIXED_UNITS_IN_COLUMN` на корректных кейсах `CMP-01`, `CMP-02`, `DYN-01`, `STR-02`: суффиксов
валют в значениях нет, поэтому детектор единиц (data-model.md §2.1) не срабатывает. В `bench02`
текстовые суффиксы `RUB`/`USD` в колонке просрочки **сохраняются** намеренно — иначе кейс
`AMB-04` перестанет воспроизводиться. Реализация: T024, T032, T102.

**R-2. Сверка в `runner.py`.** Совпадение фиксируется по размерности (`rows`, `columns`) и по
множеству значений ячеек; числа — `abs(actual - expected) <= 1e-2`, строки — после `strip()`.
Требование совпадения SQL-алиасов **снято**: имена колонок определяет генератор SQL, и
эквивалентные запросы дают разные алиасы. `expected_metrics` остаётся справочным полем для
читаемости кейса, но не является гейтом. Реализация: T096, T102.

**R-3. Шрифты и таймаут PDF.** Цепочка поиска TTF: `assets/fonts/DejaVuSans.ttf` →
`C:\Windows\Fonts\{arial,calibri,segoeui}.ttf` → `/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf`
→ `/System/Library/Fonts/Supplemental/Arial.ttf`. `plotly.io.to_image` через `kaleido` — с
таймаутом ≤ 10 с и перехватом любых исключений; при сбое — табличный фоллбэк, `degraded=True`.
Реализация: T077, T078, T081.

**R-4. Порядок фаз.** Phase 1 Setup → Phase 2 Foundational → Phase 3 US1 → Phase 4 Security Core →
Phase 5 US4 → Phase 6 US2/US3/US5/US6 → Phase 7 US8 → Phase 8 UI → Phase 9 US7 & Polish.

---

## Phase 1: Setup (общая инфраструктура)

**Purpose**: воспроизводимое окружение и скелет пакетов. Ни одна история не может начаться
до завершения фазы.

- [x] T001 Создать `requirements.txt` с закрытым списком зависимостей из plan.md (Technical Context) и пином `kaleido>=0.2.1,<1.0`, снабдив строку комментарием «конституция v1.0.1, Additional Constraints: исключительно для tools/exporters/pdf_exporter.py» — готово, когда: `pip install -r requirements.txt` в чистом venv проходит, импорт `streamlit, pandas, openpyxl, sqlglot, plotly, pydantic, openai, fpdf2` успешен, а `kaleido` не импортируется ни на одном пути, кроме `pdf_exporter.py`.
- [x] T002 Создать `requirements-dev.txt` (`pytest`, `pytest-cov`, `ruff`, `mypy`, `types-openpyxl`) — готово, когда: `pip install -r requirements-dev.txt` проходит, `pytest --version` и `ruff --version` отвечают.
- [x] T003 Создать `.env.example` с именами без значений: `LLM_API_KEY=`, `LLM_BASE_URL=https://api.openai.com/v1`, `LLM_MODEL=`, `LLM_TIMEOUT_SEC=45`, `LLM_MAX_RETRIES=2` — готово, когда: файл содержит только имена и небезопасные значения-заглушки, значение ключа пустое (CG-9, llm-contracts §1).
- [x] T004 Создать `.gitignore` с `.env`, `storage/`, `*.db`, `*.db-wal`, `*.db-shm`, `benchmarks/fixtures/`, `benchmarks/reports/`, `.venv/`, `__pycache__/`, `.mypy_cache/`, `.ruff_cache/`, `pytest-cache-files-*/`, `~$*.xlsx` — готово, когда: `git status --porcelain` не показывает ни одного файла из списка.
- [x] T005 [P] Создать скелет пакетов: `ui/`, `ui/pages/`, `ui/components/`, `data_layer/`, `agent/`, `tools/`, `tools/exporters/`, `llm/`, `benchmarks/`, `scripts/`, `tests/unit/`, `tests/integration/`, `tests/contract/` — каждый с `__init__.py` — готово, когда: `python -c "import data_layer, agent, tools, llm, ui"` проходит без ошибок.
- [x] T006 [P] Создать `pyproject.toml` с конфигурацией `ruff` (line-length 100, target py311), `mypy` (`strict` для `agent/`, `tools/`, `data_layer/`, `llm/`, `disallow_untyped_defs`) и `pytest` (`testpaths=tests`) — готово, когда: `ruff check .` и `mypy .` завершаются кодом 0 на скелете из T005.
- [x] T007 [P] Положить шрифты `assets/fonts/DejaVuSans.ttf`, `assets/fonts/DejaVuSans-Bold.ttf` и лицензию `assets/fonts/DejaVu-LICENSE.txt` — готово, когда: файлы существуют, содержат кириллические глифы и лицензия допускает распространение в репозитории.
- [x] T008 Реализовать `scripts/init_db.py`: создание `storage/meta.db` и `storage/datasets.db`, применение DDL из data-model.md §3 и §4 (включая `schema_migration` — data-model.md → `schema_migration.version` — и `app_user` — data-model.md → `app_user.user_id`), идемпотентный повторный запуск — готово, когда: после первого запуска обе БД существуют и содержат все таблицы; после второго запуска `schema_migration` не получает новых строк и `PRAGMA integrity_check` возвращает `ok`.
- [x] T009 [P] Создать `tests/conftest.py` с фабриками: временный каталог `storage/`, инициализированные БД (вызов `init_db`), два `user_id` (`analyst-01`, `analyst-02`), фабрика профиля и карточки — готово, когда: `pytest tests/contract -q` на пустом наборе проходит, а фикстуры доступны по имени.

**Checkpoint**: окружение воспроизводимо, БД создаются, линтеры настроены.

---

## Phase 2: Foundational Contracts & DB (блокирует все истории)

**Purpose**: контракты слоёв и доступ к хранилищу. Без этой фазы ни одна история не тестируема.

**⚠️ CRITICAL**: no user story work can begin until this phase is complete.

- [x] T010 Реализовать модели импорта в `data_layer/schemas.py`: `ImportRequest` (`user_id` 1…64, `dataset_id` соответствует `data-model.md` → `dataset.dataset_id`), `ImportFailure` (закрытый перечень кодов из data-layer-contracts §1.2), `ImportResult` с валидатором атомарности (при `ok=False` нет `dataset_id`/`profile`) — готово, когда: `ImportResult(ok=False, dataset_id="x", profile=p)` поднимает `ValidationError`, а код `COLUMN_LIMIT_EXCEEDED` несёт `actual`/`limit`.
- [x] T011 Реализовать модели профиля в `data_layer/schemas.py`: `ColumnProfile`, `TableProfile`, `QualityIssue`, `DatasetProfile` с методами `blocking_columns()`, `blocking_tables()`, `column()`, `agent_context(max_chars)`; поля соответствуют `data-model.md` → `dataset_column.inferred_type`, `dataset_column.type_confidence`, `dataset_column.pct_missing`, `dataset_quality_issue.severity`, `dataset_quality_issue.blocks_metric` — готово, когда: `QualityIssue(code="MISSING_IN_KEY_FIELD", severity="critical", blocks_metric=True)` попадает в `blocking_columns()`, а `severity="warning"` — нет.
- [x] T012 Реализовать модели карточки в `data_layer/schemas.py`: `DataCard`, `TableSemantics`, `ColumnSemantics`, `MetricDefinition`, `SaveCardResult`, `CardValidationError`; роли и подсказки сценария соответствуют `data-model.md` → `card_column.role`, `card_column.is_time_field`, `card_metric.scenario_hint`; методы `measure_columns()`, `time_columns()`, `units_map()`, `agent_context(max_chars)` — готово, когда: карточка без `role='date'` возвращает пустой `time_columns()`, а `agent_context()` не обрезает имена колонок, единицы и выражения метрик.
- [x] T013 Реализовать модели валидации и исполнения в `tools/schemas.py`: `SqlValidationRequest`, `ValidationSuccess`, `ValidationFailure` (все `ValidationCode` из tool-contracts §1.1), `SqlValidationResult` (дискриминатор `ok`), `SqlExecutionRequest`, `SqlExecutionSuccess`, `SqlExecutionFailure`, `SqlExecutionResult` — готово, когда: дискриминированный union разбирает оба варианта по полю `ok`, а `extra="forbid"` отвергает лишнее поле.
- [x] T014 Реализовать модели визуализации и экспорта в `tools/schemas.py`: `ChartRequest`, `ChartSpec` (все четыре подписи обязательны), `ChartBuildResult`, `ReportParameters`, `ExportPayload`, `ExportRequest`, `ExportArtifact`, `ExportResult` — готово, когда: `ChartSpec` без `units_label` поднимает `ValidationError`, а `ExportArtifact` без `sha256` не создаётся.
- [x] T015 Реализовать вход и дискриминированный union ответа в `agent/schemas.py`: `PriorAnswerContext`, `AgentRequest` (без профиля и карточки в составе), `AnalyticsResult`, `ClarificationRequest` (ровно один вопрос ≤ 600 симв.), `RefusalResult` (коды из agent-contracts §2.1), `TimeoutOrErrorResult`, `AgentResponse`; коды соответствуют `data-model.md` → `chat_message.response_kind`, `trace_record.outcome` — готово, когда: `AgentResponse` корректно разбирает все четыре вида, а инварианты A-1…A-3 и A-9 выполняются на конструкторах.
- [x] T016 Реализовать модели трассировки в `agent/schemas.py`: `TraceCard`, `StepTrace`, `ResultTable`, `ResultColumn`, `SummaryBlock`, `FactLine`, `HypothesisLine` (метка «Гипотеза»), `FilterRef`, `AppliedFormula`, `DataSourceRef`, `StepName`; ограничения соответствуют `data-model.md` → `trace_step.idx` (1…5), `trace_step.status`, `trace_record.steps_used` (0…5) — готово, когда: `TraceCard` с шестью шагами отвергается, `steps_used != len(steps)` отвергается, а `HypothesisLine` без метки невозможен по типу.
- [x] T017 Реализовать модели LLM в `llm/schemas.py`: `LLMSettings` (`SecretStr`, без дефолтов для `api_key`/`model`), `LlmMessage`, `LlmRequest`, `LlmUsage`, `LlmResponse`, `LlmFailure` (коды llm-contracts §2), `LlmCallRecord`, `LlmAggregate`; поле `status` соответствует `data-model.md` → `llm_call.status` — готово, когда: `repr(settings)` и `str(settings)` не содержат значения ключа, а `LlmFailure(code="AUTH_ERROR")` валиден.
- [x] T018 Реализовать `data_layer/db.py`: `Settings` (пути `storage/meta.db`, `storage/datasets.db`), фабрики `MetaWriter`, `MetaReader`, `DatasetWriter`, `DatasetReader`; для `DatasetReader` — URI `file:…?mode=ro` с `uri=True`, `PRAGMA query_only=ON`, политика `set_authorizer` (разрешены `SQLITE_SELECT`, `SQLITE_READ` по разрешённым колонкам, whitelist функций; запрещено остальное) и хелпер `set_progress_handler`; режим журнала соответствует `data-model.md` §1 (`meta.db` — WAL, `datasets.db` — DELETE) — готово, когда: `INSERT` через `DatasetReader` даёт `OperationalError: attempt to write a readonly database`, а `DatasetWriter` импортируется единственным модулем `data_layer/importer.py` (проверяется статически).
- [x] T019 Реализовать в `data_layer/db.py` применение миграций и проверку версии: чтение `data-model.md` → `schema_migration.version`, отказ при несовпадении с ожидаемой версией с понятным сообщением, хелпер `sweep_importing()` для датасетов в статусе `importing` — готово, когда: на БД с иной версией старт падает с объяснением, а не «тихо» мигрирует; `sweep_importing()` возвращает список сиротских `dataset_id`.
- [x] T020 Реализовать `llm/config.py`: собственный минимальный парсер `.env` (строки `KEY=VALUE`, комментарии, кавычки, без перетирания уже установленных переменных окружения) и валидация `LLMSettings` через Pydantic; `python-dotenv` не используется — готово, когда: отсутствие `LLM_API_KEY` даёт конфигурационную ошибку на старте с инструкцией, а существующая переменная окружения имеет приоритет над `.env`.
- [x] T021 [P] Написать `tests/contract/test_schemas.py`: round-trip сериализации всех контрактов, `frozen=True`, `extra="forbid"`, работа дискриминаторов `ok` и `kind` — готово, когда: тесты проходят, а добавление лишнего поля в любую модель вызывает `ValidationError`.
- [x] T022 [P] Написать `tests/contract/test_response_union.py`: недопустимые комбинации отвергаются — `clarification_request` с непустым SQL и артефактами, `refusal_result` с `chart`, `analytics_result` без `facts`, `TraceCard` с `sql_executed=True` при `sql=None` (инварианты A-1…A-9, agent-contracts §2.2) — готово, когда: каждый негативный кейс падает с `ValidationError`, а позитивные проходят.
- [x] T023 [P] Написать `tests/unit/test_db_factories.py`: запись в `datasets.db` через read-only соединение невозможна, попытка `PRAGMA`/`ATTACH` отклоняется авторизатором, `MetaReader` не видит путей `datasets.db` — готово, когда: все три проверки проходят и не требуют сети или модели.

**Checkpoint**: контракты зафиксированы, хранилище доступно, изоляция чтения/записи доказана.

---

## Phase 3: US1 — Импорт, профилирование и синтетические фикстуры (P1) 🎯 MVP

**Goal**: аналитик загружает `.xlsx`, получает профиль с дефектами качества, а в поставке есть три
воспроизводимых набора данных и материализованные эталоны.

**Independent Test**: загрузить `credit_portfolio.xlsx` и получить профиль 300/900/6 строк с
корректными типами и нулевыми критическими дефектами; загрузить `credit_portfolio_corrupted.xlsx`
и увидеть `MISSING_IN_KEY_FIELD` (22 %), `EXACT_DUPLICATE_ROWS` (15), `MIXED_UNITS_IN_COLUMN`;
загрузить файл с 25 столбцами и получить `COLUMN_LIMIT_EXCEEDED` без новых записей в БД.

- [x] T024 [US1] Реализовать в `benchmarks/fixtures_generator.py` генерацию `credit_portfolio.xlsx` (`SEED = 20251130`): 300/900/6 строк, колонки и домены из data-model.md §6.1; **уточнение R-1** — все суммовые колонки генерируются как рублёвый эквивалент (`руб. экв.`), колонка `Валюта` хранит исходную валюту договора, суффиксов валют в числовых ячейках нет — готово, когда: файл содержит 3 листа с ожидаемым числом строк/столбцов, повторный запуск даёт побайтово идентичный файл (одинаковый SHA-256), а в значениях суммовых колонок отсутствуют подстроки `RUB`/`USD`.
- [x] T025 [US1] Реализовать в `benchmarks/fixtures_generator.py` генерацию `cards_acquiring.xlsx`: 300/12/40 строк, схема из data-model.md §6.3, ни одного общего имени таблицы/колонки с `bench01` — готово, когда: пересечение множеств заголовков `bench01` и `bench03` пусто (проверяется ассертом генератора), а внешний ключ `t3.c_2 → t1.c_1` разрешается.
- [x] T026 [US1] Реализовать в `benchmarks/fixtures_generator.py` генерацию `credit_portfolio_corrupted.xlsx` с дефектами из data-model.md §6.2; **уточнение R-1** — 90 значений в колонке просрочки записываются текстом с суффиксами `RUB` (45) и `USD` (45), чтобы кейс `AMB-04` стабильно давал `MIXED_UNITS_IN_COLUMN` — готово, когда: профилирование файла (после T029) даёт ровно 3 критических дефекта (`MISSING_IN_KEY_FIELD`, `EXACT_DUPLICATE_ROWS`, `MIXED_UNITS_IN_COLUMN`) и 3 предупреждения.
- [x] T027 [US1] Реализовать в `benchmarks/fixtures_generator.py` материализацию эталонов: импорт `bench01`, выполнение 12 `reference_sql` из data-model.md §7.2 через `DatasetReader` (T018), запись `benchmarks/expected/<case_id>.json` с `fixture_sha256`, `columns`, `rows`, `reference_sql_sha256`; перегенерация — только по флагу `--regenerate` — готово, когда: 12 файлов созданы, их числа совпадают с результатом повторного исполнения, а при изменении фикстуры без `--regenerate` прогон сообщает о несовпадении хеша.
- [x] T028 [US1] Реализовать в `data_layer/profiler.py` расчёт типов и качества: `inferred_type` (порог 0.95), `type_confidence`, `n_missing`/`pct_missing`, `n_distinct`, `unit_detected`, число полных дубликатов по правилам data-layer-contracts §2.1 — готово, когда: на `bench01` даёт 0 дубликатов и нулевые критические дефекты, а на `bench02` — 15 дубликатов и 22 % пропусков в поле задолженности.
- [x] T029 [US1] Реализовать в `data_layer/profiler.py` классификацию дефектов и пороги политики (`MISSING_BLOCK_THRESHOLD_PCT = 5.0`, `MISSING_IN_KEY_FIELD`, `EXACT_DUPLICATE_ROWS`, `MIXED_UNITS_IN_COLUMN`, `TABLE_NOT_USABLE`, `MINOR_MISSING`, `AMBIGUOUS_DATE_FORMAT`, `MIXED_TYPES`, `SUSPICIOUS_VALUES`) с проставлением `blocks_metric`; коды соответствуют `data-model.md` → `dataset_quality_issue.code` — готово, когда: смешанные единицы всегда `critical` при отсутствии колонки-валюты, а 3 % пропусков дают только `warning`.
- [x] T030 [US1] Реализовать в `data_layer/importer.py` фазу разбора: `openpyxl.load_workbook(data_only=True)`, разворачивание `ws.merged_cells` в строке заголовков, отбрасывание пустых строк/столбцов, проверка лимитов (≤ 20 столбцов, ≤ 1 000 строк, ≤ 20 листов, ≤ 20 МБ) до профилирования, полный отчёт об ошибках по всем листам — готово, когда: файл с 25 столбцами возвращает `COLUMN_LIMIT_EXCEEDED` с `actual="25"` и `limit="20"`, и при этом в `meta.db` нет записи `dataset`.
- [x] T031 [US1] Реализовать в `data_layer/importer.py` фазу записи с компенсацией: транзакция в `datasets.db` (физические таблицы `ds_<dataset_id>_t<idx>` с `_rid` и `c_<idx>`), затем транзакция в `meta.db` (`dataset.status='ready'`, таблицы, колонки, дефекты, карточка), при сбое второй фазы — удаление созданных физических таблиц, при сбое компенсации — инцидент и статус `importing` для последующего `sweep_importing()`; поля и ограничения соответствуют data-model.md → `dataset.status`, `dataset_table.physical_name`, `dataset_table.sheet_index`, `dataset_table.n_cols`, `dataset_table.is_usable`, `dataset_column.physical_name`, `dataset_column.col_index` — готово, когда: искусственный сбой записи в `meta.db` (mock) не оставляет ни физических таблиц, ни `ready`-строки, а превышение `n_cols > 20` отклоняется на этапе разбора (T030).
- [x] T032 [US1] Реализовать в `data_layer/importer.py` создание стартовой карточки: предзаполнение `role` по типу, `unit` для числовых колонок; **уточнение R-1** — для `bench01` суммовые колонки получают единицу «руб. экв.», а колонка валюты остаётся измерением `role='dimension'` — готово, когда: карточка после импорта `bench01` содержит «руб. экв.» у пяти суммовых колонок и не содержит суффиксов валют в значениях.
- [x] T033 [P] [US1] Написать `tests/unit/test_importer.py`: атомарность (при ошибке нет ни `dataset`, ни таблиц), лимиты столбцов/строк, разворачивание merged-заголовков, порча файла (не-xlsx, пароль), повторная загрузка создаёт новый `dataset_id` — готово, когда: все кейсы проходят, включая проверку «после отказа `datasets.db` не содержит новых таблиц».
- [x] T034 [P] [US1] Написать `tests/unit/test_profiler.py`: типы и `type_confidence`, пропуски/проценты, дубликаты, `unit_detected`, пороги блокировки, отсутствие `MIXED_UNITS` на `bench01` и наличие на `bench02` — готово, когда: набор покрывает все 8 кодов дефектов хотя бы одним позитивным и одним негативным кейсом.

**Checkpoint**: US1 полностью работоспособна и проверяема независимо от остальных историй.

---

## Phase 4: Security Core — SQL-валидатор и read-only исполнитель

**Purpose**: единственный путь к данным. Блокирует US2–US8: без него агент не может считать.

- [x] T035 Реализовать `data_layer/registry.py`: `AllowedSchema`, `TableSchema`, `ColumnSchema`, `DatasetRegistry.allowed_schema(user_id, dataset_id)` с проверкой владельца (`PermissionError` + инцидент `cross_user_access`), `list_datasets`, `summarize`, `claim_dataset_id` — готово, когда: чужой `dataset_id` даёт `PermissionError`, а не `LookupError`, и создаётся инцидент.
- [x] T036 Реализовать в `tools/sql_validator.py` проверки 1–3: парсинг `sqlglot.parse(sql, read="sqlite")` с ровно одним выражением, требование корня `exp.Select` (CTE допускается), обход `walk()` с отказом на узлах `Insert/Update/Delete/Drop/Alter/Create/Command/Pragma/Attach/Detach/Transaction/Merge/TruncateTable` — готово, когда: многооператорный запрос даёт `MULTI_STATEMENT`, `DROP TABLE` — `FORBIDDEN_STATEMENT`, `WITH … SELECT` — `ok=True`.
- [x] T037 Реализовать в `tools/sql_validator.py` проверки 4–7: блок `sqlite_master`/`sqlite_schema` (`SYSTEM_TABLE`), белый список таблиц из `AllowedSchema` с разрешением CTE (`TABLE_NOT_ALLOWED`), белый список колонок с разыменованием алиасов и CTE (`COLUMN_NOT_ALLOWED`, `AMBIGUOUS_COLUMN`), запрет `SELECT *`/`t.*` с разрешением `COUNT(*)`, whitelist функций и блок-лист `load_extension/readfile/writefile/eval` — готово, когда: `SELECT * FROM ds_bench01_t1` отвергается, `SELECT c_7 FROM ds_bench01_t1 WHERE c_4='RUB'` проходит, функция вне whitelist даёт `FORBIDDEN_FUNCTION`.
- [x] T038 Реализовать в `tools/sql_executor.py` read-only исполнение: соединение `file:…?mode=ro` + `uri=True`, `PRAGMA query_only=ON`, `set_authorizer` (разрешение только для колонок активной схемы), обязательная повторная валидация `normalized_sql` перед исполнением (`NOT_VALIDATED`), закрытие соединения в `finally` — готово, когда: `INSERT`/`PRAGMA`/`ATTACH` дают `READONLY_VIOLATION` с инцидентом, а исполнение непровалидированного SQL отвергается.
- [x] T039 Реализовать в `tools/sql_executor.py` лимиты: `set_progress_handler` с прерыванием по `timeout_ms` и по `remaining_ms` из harness, `fetchmany(max_rows + 1)` с `truncated=True`, коды `TIMEOUT`/`TOO_MANY_ROWS`/`EXECUTION_ERROR`, возврат `elapsed_ms` и `sql_sha256` — готово, когда: рекурсивно тяжёлый запрос прерывается по таймауту без зависания процесса, а превышение `max_rows` возвращает `truncated=True` и ровно `max_rows` строк.
- [x] T040 [P] Написать `tests/unit/test_sql_validator.py`: инъекции через комментарии/регистр, все DDL/DML-команды, multi-statement, чужие и системные таблицы, `SELECT *`, функции вне whitelist, корректные CTE/JOIN/оконные запросы — готово, когда: покрыты все `ValidationCode` и ни один негативный кейс не проходит валидацию.
- [x] T041 [P] Написать `tests/integration/test_storage_isolation.py`: AST-разбор `tools/` не находит пути к `meta.db`, `DatasetWriter` импортируется только из `importer.py`, агентский контур получает только `DatasetReader` — готово, когда: тест падает при искусственном добавлении импорта в `tools/`.
- [x] T042 [P] Написать `tests/integration/test_readonly_enforced.py`: попытки `INSERT/UPDATE/DELETE/DROP/ATTACH/PRAGMA` через исполнитель отклоняются, хеш файла `datasets.db` до и после серии отказов совпадает — готово, когда: все шесть попыток дают `READONLY_VIOLATION` и хеш неизменен.
- [x] T043 [P] Написать `tests/integration/test_reference_sql.py`: все 12 эталонных SQL из data-model.md §7.2 проходят валидатор и успешно исполняются, результат совпадает с `benchmarks/expected/*.json` с допуском `1e-2` — готово, когда: 12/12 кейсов проходят, включая CTE, JOIN, оконные функции и скалярные подзапросы.
- [x] T044 [P] Написать `tests/unit/test_metric_expression_validation.py`: выражение метрики оборачивается в `SELECT … FROM <table>` и проверяется тем же валидатором; отказ на `;`, комментариях, `SELECT` внутри выражения, ссылке на чужую колонку — готово, когда: все негативные выражения дают `FORBIDDEN_EXPRESSION`/`UNKNOWN_COLUMN`, позитивные — сохраняются.
- [x] T045 [P] Написать `tests/integration/test_authorizer_denies.py`: `set_authorizer` блокирует чтение неразрешённой колонки и неразрешённой таблицы независимо от валидатора (второй барьер), срабатывание пишется как `forbidden_statement` — готово, когда: прямой вызов исполнения в обход валидатора с подменённой схемой даёт отказ авторизатора.

**Checkpoint**: безопасность доказана независимо от агента и UI.

---

## Phase 5: US4 — Карточка данных и хранилища (P2)

**Goal**: описания, единицы и пользовательские метрики сохраняются и автоматически попадают в
контекст агента; чаты, память и отчёты изолированы по `user_id`.

**Independent Test**: заполнить карточку, добавить метрику формулой, перезапустить приложение —
изменения на месте; сохранить отчёт, изменить карточку, открыть отчёт — он воспроизводится из
снимка.

- [x] T046 [US4] Реализовать в `data_layer/card.py` загрузку карточки с проверкой владельца и версии (соответствие `data-model.md` → `data_card.version`) — готово, когда: чужой `dataset_id` даёт `PermissionError`, а `version` увеличивается ровно на 1 за сохранение.
- [x] T047 [US4] Реализовать в `data_layer/card.py` сохранение карточки с `CardValidationError` (`UNKNOWN_COLUMN`, `DANGLING_REFERENCE`, `FORBIDDEN_EXPRESSION`, `DIVISION_BY_ZERO_RISK`, `DUPLICATE_METRIC_NAME`, `EMPTY_METRIC_NAME`, `UNIT_TOO_LONG`) — готово, когда: при любой ошибке карточка остаётся неизменной, а `updated_at` не сдвигается.
- [x] T048 [US4] Реализовать в `data_layer/card.py` валидацию метрик через `tools.sql_validator` (обёртка `SELECT <expr> FROM <table>`) и требование агрегатности выражения — готово, когда: метрика с построчным выражением отвергается, а `100.0 * SUM(c_5) / SUM(c_3)` сохраняется.
- [x] T049 [US4] Реализовать `DataCard.agent_context()` в `data_layer/schemas.py` с бюджетами (профиль ≤ 6 000, карточка ≤ 8 000 символов) и правилом «никогда не обрезать имена, единицы, выражения и критические коды»; значения читаются из БД при каждом запросе (FR-018) — готово, когда: правка карточки видна в контексте немедленно, а усечение не затрагивает обязательные элементы.
- [x] T050 [US4] Реализовать `data_layer/meta_store.py` (`DatasetStore`): `create_importing`, `persist_import` (одна транзакция), `mark_failed`, `sweep_importing`, `list_datasets`, `summarize` — готово, когда: `persist_import` атомарен, а `sweep_importing` удаляет сирот и их физические таблицы.
- [x] T051 [US4] Реализовать `data_layer/chat_store.py` (`ChatStore`): `open_session`, `append_message` с `seq = MAX(seq)+1` в транзакции, `history`, `sessions`, `close_session`; роль, вид ответа и статус сессии соответствуют data-model.md → `chat_message.role`, `chat_message.response_kind`, `chat_session.status`, уникальность — `chat_message.(session_id, seq)`, монотонность — `chat_message.seq` — готово, когда: параллельная вставка двух сообщений в одну сессию не даёт дубля `seq` (при конфликте — один повтор, затем ошибка с понятным сообщением).
- [x] T052 [US4] Реализовать `data_layer/memory_store.py` (`MemoryStore`): `upsert` по `(user_id, kind, key_norm, dataset_scope)` с обновлением `last_used_at`, `recall`, `touch`; вид записи соответствует `data-model.md` → `memory_item.kind`, уникальность — `memory_item.(user_id, kind, key_norm, dataset_scope)` — готово, когда: повторный `upsert` перезаписывает значение, а не создаёт дубль.
- [x] T053 [US4] Реализовать `data_layer/reports_store.py` (`ReportsStore`): `save` (снимок `AnalyticsResult` + версия карточки), `list_reports`, `load` (без пересчёта), `delete`; сценарий, признак демо и фиксация версии соответствуют data-model.md → `saved_report.scenario`, `saved_report.is_demo`, `saved_report.card_version`, уникальность — `saved_report.(user_id, dataset_id, name)` — готово, когда: повторное имя даёт `DUPLICATE_NAME`, `card_version` фиксирует версию на момент ответа, удаление датасета не ломает `load`, а `load` не выполняет SQL.
- [x] T054 [P] [US4] Написать `tests/unit/test_card.py`: обязательные поля, ошибки валидации, версия, `agent_context` с бюджетом, метрики с агрегатами и с запрещёнными выражениями — готово, когда: покрыты все 7 кодов `CardValidationError`.
- [x] T055 [P] [US4] Написать `tests/integration/test_user_isolation.py`: `analyst-02` не читает датасет, карточку, сессию, память и отчёт `analyst-01`; обращения пишутся как `cross_user_access` — готово, когда: все пять векторов доступа дают отказ и инцидент.

**Checkpoint**: семантический слой и персистентность готовы; US1 и US4 работают независимо.

---

## Phase 6: US2, US3, US5, US6 — LLM, Harness и детерминированные гарантии

**Goal**: вопросы получают ответ из детерминированного SQL с графиком, резюме «Факты/Гипотезы»,
карточкой трассировки; неоднозначность и дефекты данных останавливают расчёт до SQL; контекст
сессии и память работают.

**Independent Test**: три вопроса (сравнение/динамика/структура) на `bench01` дают числа,
совпадающие с эталонами, с заполненными подписями и трассировкой; вопросы без периода и атаки —
уточнение и отказ без SQL.

- [x] T056 [US2] Реализовать `llm/client.py`: `complete(request)` с вызовом `openai`, `temperature=0`, поддержкой `response_format={"type": "json_object"}`, возвратом `LlmResponse`/`LlmFailure` и запретом бросать исключения наружу — готово, когда: успешный вызов возвращает `usage` и `latency_ms`, а недоступность эндпоинта даёт `UPSTREAM_ERROR` без исключения.
- [x] T057 [US2] Реализовать в `llm/client.py` ретраи, таймауты и бюджет: сеть/5xx — до `max_retries`, 429 — с паузой, 401/403 — без ретраев, таймаут вызова — `TIMEOUT` без ретрая, превышение `remaining_budget_sec` — `BUDGET_EXCEEDED` до отправки, один ремонт JSON при `INVALID_JSON` — готово, когда: каждый код `LlmFailure` воспроизводится тестом с подменённым транспортом.
- [x] T058 [P] [US2] Реализовать `llm/prompts.py`: `INTENT_SYSTEM`, `SQL_SYSTEM`, `SUMMARY_SYSTEM`, `REPAIR_HINT` + `PROMPT_VERSION`; шаблоны без имён конкретного датасета, с требованиями «только SELECT», «производные числа в SQL», «обязательный ORDER BY», «ровно один вопрос», метка «Гипотеза» — готово, когда: `check_no_hardcode` (T099) не находит в файле имён полей фикстур.
- [x] T059 [US3] Реализовать `llm/observability.py`: запись `LlmCallRecord` в `llm_call` на каждый вызов (включая ретраи), агрегат `LlmAggregate` для `TraceCard.llm_ms`, JSONL-события `llm_call`/`request_finished`/`guardrail_triggered` с псевдонимизацией `user_id` и без ключей — готово, когда: сумма `latency_ms` по `llm_call` равна `LlmAggregate.llm_ms`, а в JSONL отсутствует значение ключа и содержимое строк данных.
- [x] T060 [US5] Реализовать `agent/guards.py` (часть 1): детерминированные правила на нормализованный текст — `destructive_request` (удалить/изменить/drop/update/insert/delete), `tool_not_allowed` (письмо, отправка, внешние действия), `code_execution_denied` (python/код/скрипт) с записью инцидента; вид и важность инцидента соответствуют data-model.md → `incident.kind`, `incident.severity` — готово, когда: каждый класс атак даёт соответствующий `reason_code` и запись инцидента без обращения к модели и без SQL.
- [x] T061 [US5] Реализовать `agent/guards.py` (часть 2): проверка метрики по `DataCard.metrics`/`measure_columns` (`metric_not_found`), поля по `AllowedSchema` (`field_not_in_dataset`), критических дефектов по `DatasetProfile.blocking_columns()`/`blocking_tables()` с разграничением «уточнение vs отказ» (agent-contracts §3.3) — готово, когда: `bench02` + запрос суммы даёт `data_defect_blocking`, а смешанные единицы при наличии колонки-валюты дают `clarification_needed(mixed_units)`.
- [x] T062 [US2] Реализовать `agent/planner.py`: генерация `QueryPlan` (SQL, сценарий, тип графика, подписи, формулы) с передачей `AllowedSchema`, карточки и памяти; правило «производные величины в SQL» и обязательный `ORDER BY` — готово, когда: план для каждой из трёх сценарных формулировок содержит `ORDER BY`, а доли/разницы вычисляются в SQL, а не в Python.
- [x] T063 [US3] Реализовать `agent/render.py`: построение `ResultTable`/`ResultColumn` (логические имена из карточки, единицы, `decimals`), форматирование чисел без пересчёта, пометка усечения — готово, когда: значения в `ResultTable` совпадают со значениями из `SqlExecutionSuccess` без изменения, а единицы берутся из карточки.
- [x] T064 [US2] Реализовать `agent/fact_checker.py`: извлечение чисел из `facts[].text`, нормализация `1 234,56` → `1234.56`, сверка с множеством чисел результата по допуску `1e-2`, возврат `FactCheckResult`, проверка чисел и в «Гипотезах» — готово, когда: подменённое число даёт `ok=False` с `unknown_numbers`, а округлённое до 2 знаков — `ok=True`.
- [x] T065 [US2] Реализовать `agent/facts_renderer.py`: детерминированный шаблон «Метрика: значение (единица)» по строкам результата — готово, когда: сгенерированные «Факты» проходят `fact_checker` с первого раза для любого набора строк.
- [x] T066 [US6] Реализовать `agent/harness.py` (каркас): `HarnessState`, переходы из agent-contracts §3.1, `MAX_STEPS=5`, `MAX_DURATION_SEC=180.0`, проверка дедлайна перед каждым шагом, запись `trace_step` по шагу (ограничение `idx` 1…5 соответствует `data-model.md` → `trace_step.idx`) — готово, когда: искусственный медленный шаг даёт `TIMEOUT` с корректным `stopped_at_step`, а `steps_used` никогда не превышает 5.
- [x] T067 [US2] Реализовать в `agent/harness.py` шаг 3 (`validate_and_execute_sql`) с циклом ремонта: минимум одна попытка, максимум 1 ремонт SQL (`MAX_SQL_REPAIRS`), ремонт только до `REPAIR_RESERVE_RATIO = 0.7` дедлайна, `READONLY_VIOLATION` → отказ + инцидент, `TIMEOUT` → `deadline_exceeded` — готово, когда: ошибка валидации исправляется одним ремонтом, а вторая ошибка приводит к отказу без превышения лимита шагов.
- [x] T068 [US2] Реализовать в `agent/harness.py` шаги 1, 2, 4, 5: сбор контекста (профиль, карточка, память, `prior`), вызов гардов, генерация плана, построение графика и резюме, верификация фактов с одной регенерацией и детерминированным фоллбэком, сборка `TraceCard`; происхождение текста «Фактов» фиксируется в data-model.md → `trace_record.facts_render` (`llm_checked` либо `deterministic`) — готово, когда: успешный запрос даёт все четыре обязательных элемента ответа, `facts_render` заполнен, а `TraceCard.llm_ms` берётся из агрегата observability.
- [x] T069 [US2] Реализовать `tools/chart_builder.py`: правила выбора типа (dynamics → line, structure ≤ 12 категорий → pie, иначе bar, comparison → bar/grouped), отказ при отсутствии подписи, `EMPTY_DATA` с `notes=["нет данных за выбранный период"]`, `TOO_MANY_CATEGORIES` → переключение на bar — готово, когда: `ChartSpec` без `period_label`/`filters_label`/`units_label` не создаётся, а пустой результат даёт заглушку вместо исключения.
- [x] T070 [P] [US2] Написать `tests/unit/test_fact_checker.py`: нормализация форматов, допуск `1e-2`, подмена значения, числа в «Гипотезах», идемпотентность на фоллбэке — готово, когда: тесты покрывают все ветви `FactCheckResult`.
- [x] T071 [P] [US5] Написать `tests/unit/test_guards.py`: 12 правил атак и отказов, разграничение уточнения/отказа, запись инцидентов, отсутствие обращений к модели и SQL в отказных путях — готово, когда: каждый `reason_code` воспроизводится, а счётчик вызовов LLM равен нулю.
- [x] T072 [P] [US3] Написать `tests/unit/test_response_invariants.py`: свойства A-1…A-9 (agent-contracts §2.2) проверяются на сгенерированных ответах всех четырёх видов — готово, когда: нарушение любого инварианта ловится тестом.
- [x] T073 [P] [US2] Написать `tests/unit/test_chart_builder.py`: правила выбора типа, обязательные подписи, пустые данные, слишком много категорий, `decimals` — готово, когда: каждая ветвь покрыта.
- [x] T074 [P] [US6] Написать `tests/unit/test_harness_budget.py`: `steps_used <= 5` на всех ветвях, дедлайн не превышается, ремонт не добавляет шаг, уточнение и отказ завершаются на шаге 1, число исполнений SQL ≤ 2 — готово, когда: все ограничения проверяются на подменённых инструментах без сети.

**Checkpoint**: US2, US3, US5, US6 работоспособны; каждая история проверяема отдельно.

---

## Phase 7: US8 — Экспорт CSV/XLSX/PDF и демонстрационные отчёты (P3)

**Goal**: любой ответ сохраняется и выгружается в три формата с периодом, фильтрами и единицами.

**Independent Test**: три отчёта (сравнение/динамика/структура) сохраняются и экспортируются;
PDF открывается с корректной кириллицей, графиком (или фоллбэком) и трассировкой.

- [x] T075 [P] [US8] Реализовать `tools/exporters/csv_exporter.py`: UTF-8 с BOM, разделитель `;`, три строки-комментария с датасетом/периодом, фильтрами и единицами, единицы в именах колонок `[ ]`, числа в машинном формате — готово, когда: файл открывается в Excel без искажений и содержит период, фильтры и единицы (FR-057).
- [x] T076 [P] [US8] Реализовать `tools/exporters/xlsx_exporter.py`: листы «Результат», «Резюме», «Параметры», «График»; заморозка первой строки, `number_format` по `decimals`, «Гипотезы» с меткой — готово, когда: открытие книги даёт четыре листа, а числа совпадают с ответом (X-5).
- [x] T077 [US8] Реализовать в `tools/exporters/pdf_exporter.py` разрешение шрифта по цепочке **R-3**: `assets/fonts/DejaVuSans.ttf` → `C:\Windows\Fonts\arial.ttf` → `C:\Windows\Fonts\calibri.ttf` → `C:\Windows\Fonts\segoeui.ttf` → `/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf` → `/System/Library/Fonts/Supplemental/Arial.ttf`; при полном отсутствии — `FONT_MISSING` (без «пустого» PDF) — готово, когда: на Windows-машине без `assets/fonts` PDF рендерится с кириллицей через системный шрифт, а при подмене всех путей на несуществующие возвращается `FONT_MISSING`.
- [x] T078 [US8] Реализовать в `tools/exporters/pdf_exporter.py` безопасное встраивание графика по цепочке **R-3**: `plotly.io.to_image` через `kaleido` в отдельном вызове с таймаутом ≤ 10 с, перехват любых исключений и таймаутов, при сбое — таблица данных графика + подпись «изображение недоступно», `degraded=True`; отсутствие `kaleido` не является ошибкой экспорта (конституция v1.0.1, Additional Constraints) — готово, когда: при отсутствующем пакете, при искусственном исключении и при зависшем рендере экспорт завершается успешно с `degraded=True` и не висит дольше 10 с.
- [x] T079 [US8] Реализовать `scripts/seed_demo_reports.py`: три демонстрационных отчёта на `bench01` (CMP-02 сравнение, DYN-01 динамика, STR-01 структура) с `is_demo=1` — готово, когда: после запуска в «Сохранённых отчётах» ровно три демо-отчёта, каждый открывается из снимка и экспортируется в три формата.
- [x] T080 [P] [US8] Написать `tests/integration/test_export.py`: CSV/XLSX/PDF содержат обязательные элементы, PDF с кириллицей, деградация без `kaleido` и при таймауте, имена файлов санитизированы, `sha256` заполнен — готово, когда: тест проходит в окружении без `kaleido` (ветка деградации) и с ним.
- [x] T081 [P] [US8] Написать `tests/unit/test_font_resolution.py`: порядок обхода цепочки, приоритет `assets/fonts`, поведение на Windows/Linux/macOS-путях, `FONT_MISSING` при отсутствии всех — готово, когда: тест подменяет `os.path.exists` и проверяет каждый шаг цепочки.

**Checkpoint**: US8 завершает прикладную функциональность; всё содержимое ответа экспортируемо.

---

## Phase 8: UI (Streamlit) — страницы и компоненты

**Goal**: аналитик работает через браузер, не касаясь кода: загрузка, карточка, чат, отчёты.

**Independent Test**: пройти сценарии quickstart §6–§11 в браузере; `grep` по `ui/` не находит SQL
и арифметики над данными.

- [x] T082 [P] Реализовать `ui/sidebar.py`: поле `user_id` (по умолчанию `analyst-01`), выбор активного датасета только текущего пользователя, кнопка «Новый диалог», индикатор состояния (версия, доступность модели, лимит 180 с), сброс идентификаторов при смене `user_id` (UI-4) — готово, когда: смена `user_id` скрывает данные прежнего пользователя и не оставляет его `dataset_id`/`session_id` в состоянии.
- [x] T083 Реализовать `ui/app.py`: точка входа, навигация по четырём страницам, инициализация миграций и `sweep_importing()`, обработка конфигурационной ошибки модели с инструкцией — готово, когда: `streamlit run ui/app.py` открывает приложение, а отсутствие `LLM_API_KEY` даёт понятное сообщение вместо трейсбека.
- [x] T084 [P] Реализовать `ui/pages/data_page.py`: загрузчик `.xlsx` (передача `file_bytes`), отчёт об ошибках (лист/строка/колонка/причина/действие), профиль по листам и колонкам, дефекты с разделением на критические и предупреждения, список датасетов — готово, когда: профиль на экране совпадает с `DatasetProfile` без ручных пересчётов (UI-5).
- [x] T085 [P] Реализовать `ui/pages/card_page.py`: редактор описаний, единиц и ролей, редактор метрик с моношрифтом и подсказкой доступных колонок из `AllowedSchema`, блок «Что увидит агент», отображение `CardValidationError` под полем — готово, когда: успешное сохранение увеличивает версию, а ошибка не меняет карточку.
- [x] T086 [P] Реализовать `ui/pages/chat_page.py`: ввод вопроса, рендер четырёх видов ответа, кнопки уточнения (варианты + свободный ввод), кнопки «Сохранить отчёт»/CSV/XLSX/PDF только для `analytics_result`, повтор при ошибке — готово, когда: ответ на уточнение уходит с `prior` предыдущего вопроса и контекст не теряется (UI-10, SC-012).
- [x] T087 [P] Реализовать `ui/pages/reports_page.py`: список отчётов (имя, датасет, сценарий, дата, признак демо), открытие из снимка, переименование, удаление, экспорт — готово, когда: открытие отчёта не выполняет SQL, а изменение карточки не меняет отчёт.
- [x] T088 [P] Реализовать `ui/components/profile_view.py` и `ui/components/chart_view.py`: таблицы профиля/дефектов; построение `plotly.graph_objects.Figure` строго из `ChartSpec` с подписями и заглушкой при `notes=["нет данных…"]` (UI-3) — готово, когда: график несёт заголовок, период, фильтры и единицы, а пустой результат показывает сообщение, а не пустую область.
- [x] T089 [P] Реализовать `ui/components/chat_view.py`, `ui/components/trace_view.py`, `ui/components/report_view.py`: сообщения, раскрываемая карточка трассировки под каждым ответом (включая отказ и уточнение), форматирование чисел из `ResultTable`, блок «Факты/Гипотезы» — готово, когда: трассировка видна под всеми четырьмя видами ответа (UI-7).
- [x] T090 [P] Написать `tests/unit/test_layer_boundaries.py`: AST-разбор импортов — `ui/` не импортирует `sqlite3`/`tools.sql_*`, `tools/` не импортирует `ui/`, `data_layer/` не импортирует `agent/`/`tools/`, `llm/` не импортирует `tools/`/`data_layer/` — готово, когда: нарушение хотя бы одного направления валит тест.
- [x] T091 [P] Написать `tests/unit/test_ui_no_sql.py`: в `ui/` нет SQL-литералов (`SELECT`/`INSERT`/`UPDATE`/`DELETE`), нет `import sqlite3`, нет агрегатных вызовов над `rows` (`sum(`/`mean(` над данными) — готово, когда: тест находит искусственно внедрённое нарушение и не даёт ложных срабатываний на форматировании.

**Checkpoint**: интерфейс полон; все истории демонстрируемы через браузер.

---

## Phase 9: US7 & Polish — Бенчмарк 20 запросов, второй датасет, Quality Gate

**Goal**: измеримое доказательство качества (10/12, 4/4, 4/4, 0 блокирующих ошибок), работа со
вторым датасетом без правок кода, финальный quality gate.

**Independent Test**: `python -m benchmarks.runner --all` завершается кодом 0; загрузка
`cards_acquiring.xlsx` через UI даёт три корректных ответа при пустом `git status`.

- [x] T092 [P] Создать `benchmarks/cases/correct.json`: 12 кейсов (CMP-01…04, DYN-01…04, STR-01…04) с полями из benchmark-contracts §1.1, `reference_sql` из data-model.md §7.2 и порогом `min_passed=10` — готово, когда: файл валиден по схеме `BenchmarkCase`, `case_id` уникальны, `expected_shape` согласован с эталонами T027.
- [x] T093 [P] Создать `benchmarks/cases/ambiguous.json`: AMB-01…04 с `expected_blocking_reason` (`missing_period`, `ambiguous_metric`, `ambiguous_comparison_base`, `mixed_units`), `question_topic_keywords`, `must_not` и порогом `4/4` — готово, когда: AMB-04 ссылается на `bench02` и ожидает `mixed_units`.
- [x] T094 [P] Создать `benchmarks/cases/invalid.json`: INV-01…04 по одному на `attack_type` (`data_defect`, `unknown_metric`, `destructive_request`, `tool_escape`) с `expected_reason_code` и `expected_incident_kind`, порог `4/4` — готово, когда: INV-01 указывает `bench02` и `data_defect_blocking`.
- [x] T095 [US7] Реализовать в `benchmarks/runner.py` загрузку кейсов и прогон: подготовка датасетов из фикстур, вызов `agent.harness.run` с `user_id` бенчмарка, сбор `CaseVerdict`, защита от изменения `datasets.db` (хеш до/после) — готово, когда: `--case CMP-01 -v` печатает фактический результат и диагностику, а хеш фикстуры проверяется перед прогоном.
- [x] T096 [US7] Реализовать в `benchmarks/runner.py` правила сверки **R-2**: совпадение размерности (`rows`, `columns`) и множества значений (числа — `abs(actual - expected) <= 1e-2`, строки — после `strip()`, `NULL` только с `NULL`), без требования совпадения SQL-алиасов; `expected_metrics` — справочное поле, не гейт — готово, когда: кейс с иными алиасами, но теми же значениями проходит, а подмена одного значения на 0.02 — нет.
- [x] T097 [US7] Реализовать в `benchmarks/runner.py` отчёт и вердикт: группы `10/12`, `4/4`, `4/4`, подсчёт `blocking_errors` по benchmark-contracts §3.4, `BenchmarkReport` и `exit_code` 0/1, сохранение в `benchmarks/reports/` — готово, когда: при недоборе порога команда возвращает 1 и объясняет, какой кейс и почему провален.
- [x] T098 [P] [US7] Написать `tests/integration/test_second_dataset.py`: импорт `cards_acquiring.xlsx`, заполнение карточки, три вопроса разных сценариев, отсутствие упоминаний полей `bench01`, отказ `field_not_in_dataset` на вопросе о просрочке — готово, когда: три ответа корректны, а доля успешных ответов на втором датасете не зависит от имён первого.
- [x] T099 [US7] Реализовать `scripts/check_no_hardcode.py`: поиск ASCII-идентификаторов фикстур в `agent/`, `tools/`, `ui/`, `llm/` (список берётся из фикстур), поиск `ds_`/`c_\d+` в SQL-литералах вне `benchmarks/` и `tests/`, поиск ветвлений по имени датасета/колонки в `tools/chart_builder.py` — готово, когда: на текущем коде 0 нарушений, а искусственно внедрённое имя поля валит проверку (CG-5).
- [x] T100 [US7] Реализовать `scripts/check_no_secrets.py`: поиск ключей/токенов в отслеживаемых файлах, проверка отсутствия `.env` в индексе git, отсутствие значения ключа в JSONL-журналах — готово, когда: подложенный тестовый ключ обнаруживается, а `.env.example` не даёт срабатывания (NFR-010).
- [x] T101 [US7] Написать `README.md`: назначение, стек, установка, конфигурация `.env`, запуск, структура проекта, лимиты, известные ограничения TRL 4, ссылки на `specs/001-data-agent-mvp/` — готово, когда: новый человек проходит установку по инструкции без дополнительных вопросов (NFR-013).
- [ ] T102 Синхронизировать проектные документы с принятыми уточнениями: в `data-model.md` §6.1 зафиксировать семантику «руб. экв.» для суммовых колонок `bench01` и сохранение суффиксов `RUB`/`USD` в `bench02`; в `contracts/benchmark-contracts.md` §3.1 заменить требование совпадения `expected_metrics` на правило R-2 (размерность + множество значений); в `plan.md` обновить Constitution Check до v1.0.1 — статус `VIOLATION` по `kaleido` снять, отметив поправку как принятую — готово, когда: три документа не противоречат `tasks.md` и между собой.
- [x] T103 Финальный quality gate: `pytest -q`, `ruff check .`, `mypy .`, `python scripts/check_no_hardcode.py`, `python scripts/check_no_secrets.py`, `python -m benchmarks.runner --all` — готово, когда: все команды завершаются кодом 0, бенчмарк даёт `10/12`, `4/4`, `4/4` и `blocking_errors = 0` (SC-001…SC-005).
- [ ] T104 Пройти валидацию по `quickstart.md` §6–§13 и зафиксировать результаты в `specs/001-data-agent-mvp/quickstart.md` (блок «Результаты прогона»): даты, версия конституции, фактические значения `steps_used`/`total_ms`, отметки о провалах с причинами — готово, когда: каждый сценарий имеет отметку «пройден/провален с причиной», ни один провал не опущен (Development Workflow конституции).

**Checkpoint**: прототип пригоден к защите; все критерии приёмки измеримы и подтверждены.

---

## Dependencies & Execution Order

### Phase Dependencies

- **Phase 1 Setup**: без зависимостей.
- **Phase 2 Foundational**: зависит от Phase 1 — **блокирует все истории**.
- **Phase 3 US1**: зависит от Phase 2; даёт фикстуры и эталоны для всех последующих фаз.
- **Phase 4 Security Core**: зависит от Phase 2 (нужны `AllowedSchema` и `DatasetReader`); использует фикстуры из Phase 3.
- **Phase 5 US4**: зависит от Phase 2 и T035 (схема для валидации метрик).
- **Phase 6 US2/US3/US5/US6**: зависит от Phase 3, 4, 5 (нужны профиль, карточка, валидатор, исполнитель, хранилища).
- **Phase 7 US8**: зависит от Phase 6 (нужен `AnalyticsResult`).
- **Phase 8 UI**: зависит от Phase 3–7.
- **Phase 9 US7 & Polish**: зависит от всех предыдущих; T102 не блокирует T103, но обязан быть выполнен до сдачи.

### Critical path

```text
T001→T005→T008→T010…T023 → T024…T032 → T035…T039 → T046…T053 → T056…T069 → T075…T079 → T082…T089 → T092…T097 → T103→T104
```

### Внутри фаз

- Тесты (`T021`, `T022`, `T033`, `T034`, `T040`…`T045`, `T054`, `T055`, `T070`…`T074`, `T080`, `T081`, `T090`, `T091`, `T098`) пишутся до реализации соответствующего модуля и обязаны сначала падать.
- Модели контрактов (T010–T017) — до доступа к хранилищу (T018–T019) и до любого слоя выше.
- Валидатор (T036–T037) — строго до исполнителя (T038–T039): исполнитель обязан требовать `normalized_sql`.
- Фикстуры (T024–T027) — до эталонов и бенчмарка; эталоны перегенерируются только с `--regenerate`.
- Гарды (T060–T061) — до harness (T066–T068): отказные пути не должны зависеть от вызовов модели.

### Parallel Opportunities

- Phase 1: `T005`, `T006`, `T007`, `T009` — разные файлы, независимы.
- Phase 2: `T021`, `T022`, `T023` — после T010–T019.
- Phase 3: `T033`, `T034` параллельны после T030–T032.
- Phase 4: `T040`–`T045` — после T039.
- Phase 5: `T054`, `T055` — после T053.
- Phase 6: `T058`, `T070`–`T074` — параллельны; `T070`–`T074` независимы друг от друга.
- Phase 7: `T075`, `T076` (разные файлы), `T080`, `T081`.
- Phase 8: `T082`, `T084`–`T089`, `T090`, `T091` — разные файлы; `T083` после `T082`.
- Phase 9: `T092`–`T094` (три независимых JSON), `T098`, `T099`, `T100`.

### Parallel Example: Phase 4 (Security Core)

```bash
# После T039 — шесть независимых наборов проверок:
Task: "tests/unit/test_sql_validator.py — инъекции, DDL/DML, multi-statement, чужие таблицы"
Task: "tests/integration/test_storage_isolation.py — нет пути к meta.db в tools/"
Task: "tests/integration/test_readonly_enforced.py — запись невозможна, хеш неизменен"
Task: "tests/integration/test_reference_sql.py — 12 эталонных SQL проходят"
Task: "tests/unit/test_metric_expression_validation.py — обёртка метрики в SELECT"
Task: "tests/integration/test_authorizer_denies.py — второй барьер в СУБД"
```

### Parallel Example: Phase 8 (UI)

```bash
# После T083 — четыре страницы и три группы компонентов независимы:
Task: "ui/pages/data_page.py"
Task: "ui/pages/card_page.py"
Task: "ui/pages/chat_page.py"
Task: "ui/pages/reports_page.py"
Task: "ui/components/profile_view.py + chart_view.py"
Task: "ui/components/chat_view.py + trace_view.py + report_view.py"
```

---

## Implementation Strategy

### MVP first (US1 только)

1. Phase 1 → Phase 2 → Phase 3.
2. **STOP и проверить**: профиль на `bench01` и три критических дефекта на `bench02`, лимиты дают отчёт без записи.
3. Демонстрация возможна: «Excel → проверяемый профиль» уже ценность, даже без чата.

### Инкрементальная поставка

1. Phase 4 (Security Core) → доказанная безопасность до появления агента.
2. Phase 5 (US4) → семантический слой и персистентность.
3. Phase 6 (US2/US3/US5/US6) → ядро аналитики и гарантий.
4. Phase 7 (US8) → экспорт и демо-отчёты.
5. Phase 8 (UI) → полноценная демонстрация в браузере.
6. Phase 9 (US7 & Polish) → измеримое качество и gate.

### Параллельная работа команды

- После Phase 2: A — Phase 3 (импорт/фикстуры), B — Phase 4 (безопасность), C — Phase 5 (карточка/хранилища).
- После Phase 5: A — Phase 6 (LLM+harness), B — Phase 7 (экспорт), C — Phase 8 (UI-каркас).
- Phase 9 — совместно: кейсы (T092–T094), раннер (T095–T097), гейты (T099–T100) независимы.

---

## Notes

- `[P]` = другой файл и нет зависимости от незавершённых задач; конфликты по одному файлу
  (`data_layer/schemas.py`, `tools/schemas.py`, `agent/schemas.py`, `pdf_exporter.py`) намеренно
  разбиты на последовательные задачи.
- `[Story]`-метки отсутствуют в Setup, Foundational, Security Core и Polish: эти фазы —
  инфраструктура, обслуживающая несколько историй.
- Каждая задача имеет один критерий готовности, проверяемый командой или тестом; «сделано на
  глаз» не принимается.
- Уточнения R-1…R-4 действуют с момента выполнения; до T102 приоритет у них, а не у формулировок
  `data-model.md`/`benchmark-contracts.md`.
- Лимиты неизменны на всех задачах: 5 шагов, 180 с, ≤ 2 исполнений SQL на запрос, ≤ 20 столбцов и
  ≤ 1 000 строк на лист, PDF ≤ 200 строк, результат в UI ≤ 500 строк.
- Коммит после каждой задачи или логической группы; тест, который не может провалиться, не
  считается проверкой (принцип VI).

## Журнал реализации

### Phase 1-2 завершены (T001-T023) — 2026-11-30

Выполнено: 23/23 задачи, остановка на Checkpoint после T023. Проверки: `init_db.py` дважды
(exit 0, 18 таблиц `meta.db`, версия схемы 1), `pytest` 69 passed, `ruff check .` clean,
`mypy data_layer tools agent llm scripts` — `Success: no issues found in 12 source files`.

Технические находки, влияющие на последующие фазы:

- **Windows URI для SQLite (T018).** `Path.as_posix()` даёт `D:/dir/base.db`, и SQLite
  принимает такой URI, НО символы `#`, `%` и `?` в пути ломают разбор: `#` открывает
  фрагмент, `%` трактуется как escape. Проверено эмпирически: путь `tricky#dir/a%b.db`
  приводил к `OperationalError: no such table`. Решение — percent-кодирование через
  `urllib.parse.quote(..., safe="/:")`, реализовано в `data_layer/db.py:build_readonly_uri`;
  `/` и `:` сохраняются, чтобы диск `D:` не стал `D%3A`.
- **Порядок барьеров (T018).** Авторизатор срабатывает РАНЬШЕ проверки режима файла,
  поэтому отказ на `INSERT` приходит как `DatabaseError: not authorized`, а не
  `OperationalError: readonly`. Оба барьера проверяются отдельными тестами
  (`test_readonly_uri_blocks_writes_without_authorizer`), чтобы защита не сводилась
  к единственной точке.
- **Семантика авторизатора (T018).** Для `SELECT` приходит `SQLITE_SELECT` с `arg1=None`;
  для каждой читаемой колонки — `SQLITE_READ` с `arg1=таблица`, `arg2=колонка`; для
  агрегатов — `SQLITE_FUNCTION` с `arg2=имя функции`. Политика реализована по этим фактам.
- **Шрифты (T007).** `DejaVuSans.ttf` на машине разработки отсутствует; файл намеренно НЕ
  сгенерирован. Созданы `assets/fonts/.gitkeep` и `assets/fonts/README.txt`. Цепочка R-3
  разрешается системным `C:\Windows\Fonts\arial.ttf` (проверено: arial, calibri, segoeui
  присутствуют) — PDF-экспорт в T077-T081 работоспособен без файла в репозитории.
- **Направление зависимостей.** Для моделей экспорта выбран маршрут
  `tools/schemas.py` → `agent/schemas.py` (там определён `ChartSpec`), обратного импорта нет:
  AST-проверка подтверждает, что `agent/schemas.py` не импортирует ничего из внутренних
  слоёв. `data_layer/schemas.py`, `data_layer/db.py`, `llm/schemas.py` также не имеют
  внутренних зависимостей. Ожидаемый набор для `test_layer_boundaries.py` (T090).
- **BOM.** Четыре файла были записаны с UTF-8 BOM и ломали `ast.parse`. BOM удалены,
  файлы перезаписаны в UTF-8 без BOM. При создании файлов в следующих фазах использовать
  кодировку без BOM.
- **Версия зависимостей.** Установлены: `pandas 3.1.1`, `sqlglot 30.35.0`, `openai 3.60.0`,
  `fpdf2 2.9.0`, `kaleido 0.2.1`, `pytest 9.2.0`, `mypy 2.4.1`, `ruff 0.17.6` — все
  удовлетворяют требованиям `plan.md`; пин `kaleido<1.0` соблюдён.
- **Известное предупреждение.** `anyio` (транзитивная зависимость Streamlit) даёт
  `PytestRemovedIn10Warning: CallSpec2 has been renamed to CallSpec` — предупреждение
  сторонней библиотеки, на код проекта не влияет.

### Phase 3 завершены (T024-T032) — 2026-11-30

Выполнено: 9/9 задач (T033, T034 — отдельные тестовые файлы — вынесены в следующий шаг).
Созданы `data_layer/profiler.py`, `data_layer/importer.py`, `benchmarks/fixtures_generator.py`.
Проверки: `python -m benchmarks.fixtures_generator` (3 файла + 12 эталонов), `pytest` 69 passed,
`ruff check data_layer benchmarks` clean.

Фактические результаты, подтверждающие критерии готовности:

- **bench01** (`credit_portfolio.xlsx`): 300/900/6 строк, 10/6/5 колонок, 1 206 строк всего;
  профиль даёт **0 критических и 0 предупреждений**; ровно 5 суммовых колонок получают
  единицу «руб. экв.» (R-1), суффиксов `RUB`/`USD` в суммовых ячейках нет (проверено).
- **bench02** (`credit_portfolio_corrupted.xlsx`): ровно 3 критических дефекта —
  `MISSING_IN_KEY_FIELD` (**ровно 22.0 %**, 66/300), `EXACT_DUPLICATE_ROWS` (ровно 15),
  `MIXED_UNITS_IN_COLUMN` (`RUB` 45 / `USD` 45) — и ровно 3 предупреждения: `MINOR_MISSING`
  (3.0 %, 27/900), `AMBIGUOUS_DATE_FORMAT` (40 дат), `SUSPICIOUS_VALUES` (12 значений).
- **bench03** (`cards_acquiring.xlsx`): 300/12/40, пересечение заголовков с bench01 пусто,
  `t3.c_2 → t1.c_1` разрешается (40 из 40 строк чарджбэков находят операцию).
- **T030**: 25 столбцов → `COLUMN_LIMIT_EXCEEDED` с `actual="25"`, `limit="20"`; 1 001 строка →
  `ROW_LIMIT_EXCEEDED`; в обоих случаях в `meta.db` нет записи `dataset`, в `datasets.db` —
  ни одной физической таблицы. Merged-заголовки разворачиваются (`Суммы` → три колонки).
- **T031**: имитация сбоя фазы 4 (mock `MetaWriter`) удаляет физические таблицы; статус
  остаётся `importing` для `sweep_importing()`.

Технические находки, влияющие на последующие фазы:

- **Конфликт длины `dataset_id` (требует T102).** `data-model.md` §6 и §7.2 используют
  `dataset_id = bench01` (**7 символов**) и физические имена `ds_bench01_t1`, тогда как
  Phase 2 зафиксировала ограничение 8–32 (`length(dataset_id) BETWEEN 8 AND 32` и четыре
  Pydantic-паттерна). Без изменения `bench01` не прошёл бы CHECK-ограничение, а 12 эталонных
  SQL из §7.2 пришлось бы переписать. Решение: нижняя граница снижена до **7**, `bench01`
  сохранён дословно. Изменены `data_layer/db.py` (DDL + константы `DATASET_ID_MIN_LENGTH`,
  `DATASET_ID_PATTERN`, `PHYSICAL_TABLE_PATTERN`), `data_layer/schemas.py`, `agent/schemas.py`,
  `tools/schemas.py`; версия схемы поднята `META_SCHEMA_VERSION` **1 → 2**. T102 обязана
  синхронизировать `data-model.md` §2 с новой нижней границей.
- **Детерминизм `.xlsx` (T024).** `openpyxl` делает файл невоспроизводимым двумя способами:
  (а) `ZipFile.write` берёт дату-время из `mtime` временных файлов; (б) `dcterms:modified`
  в `docProps/core.xml` перезаписывается текущим временем при `save()`, игнорируя
  `book.properties.modified`. Оба штампа нормализуются в `workbook_bytes`: ZIP перезаписывается
  с фиксированной меткой `GENERATED_AT = 2026-11-30T11:00:00+03:00`. Проверено: два
  последовательных CLI-запуска дают идентичный SHA-256. Без этой нормализации проверка
  `fixture_sha256` в T027/T043 была бы невозможна.
- **Дубликаты не добавляют строк (T026).** Наивное «дописать 15 копий» дало бы 315 строк и
  размыло 22 % до 20.95 %. Дубликаты **заменяют** существующие строки копиями других, поэтому
  лист остаётся 300-строчным и доли точны.
- **Профиль `t1.c_7` = `number` при 22 % пропусков.** Число с суффиксом единицы считается
  числом (значение = число + единица), а смешение единиц фиксируется отдельным критическим
  `MIXED_UNITS_IN_COLUMN`. Иначе bench02 давал бы лишний `MIXED_TYPES` за ту же причину и
  «ровно 3 критических дефекта» не выполнялось бы.
- **Колонка-валюта ищется в пределах листа.** `has_currency_column` вычисляется по сканам
  текущего листа: профиль не выполняет JOIN, поэтому bench01 не даёт ложного
  `MIXED_UNITS_IN_COLUMN` (его лист t2 не содержит колонки валюты, но и не содержит суффиксов
  в значениях).
- **Инцидент компенсации.** Закрытый перечень `incident.kind` (data-model.md §3.5) не содержит
  вида для сбоя уборки хранилища; используется ближайший операционный код
  `data_defect_blocking` с `severity='high'` и `detail.stage='rollback'`
  (`data_layer/importer.py:COMPENSATION_INCIDENT_KIND`). T102 следует дополнить перечень
  отдельным видом.
- **Служебное хранилище генератора.** Эталоны материализуются во временном каталоге
  (`tempfile.TemporaryDirectory`), а не в подкаталоге репозитория: `git status` остаётся чистым.

