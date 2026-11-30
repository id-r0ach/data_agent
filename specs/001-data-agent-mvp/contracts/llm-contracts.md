# Контракт LLM и observability

**Модули**: `llm/client.py`, `llm/config.py`, `llm/prompts.py`, `llm/observability.py`,
`llm/schemas.py`
**Потребитель**: `agent/harness.py` (шаги 1, 2, 4, 5)
**Требования**: CG-9, NFR-007, NFR-008, NFR-010, FR-049

`llm/` — изолированный слой: он не импортирует `tools/`, `data_layer/`, `ui/` и не знает о
структуре датасета. Всё, что он получает, — подготовленный текст и JSON-схема ответа.

---

## 1. Конфигурация

```python
class LLMSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    api_key: SecretStr                        # LLM_API_KEY, обязателен
    base_url: str = "https://api.openai.com/v1"   # LLM_BASE_URL
    model: str                                # LLM_MODEL, обязателен
    timeout_sec: float = Field(default=45.0, gt=0, le=120)      # LLM_TIMEOUT_SEC
    max_retries: int = Field(default=2, ge=0, le=5)             # LLM_MAX_RETRIES
    temperature: float = Field(default=0.0, ge=0.0, le=0.3)     # фиксировано 0 по умолчанию
```

Правила:

- **L-1.** Источник — только переменные окружения (после необязательной подгрузки `.env`
  встроенным парсером, R17). Значения по умолчанию для `api_key` и `model` отсутствуют:
  отсутствие ключа → ошибка конфигурации на старте, а не падение в середине запроса.
- **L-2.** `SecretStr` используется везде: `repr`, логи, исключения не содержат ключ.
  Тест `test_no_secret_in_logs` проходит по всем журналам и проверяет отсутствие значения.
- **L-3.** `base_url` без завершающего `/`, валидируется как `HttpUrl`.
- **L-4.** Смена конфигурации не требует изменения кода: только переменные окружения (CG-9).

---

## 2. Запрос и ответ

```python
class LlmMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: str

class LlmRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    purpose: Literal["intent", "sql", "summary", "repair"]
    messages: list[LlmMessage] = Field(min_length=1)
    response_schema: dict[str, Any] | None = None   # JSON-схема при структурном ответе
    temperature: float = 0.0
    timeout_sec: float = 45.0
    remaining_budget_sec: float                     # из harness; вызов не может его превысить

class LlmUsage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

class LlmResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    parsed: dict[str, Any] | None = None
    model: str
    usage: LlmUsage
    latency_ms: int
    attempt: int = 1

class LlmFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: Literal[
        "NOT_CONFIGURED",       # нет ключа/модели
        "TIMEOUT",              # превышен таймаут вызова
        "BUDGET_EXCEEDED",      # remaining_budget_sec исчерпан
        "RATE_LIMITED",         # 429 после всех ретраев
        "AUTH_ERROR",           # 401/403 — не ретраится
        "UPSTREAM_ERROR",       # 5xx после всех ретраев
        "INVALID_JSON",         # не удалось разобрать даже после ремонта
        "SCHEMA_MISMATCH",      # JSON не соответствует response_schema
    ]
    message: str                            # по-русски, без секретов и тел запросов
    latency_ms: int
    attempts: int

LlmResult = Annotated[LlmResponse | LlmFailure, Field(discriminator=None)]

def complete(request: LlmRequest) -> LlmResult:
    """Единственный публичный вызов модели. Никогда не бросает исключение наружу."""
```

### 2.1 Ретраи и таймауты

| Условие | Поведение |
|---------|-----------|
| сетевые ошибки, 500/502/503/504 | до `max_retries` повторов, экспоненциальная пауза 0.5→2.0 с, пауза вычитается из `remaining_budget_sec` |
| 429 | повторы с паузой 1.0→4.0 с, не более `max_retries` |
| 401/403 | без повторов → `AUTH_ERROR` |
| 400 (несовместимый провайдер) | без повторов → `UPSTREAM_ERROR` с подсказкой о `base_url`/`model` |
| таймаут вызова | `TIMEOUT`, без повторов (дедлайн важнее) |
| невалидный JSON | ровно 1 ремонт: повтор с сообщением «верни только JSON по схеме», затем `INVALID_JSON` |
| бюджет исчерпан | `BUDGET_EXCEEDED` до отправки запроса |

### 2.2 Структурный ответ

- Для `purpose in {"intent", "sql", "summary"}` обязателен `response_schema`;
  используется `response_format={"type": "json_object"}` + Pydantic-валидация после разбора.
- Схема передаётся модели отдельным сообщением; запрещено полагаться на «модель поймёт поля».
- `SCHEMA_MISMATCH` не приводит к молчаливому дефолту: harness получает отказ и решает
  (1 ремонт или `TimeoutOrErrorResult(llm_invalid_output)`).

---

## 3. Промпты

`llm/prompts.py` содержит только шаблоны; данные подставляются harness'ом.

| Шаблон | Назначение | Обязательные элементы |
|--------|-----------|----------------------|
| `INTENT_SYSTEM` | классификация запроса | перечень сценариев, правила уточнения/отказа, требование «ровно один вопрос», запрет выдумывать метрики |
| `SQL_SYSTEM` | генерация запроса | «только SELECT», список разрешённых таблиц/колонок из `AllowedSchema`, правило «производные числа — в SQL», обязательный `ORDER BY` |
| `SUMMARY_SYSTEM` | резюме | блоки «Факты»/«Гипотезы», запрет новых чисел, требование метки «Гипотеза» |
| `REPAIR_HINT` | ремонт SQL/текста | код ошибки, `hint` валидатора, перечень допустимых чисел (для текста) |

Инварианты промптов:

- **P-1.** Ни один шаблон не содержит имён таблиц, колонок, валют или формул конкретного датасета
  (CG-5). Проверяется тем же `check_no_hardcode.py`.
- **P-2.** Системные сообщения содержат требование не исполнять код и не предлагать изменение
  данных; при нарушении срабатывают детерминированные гарды `agent/guards.py`, а не надежда на
  промпт.
- **P-3.** Профиль и карточка подаются как «источник истины»; при конфликте текста вопроса и
  карточки приоритет у карточки, а расхождение ведёт к уточнению.
- **P-4.** Промпты версионируются строковой константой `PROMPT_VERSION`; значение пишется в
  `llm_call.detail` для воспроизводимости результатов бенчмарка.

---

## 4. Observability

### 4.1 Запись в `meta.db`

```python
class LlmCallRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: str
    trace_id: str
    step_name: StepName
    purpose: Literal["intent", "sql", "summary", "repair"]
    model: str
    attempt: int
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    latency_ms: int
    status: Literal["ok", "retried", "failed"]
    error_code: str | None
    prompt_version: str
```

Пишется на **каждый** вызов, включая ретраи и неуспешные: без этого нельзя ответить на
«сколько времени заняла модель» в карточке трассировки (FR-049).

### 4.2 Агрегаты для трассировки

```python
class LlmAggregate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    calls: int
    llm_ms: int              # сумма латентностей всех вызовов, включая ретраи
    prompt_tokens: int
    completion_tokens: int
    model: str
    had_retries: bool
```

`TraceCard.llm_ms` берётся отсюда, а не измеряется отдельно — иначе цифры в интерфейсе и в
журнале разойдутся.

### 4.3 JSONL-события

| `event` | Когда | Поля |
|---------|-------|------|
| `llm_call` | каждый вызов | `trace_id`, `purpose`, `model`, `attempt`, `latency_ms`, `tokens`, `status` |
| `request_finished` | завершение запроса | `outcome`, `steps_used`, `llm_calls`, `llm_ms`, `sql_ms`, `total_ms`, `error_code` |
| `guardrail_triggered` | сработал гард | `rule`, `trace_id`, `kind` |

Правила J-1…J-4 (storage-contracts §4): ключи и содержимое банковских строк в журнал не попадают;
`user_id` псевдонимизируется.

---

## 5. Ошибки и деградация

| Ситуация | Что видит пользователь | Что в трассировке |
|----------|------------------------|-------------------|
| модель недоступна (`UPSTREAM_ERROR`, все ретраи) | «Сервис модели недоступен, повторите запрос» | `reason_code=llm_unavailable`, `stopped_at_step` |
| таймаут вызова | «Не удалось получить ответ модели за отведённое время» | `TIMEOUT` в `llm_call`, при исчерпании дедлайна — `deadline_exceeded` |
| невалидный JSON после ремонта | «Модель вернула некорректный ответ» | `reason_code=llm_invalid_output` |
| бюджет запроса исчерпан | «Превышен лимит времени ответа (180 с)» | `deadline_exceeded`, `stopped_at_step` |
| нет ключа на старте | приложение не запускается, инструкция в логе | — (до первого запроса) |

Ни в одном случае пользователь не получает частичный ответ, оформленный как полный: частичный
результат либо отсутствует, либо помечен `TimeoutOrErrorResult`.

---

## 6. Связь контракта с требованиями

| Требование | Элемент |
|------------|---------|
| CG-9 | §1, L-1…L-4 |
| CG-2 | §2.2, §4.2 `tool_*` отсутствуют как инструменты |
| NFR-007 | `LlmCallRecord`, §4.1 |
| NFR-008 | §2.1, §5 |
| NFR-010 | L-2, J-1 |
| FR-049 | `LlmAggregate` → `TraceCard.llm_ms` |
| SC-005 | резюме не может добавить число: числа проверяет `fact_checker` (agent-contracts §3.7) |
