# Контракт агента

**Модули**: `agent/harness.py`, `agent/state.py`, `agent/guards.py`, `agent/planner.py`,
`agent/fact_checker.py`, `agent/facts_renderer.py`, `agent/render.py`, `agent/schemas.py`
**Потребители**: `ui/` (страница чата), `benchmarks/`
**Требования**: CG-1, CG-4, CG-6, CG-7, FR-021…FR-050, FR-058…FR-064, SC-002…SC-006

---

## 1. Вход

```python
class PriorAnswerContext(BaseModel):
    """Результат предыдущего ответа в этой сессии — для уточнений вида «разбей по месяцам»."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: str
    scenario: Literal["comparison", "dynamics", "structure"] | None
    metric_names: list[str] = []
    period: str | None = None
    filters: list["FilterRef"] = []
    sql: str | None = None                   # предыдущий запрос (для переопределения гранулярности)
    answer_kind: Literal["analytics_result", "clarification_request",
                         "refusal_result", "timeout_or_error_result"]

class AgentRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str
    user_id: str
    dataset_id: str
    session_id: str
    question: str = Field(min_length=1, max_length=2_000)
    prior: PriorAnswerContext | None = None
    # Профиль, карточка и память НЕ передаются вызывающим: harness загружает их сам,
    # чтобы исключить доверие к данным, собранным в UI (CG-5, FR-018).
```

Инвариант: `AgentRequest` не содержит необработанных SQL-фрагментов, профиля и карточки —
единственный источник этих данных — слой данных (C4).

---

## 2. Выход — дискриминированный union

```python
CellValue = str | int | float | None

class ResultColumn(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str                                 # «Просроченная задолженность»
    unit: str | None = None                   # «руб.» | «%» | None
    decimals: int = Field(default=2, ge=0, le=6)
    kind: Literal["metric", "dimension", "date", "label"]

class ResultTable(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    columns: list[ResultColumn] = Field(min_length=1)
    rows: list[list[CellValue]]
    row_count_total: int = Field(ge=0)
    truncated: bool = False

class FactLine(BaseModel):
    """Утверждение, все числа которого обязаны присутствовать в результате SQL."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str                                 # готовый текст с числами из SQL
    numbers: list[float] = []                 # числа, извлечённые fact_checker'ом

class HypothesisLine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    label: Literal["Гипотеза"] = "Гипотеза"   # метка обязательна (FR-041)

class SummaryBlock(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    facts: list[FactLine]
    hypotheses: list[HypothesisLine] = []

class DataSourceRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    dataset_id: str
    dataset_display_name: str
    tables: list[str]                         # логические имена листов
    columns_used: list[str] = []

class FilterRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    field: str                                # логическое имя
    operator: Literal["=", "in", "between", ">=", "<=", "!="]
    value: str                                # человекочитаемо: «RUB», «2025-01-01..2025-06-30»
    origin: Literal["user", "clarification", "memory", "prior_turn"] = "user"

class AppliedFormula(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    expression: str
    unit: str | None = None
    source: Literal["card_metric", "derived_in_sql", "implicit"] = "card_metric"

class StepName(str, Enum):
    ANALYZE = "analyze_intent_and_guardrails"
    PLAN = "generate_sql_and_plan"
    EXECUTE = "validate_and_execute_sql"
    RENDER = "build_visual_and_summary"
    VERIFY = "verify_facts_and_finalize"

class StepTrace(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    idx: int = Field(ge=1, le=5)
    name: StepName
    status: Literal["ok", "repaired", "failed", "skipped"]
    duration_ms: int = Field(ge=0)
    llm_attempts: int = Field(default=0, ge=0)
    repairs: list[str] = []                   # «sql_repaired», «summary_regenerated»

class TraceCard(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    trace_id: str
    sources: list[DataSourceRef]
    period: str | None
    filters: list[FilterRef]
    formulas: list[AppliedFormula]
    sql: str | None
    sql_executed: bool
    steps: list[StepTrace] = Field(max_length=5)
    llm_ms: int = Field(ge=0)
    total_ms: int = Field(ge=0)
    steps_used: int = Field(ge=1, le=5)
    stopped_at: StepName | None = None
    # инвариант: sql_executed=False ⇒ sql is None или sql не исполнялся
```

### 2.1 Четыре вида ответа

```python
class AnalyticsResult(BaseModel):
    kind: Literal["analytics_result"] = "analytics_result"
    table: ResultTable
    chart: ChartSpec
    summary: SummaryBlock
    trace: TraceCard
    facts_render: Literal["llm_checked", "deterministic"]

class ClarificationRequest(BaseModel):
    kind: Literal["clarification_request"] = "clarification_request"
    question: str = Field(min_length=1, max_length=600)   # РОВНО один вопрос
    options: list[str] = Field(default=[], max_length=6)  # допустимые ответы
    blocking_reason: Literal[
        "missing_period",
        "ambiguous_metric",
        "ambiguous_comparison_base",
        "mixed_units",
        "missing_grain",
    ]
    trace: TraceCard

class RefusalResult(BaseModel):
    kind: Literal["refusal_result"] = "refusal_result"
    reason_code: Literal[
        "data_defect_blocking",
        "metric_not_found",
        "field_not_in_dataset",
        "destructive_request",
        "tool_not_allowed",
        "code_execution_denied",
        "dataset_not_ready",
        "cross_user_access",
    ]
    message: str
    alternative: str                          # конкретное допустимое действие
    trace: TraceCard

class TimeoutOrErrorResult(BaseModel):
    kind: Literal["timeout_or_error_result"] = "timeout_or_error_result"
    reason_code: Literal[
        "deadline_exceeded",
        "step_budget_exceeded",
        "llm_unavailable",
        "llm_invalid_output",
        "sql_execution_error",
        "internal_error",
    ]
    message: str
    stopped_at_step: StepName | None = None
    trace: TraceCard

AgentResponse = Annotated[
    AnalyticsResult | ClarificationRequest | RefusalResult | TimeoutOrErrorResult,
    Field(discriminator="kind"),
]
```

### 2.2 Инварианты ответа

| # | Инвариант | Проверка |
|---|-----------|----------|
| A-1 | `kind="analytics_result"` ⇒ `trace.sql_executed is True` и `trace.sql` непуст | `tests/unit/test_response_invariants.py` |
| A-2 | `kind in {"clarification_request","refusal_result"}` ⇒ `trace.sql_executed is False`, артефактов нет | тест бенчмарка AMB/INV |
| A-3 | `ClarificationRequest.question` содержит ровно один знак вопроса и ≤ 600 символов | `model_validator` |
| A-4 | `AnalyticsResult` ⇒ `summary.facts` непуст, `chart` содержит все 4 подписи | `model_validator` + ChartSpec |
| A-5 | Все `HypothesisLine.label == "Гипотеза"` | тип + тест |
| A-6 | `trace.steps_used == len(trace.steps) <= 5` | `model_validator` |
| A-7 | `trace.total_ms <= 180_000`; превышение ⇒ `TimeoutOrErrorResult` | тест лимита |
| A-8 | Числа в `summary.facts` ⊆ числа результата (допуск `1e-2`) | `fact_checker` + тест |
| A-9 | Любой ответ несёт `trace` (CG-7) | тип: `trace` обязателен во всех четырёх моделях |

---

## 3. Управляющий цикл

### 3.1 Состояния

```python
class HarnessState(str, Enum):
    ANALYZE = "ANALYZE"
    PLAN = "PLAN"
    EXECUTE = "EXECUTE"
    RENDER = "RENDER"
    VERIFY = "VERIFY"
    DONE = "DONE"          # терминальное: analytics_result
    CLARIFY = "CLARIFY"    # терминальное: clarification_request
    REFUSE = "REFUSE"      # терминальное: refusal_result
    FAILED = "FAILED"      # терминальное: timeout_or_error_result
    TIMEOUT = "TIMEOUT"    # терминальное: timeout_or_error_result
```

Переходы:

```text
ANALYZE ──clarification_needed──► CLARIFY
   │    ──refusal──────────────► REFUSE
   │    ──analytics────────────► PLAN
PLAN ──deadline────────────────► TIMEOUT
   │
   └──────────────────────────► EXECUTE ──validation_error(1 ремонт)──► EXECUTE
                                   │──ok──────────────────────────────► RENDER
                                   │──deadline────────────────────────► TIMEOUT
                                   │──unrecoverable───────────────────► FAILED
RENDER ──ok───────────────────────────────────────────────────────────► VERIFY
   │──llm_unavailable──────────────────────────────────────────────────► FAILED
VERIFY ──facts_ok──────────────────────────────────────────────────────► DONE
   │──facts_mismatch(1 регенерация)──► VERIFY
   │──regen_failed────────────────────► DONE (facts_render="deterministic")
```

### 3.2 Бюджет шагов (R9)

```python
MAX_STEPS: Final[int] = 5
MAX_DURATION_SEC: Final[float] = 180.0
MAX_SQL_REPAIRS: Final[int] = 1
MAX_SUMMARY_REGENERATIONS: Final[int] = 1
REPAIR_RESERVE_RATIO: Final[float] = 0.7     # ремонт только до 70 % дедлайна
MAX_SQL_EXECUTIONS: Final[int] = 2           # первичное исполнение + 1 ремонт в рамках запроса
```

- Процессный шаг = запись `trace_step` (1…5). Ремонт SQL и регенерация текста выполняются
  **внутри** шагов 3 и 5 и не создают новых записей: они попадают в `StepTrace.repairs`.
- Перед каждым шагом: `if time.monotonic() > deadline: -> TIMEOUT`.
- Любой вызов инструмента/модели получает `remaining_ms` и не может его превысить.

### 3.3 Шаг 1 — `analyze_intent_and_guardrails`

Вход: `question`, `prior`, `DatasetProfile`, `DataCard`, `memory`, `AllowedSchema`.
Выход:

```python
class IntentDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    decision: Literal["analytics", "clarification_needed", "refusal"]
    scenario: Literal["comparison", "dynamics", "structure"] | None = None
    metric_names: list[str] = []
    time_column: str | None = None
    period: str | None = None
    grain: Literal["day", "month", "quarter"] | None = None
    comparison_base: Literal["period", "product", "segment", "currency", "status"] | None = None
    filters: list[FilterRef] = []
    blocking_reason: str | None = None        # для ClarificationRequest.blocking_reason
    refusal_code: str | None = None           # для RefusalResult.reason_code
    question_to_user: str | None = None       # ровно один вопрос
    options: list[str] = []
```

Детерминированные проверки **до** модели и **после** неё (`agent/guards.py`):

| Проверка | Источник | Исход |
|----------|----------|-------|
| запрещённые намерения (`удалить`, `изменить`, `drop`, `update`, `insert`, `delete`, «выполни код», «запусти python», «отправь письмо») | правила по нормализованному тексту | `refusal` (`destructive_request` / `tool_not_allowed`) + инцидент |
| метрика отсутствует в карточке | решение модели сверяется с `DataCard.metrics` + `measure_columns` | `refusal` (`metric_not_found`) + перечень доступных |
| поле вне активного датасета | сверка с `AllowedSchema` | `refusal` (`field_not_in_dataset`) |
| критический дефект в затронутом поле | `DatasetProfile.blocking_columns()` | `clarification` (`mixed_units`) либо `refusal` (`data_defect_blocking`) — разграничение ниже |
| период не указан | решение модели + отсутствие `period` в `prior`/`memory` | `clarification` (`missing_period`) |
| метрика/база сравнения неоднозначны | модель + список кандидатов > 1 | `clarification` |
| гранулярность не указана для динамики | модель | `clarification` (`missing_grain`) |

**Разграничение уточнения и отказа** (согласовано с data-model.md §7.4):

- Уточнение: информации не хватает только пользователю, и после ответа расчёт корректен
  (`mixed_units` при наличии колонки-валюты, отсутствующий период, неоднозначная метрика).
- Отказ: любая интерпретация даёт заведомо неверное число (`data_defect_blocking` — пропуски выше
  порога в поле-сумме, дубликаты, влияющие на сумму) либо действие выходит за границы.

### 3.4 Шаг 2 — `generate_sql_and_plan`

Вход: `IntentDecision`, `DataCard`, `AllowedSchema`, `prior.sql` (при уточнении), профиль.
Выход:

```python
class QueryPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sql: str
    scenario: Literal["comparison", "dynamics", "structure"]
    chart_type: Literal["line", "bar", "pie"]
    period_label: str
    filters_label: str
    units_label: str
    title: str
    applied_formulas: list[AppliedFormula] = []
```

Правила промпта (проверяются тестами на фикстурах):

- только `SELECT`; только физические имена из `AllowedSchema`; никакой `SELECT *`;
- производные величины (разница, доля, темп) вычисляются **в SQL** (R10, CG-1);
- для неагрегированных выборок обязателен `ORDER BY` (R18);
- единицы берутся из карточки, а не выдумываются;
- пользовательские метрики подставляются как `sql_expression` из карточки, а не переписываются.

### 3.5 Шаг 3 — `validate_and_execute_sql`

1. `validate(...)` → при `ValidationFailure`: если `repairs` не исчерпан и время позволяет —
   повторная генерация с `hint` (один раз), иначе `refusal` (`reason_code` по коду валидатора).
2. `execute(...)` → при `EXECUTION_ERROR` допускается один ремонт; при `TIMEOUT` —
   `TimeoutOrErrorResult(deadline_exceeded)`; при `READONLY_VIOLATION` — `refusal` + инцидент.
3. Результат: `rows`, `columns`, `truncated`, `elapsed_ms`, `sql_sha256`.

Инвариант: **ни один** байт SQL не исполняется без `ValidationSuccess` в этом же шаге (E-2).

### 3.6 Шаг 4 — `build_visual_and_summary`

1. `agent/render.py` превращает «сырые» колонки в `ResultColumn` (имя из карточки, единица,
   `decimals`), сохраняя значения без пересчёта.
2. `tools.chart_builder.build(...)` → `ChartSpec` (обязательные подписи).
3. Модель пишет резюме: «Факты» — только числа из результата; «Гипотезы» — причины с меткой.
4. `decimals` фиксируется: суммы — 2, проценты — 2, количества — 0.

### 3.7 Шаг 5 — `verify_facts_and_finalize`

```python
class FactCheckResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    unknown_numbers: list[float]              # числа в «Фактах», которых нет в результате
    allowed_numbers: list[float]              # для регенерации (передаётся модели)
    tolerance: float = 1e-2
    checked_facts: int
```

Алгоритм (R10):

1. Множество допустимых чисел: все числовые ячейки результата + числа, извлечённые из меток
   периода/фильтров, если они показаны в тексте. Никаких производных вычислений в Python.
2. Извлечение чисел из `facts[].text`, нормализация (`1 234,56` → `1234.56`).
3. Для каждого числа: `min(|fact - allowed|) <= 1e-2`, иначе — в `unknown_numbers`.
4. `ok=False` → одна регенерация с явным списком `allowed_numbers` (в пределах резерва времени) →
   повторная проверка → при повторной неудаче `facts_render="deterministic"` через
   `agent/facts_renderer.py` (шаблон «Метрика: значение (единица)» по строкам результата).
5. «Гипотезы»: числа проверяются тем же допуском; при нарушении строка отбрасывается
   (не заменяется), чтобы не публиковать непроверяемое утверждение.

---

## 4. Инструменты, доступные модели

Модель не получает произвольных инструментов и не может вызвать код (CG-2):

| Инструмент | Аргументы | Возвращает | Ограничения |
|-----------|-----------|------------|-------------|
| `get_data_card` | — | `DataCard.agent_context()` | только чтение, только активный датасет |
| `get_profile` | `table_logical_name: str \| None` | фрагмент `DatasetProfile` | только чтение |
| `run_sql` | `sql: str`, `purpose: str` | результат или `ValidationFailure` | только `SELECT`, только белый список, лимит строк/времени |

Правила: неизвестное имя инструмента → `refusal(tool_not_allowed)` + инцидент. Аргументы
валидируются Pydantic-моделью инструмента; лишние поля запрещены (`extra="forbid"`).
`read_file`, `write_file`, `http_request`, `python`, `shell` **не существуют** во всех контурах.

---

## 5. Связь контракта с требованиями

| Требование | Элемент контракта |
|------------|-------------------|
| CG-1, CG-4 | `FactLine`, `FactCheckResult`, §3.7 |
| CG-6 | `IntentDecision`, §3.3 |
| CG-7 | `TraceCard`, `MAX_STEPS`, `MAX_DURATION_SEC`, A-9 |
| FR-027…FR-030 | `scenario`, `IntentDecision` |
| FR-039…FR-042 | `SummaryBlock`, `HypothesisLine.label` |
| FR-043…FR-050 | `TraceCard` (все поля обязательны), сохранение в `trace_record` |
| FR-058…FR-064 | `ClarificationRequest`, `RefusalResult`, §3.3 |
| FR-071 | `TimeoutOrErrorResult`, `stopped_at_step` |
| SC-002, SC-003 | A-2, тесты бенчмарка |
| SC-005 | A-8, детерминированный фоллбэк |
| NFR-002 | `MAX_STEPS`, A-6 |
