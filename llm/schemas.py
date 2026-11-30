"""Контракты LLM: конфигурация, запрос, ответ, журнал вызовов.

Источник: ``contracts/llm-contracts.md`` §1, §2, §4 и ``data-model.md`` §3.5.

Слой ``llm/`` изолирован: он не импортирует ``tools``, ``data_layer``, ``ui`` и не знает
о структуре датасета — только о подготовленном тексте и JSON-схеме ответа.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

#: Назначение вызова. Определяет, требуется ли структурный ответ.
LlmPurpose = Literal["intent", "sql", "summary", "repair"]

#: Коды неуспешных обращений к модели (llm-contracts §2).
LlmFailureCode = Literal[
    "NOT_CONFIGURED",
    "TIMEOUT",
    "BUDGET_EXCEEDED",
    "RATE_LIMITED",
    "AUTH_ERROR",
    "UPSTREAM_ERROR",
    "INVALID_JSON",
    "SCHEMA_MISMATCH",
]

#: Шаги цикла агента, к которым привязываются вызовы модели.
StepName = Literal[
    "analyze_intent_and_guardrails",
    "generate_sql_and_plan",
    "validate_and_execute_sql",
    "build_visual_and_summary",
    "verify_facts_and_finalize",
]


class LLMSettings(BaseModel):
    """Настройки подключения к OpenAI-совместимому эндпоинту.

    Значения по умолчанию для ``api_key`` и ``model`` отсутствуют намеренно: отсутствие
    ключа обязано быть ошибкой конфигурации на старте, а не падением в середине запроса
    (llm-contracts §1, L-1). ``api_key`` обёрнут в :class:`SecretStr`, поэтому не попадает
    в ``repr``, ``str`` и логи (L-2, NFR-010).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    api_key: SecretStr
    base_url: str = Field(default="https://api.openai.com/v1", min_length=1)
    model: str = Field(min_length=1)
    timeout_sec: float = Field(default=45.0, gt=0, le=120)
    max_retries: int = Field(default=2, ge=0, le=5)
    temperature: float = Field(default=0.0, ge=0.0, le=0.3)

    @model_validator(mode="after")
    def _base_url_is_sane(self) -> Self:
        # ``base_url`` подставляется в HTTP-клиент, поэтому завершающий слэш убирается
        # здесь, чтобы не появлялись двойные слэши в путях.
        if self.base_url != self.base_url.rstrip("/"):
            object.__setattr__(self, "base_url", self.base_url.rstrip("/"))
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError("LLM_BASE_URL обязан начинаться с http:// или https://")
        return self


class LlmMessage(BaseModel):
    """Сообщение в формате чата."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)


class LlmRequest(BaseModel):
    """Запрос к модели.

    ``remaining_budget_sec`` приходит из harness и ограничивает вызов сверху: модель
    не может израсходовать время, зарезервированное на верификацию фактов
    (research.md R9, llm-contracts §2.1).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    purpose: LlmPurpose
    messages: list[LlmMessage] = Field(min_length=1)
    response_schema: dict[str, Any] | None = None
    temperature: float = Field(default=0.0, ge=0.0, le=0.3)
    timeout_sec: float = Field(default=45.0, gt=0, le=120)
    remaining_budget_sec: float = Field(default=180.0, gt=0)


class LlmUsage(BaseModel):
    """Расход токенов, как его вернул провайдер (может отсутствовать)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)


class LlmResponse(BaseModel):
    """Успешный ответ модели."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    parsed: dict[str, Any] | None = None
    model: str
    usage: LlmUsage = Field(default_factory=LlmUsage)
    latency_ms: int = Field(ge=0)
    attempt: int = Field(default=1, ge=1)


class LlmFailure(BaseModel):
    """Неуспешное обращение к модели.

    Возвращается как значение, а не как исключение: harness обязан различать
    «модель недоступна» и «ошибка в нашем коде» (llm-contracts §5).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: LlmFailureCode
    message: str
    latency_ms: int = Field(default=0, ge=0)
    attempts: int = Field(default=1, ge=1)


#: Результат вызова: успех или типизированная неудача.
LlmResult = Annotated[LlmResponse | LlmFailure, Field(discriminator=None)]


class LlmCallRecord(BaseModel):
    """Запись журнала observability. Соответствует ``llm_call`` (data-model.md §3.5).

    Пишется на каждый вызов, включая ретраи и неуспешные: без этого нельзя ответить на
    вопрос «сколько времени заняла модель» в карточке трассировки (FR-049).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    call_id: str
    trace_id: str
    step_name: StepName
    purpose: LlmPurpose
    model: str
    attempt: int = Field(default=1, ge=1)
    prompt_tokens: int | None = Field(default=None, ge=0)
    completion_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    latency_ms: int = Field(ge=0)
    status: Literal["ok", "retried", "failed"]
    error_code: str | None = None
    prompt_version: str

    @model_validator(mode="after")
    def _status_matches_error(self) -> Self:
        if self.status == "failed" and self.error_code is None:
            raise ValueError("неуспешный вызов обязан нести код ошибки")
        if self.status == "ok" and self.error_code is not None:
            raise ValueError("успешный вызов не может нести код ошибки")
        return self


class LlmAggregate(BaseModel):
    """Агрегат вызовов модели для карточки трассировки (llm-contracts §4.2).

    ``llm_ms`` считается как сумма латентностей всех вызовов, включая ретраи: иначе
    цифры в интерфейсе и в журнале разойдутся.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    calls: int = Field(ge=0)
    llm_ms: int = Field(ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    model: str = ""
    had_retries: bool = False

    @classmethod
    def from_records(cls, records: list[LlmCallRecord], model: str = "") -> LlmAggregate:
        """Собирает агрегат из записей журнала."""
        return cls(
            calls=len(records),
            llm_ms=sum(record.latency_ms for record in records),
            prompt_tokens=sum(record.prompt_tokens or 0 for record in records),
            completion_tokens=sum(record.completion_tokens or 0 for record in records),
            model=model or (records[-1].model if records else ""),
            had_retries=any(record.attempt > 1 for record in records),
        )
