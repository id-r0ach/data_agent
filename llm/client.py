"""OpenAI-совместимый клиент LLM с таймаутами, ретраями и ремонтом JSON.

Источники: ``specs/001-data-agent-mvp/contracts/llm-contracts.md`` §2,
``specs/001-data-agent-mvp/tasks.md`` T056–T057.

Гарантии:

* ``complete(request)`` никогда не бросает исключения наружу — возвращает
  строго ``LlmResponse | LlmFailure``.
* ``temperature=0`` и ``response_format={"type": "json_object"}`` при наличии
  ``response_schema``.
* Ретраи только на сетевые сбои, 5xx и 429; 401/403 (``AUTH_ERROR``) и таймаут
  (``TIMEOUT``) не ретраятся; при ``remaining_budget_sec <= 0.5`` возвращается
  ``BUDGET_EXCEEDED`` до отправки.
* При невалидном JSON выполняется один запрос на ремонт формата.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Protocol

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    OpenAI,
    PermissionDeniedError,
    RateLimitError,
)

from llm.schemas import (
    LlmFailure,
    LlmMessage,
    LlmRequest,
    LlmResponse,
    LlmResult,
    LLMSettings,
    LlmUsage,
)

_MIN_BUDGET_SEC = 0.5
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


class LlmClientProtocol(Protocol):
    """Протокол LLM-клиента для подмены в тестах без сети."""

    def complete(self, request: LlmRequest) -> LlmResult: ...


class LlmClient:
    """Адаптер над официальным ``openai.OpenAI`` SDK."""

    def __init__(
        self,
        settings: LLMSettings,
        *,
        sdk_client: Any | None = None,
    ) -> None:
        self._settings = settings
        self._client = (
            sdk_client
            if sdk_client is not None
            else OpenAI(
                api_key=settings.api_key.get_secret_value(),
                base_url=settings.base_url,
                timeout=settings.timeout_sec,
                max_retries=0,
            )
        )

    @property
    def model_name(self) -> str:
        return self._settings.model

    def complete(self, request: LlmRequest) -> LlmResult:
        """Выполняет запрос к модели с ретраями и одним ремонтом JSON."""
        started = time.perf_counter()

        def _elapsed_ms() -> int:
            return max(0, int((time.perf_counter() - started) * 1000))

        if not self._settings.api_key.get_secret_value() or not self._settings.model:
            return LlmFailure(
                code="NOT_CONFIGURED",
                message="LLM_API_KEY или LLM_MODEL не настроены",
                latency_ms=_elapsed_ms(),
            )

        if request.remaining_budget_sec <= _MIN_BUDGET_SEC:
            return LlmFailure(
                code="BUDGET_EXCEEDED",
                message="исчерпан бюджет времени запроса до вызова модели",
                latency_ms=_elapsed_ms(),
            )

        effective_timeout = min(
            request.timeout_sec,
            self._settings.timeout_sec,
            max(0.5, request.remaining_budget_sec - 0.1),
        )
        max_attempts = 1 + self._settings.max_retries
        messages_payload = [{"role": m.role, "content": m.content} for m in request.messages]

        kwargs: dict[str, Any] = {
            "model": self._settings.model,
            "messages": messages_payload,
            "temperature": request.temperature,
            "timeout": effective_timeout,
        }
        if request.response_schema is not None:
            kwargs["response_format"] = {"type": "json_object"}

        last_failure: LlmFailure | None = None
        for attempt in range(1, max_attempts + 1):
            try:
                raw_resp = self._client.chat.completions.create(**kwargs)
            except (AuthenticationError, PermissionDeniedError) as exc:
                return LlmFailure(
                    code="AUTH_ERROR",
                    message=f"ошибка авторизации LLM: {type(exc).__name__}",
                    latency_ms=_elapsed_ms(),
                    attempts=attempt,
                )
            except APITimeoutError:
                return LlmFailure(
                    code="TIMEOUT",
                    message=f"таймаут вызова LLM ({effective_timeout:.1f} с)",
                    latency_ms=_elapsed_ms(),
                    attempts=attempt,
                )
            except RateLimitError as exc:
                last_failure = LlmFailure(
                    code="RATE_LIMITED",
                    message=f"превышен лимит запросов LLM: {exc}",
                    latency_ms=_elapsed_ms(),
                    attempts=attempt,
                )
                if attempt < max_attempts:
                    time.sleep(min(1.5 * attempt, 3.0))
                    continue
                return last_failure
            except APIConnectionError as exc:
                last_failure = LlmFailure(
                    code="UPSTREAM_ERROR",
                    message=f"сетевая ошибка при обращении к LLM: {type(exc).__name__}",
                    latency_ms=_elapsed_ms(),
                    attempts=attempt,
                )
                if attempt < max_attempts:
                    time.sleep(min(0.5 * attempt, 2.0))
                    continue
                return last_failure
            except APIStatusError as exc:
                status_code = getattr(exc, "status_code", 500)
                if status_code in (401, 403):
                    return LlmFailure(
                        code="AUTH_ERROR",
                        message=f"отказ доступа LLM (HTTP {status_code})",
                        latency_ms=_elapsed_ms(),
                        attempts=attempt,
                    )
                code = "RATE_LIMITED" if status_code == 429 else "UPSTREAM_ERROR"
                last_failure = LlmFailure(
                    code=code,  # type: ignore[arg-type]
                    message=f"ошибка провайдера LLM (HTTP {status_code})",
                    latency_ms=_elapsed_ms(),
                    attempts=attempt,
                )
                if (status_code >= 500 or status_code == 429) and attempt < max_attempts:
                    time.sleep(min(0.5 * attempt, 2.0))
                    continue
                return last_failure
            except Exception as exc:
                return LlmFailure(
                    code="UPSTREAM_ERROR",
                    message=f"непредвиденная ошибка клиента LLM: {type(exc).__name__}",
                    latency_ms=_elapsed_ms(),
                    attempts=attempt,
                )

            text = _extract_text(raw_resp)
            usage = _extract_usage(raw_resp)

            if request.response_schema is None:
                return LlmResponse(
                    text=text,
                    parsed=None,
                    model=str(getattr(raw_resp, "model", None) or self._settings.model),
                    usage=usage,
                    latency_ms=_elapsed_ms(),
                    attempt=attempt,
                )

            parsed = _try_parse_json(text)
            if parsed is not None:
                return LlmResponse(
                    text=text,
                    parsed=parsed,
                    model=str(getattr(raw_resp, "model", None) or self._settings.model),
                    usage=usage,
                    latency_ms=_elapsed_ms(),
                    attempt=attempt,
                )

            # Один ремонт невалидного JSON (T057).
            repaired = self._repair_json(
                original_messages=request.messages,
                broken_text=text,
                effective_timeout=effective_timeout,
                elapsed_fn=_elapsed_ms,
                attempt=attempt,
            )
            return repaired

        return last_failure or LlmFailure(
            code="UPSTREAM_ERROR",
            message="не удалось получить ответ от LLM",
            latency_ms=_elapsed_ms(),
            attempts=max_attempts,
        )

    def _repair_json(
        self,
        *,
        original_messages: list[LlmMessage],
        broken_text: str,
        effective_timeout: float,
        elapsed_fn: Any,
        attempt: int,
    ) -> LlmResult:
        repair_messages = [
            {"role": m.role, "content": m.content} for m in original_messages
        ] + [
            {"role": "assistant", "content": broken_text or "{}"},
            {
                "role": "user",
                "content": (
                    "Твой предыдущий ответ не является валидным JSON-объектом. "
                    "Верни ТОЛЬКО валидный JSON-объект без пояснений и markdown-обёрток."
                ),
            },
        ]
        try:
            raw_resp = self._client.chat.completions.create(
                model=self._settings.model,
                messages=repair_messages,
                temperature=0.0,
                response_format={"type": "json_object"},
                timeout=effective_timeout,
            )
        except Exception as exc:
            return LlmFailure(
                code="INVALID_JSON",
                message=f"ремонт JSON не удался: {type(exc).__name__}",
                latency_ms=elapsed_fn(),
                attempts=attempt,
            )

        text = _extract_text(raw_resp)
        parsed = _try_parse_json(text)
        if parsed is None:
            return LlmFailure(
                code="INVALID_JSON",
                message="модель вернула невалидный JSON даже после ремонта",
                latency_ms=elapsed_fn(),
                attempts=attempt,
            )
        return LlmResponse(
            text=text,
            parsed=parsed,
            model=str(getattr(raw_resp, "model", None) or self._settings.model),
            usage=_extract_usage(raw_resp),
            latency_ms=elapsed_fn(),
            attempt=attempt + 1,
        )


def _extract_text(raw_resp: Any) -> str:
    choices = getattr(raw_resp, "choices", None) or []
    if not choices:
        return ""
    message = getattr(choices[0], "message", None)
    return str(getattr(message, "content", "") or "")


def _extract_usage(raw_resp: Any) -> LlmUsage:
    usage = getattr(raw_resp, "usage", None)
    if usage is None:
        return LlmUsage()
    return LlmUsage(
        prompt_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
        completion_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
        total_tokens=int(getattr(usage, "total_tokens", 0) or 0),
    )


def _try_parse_json(text: str) -> dict[str, Any] | None:
    candidate = text.strip()
    if not candidate:
        return None
    try:
        loaded = json.loads(candidate)
        return loaded if isinstance(loaded, dict) else None
    except json.JSONDecodeError:
        match = _JSON_FENCE_RE.search(candidate)
        if match:
            try:
                loaded = json.loads(match.group(1))
                return loaded if isinstance(loaded, dict) else None
            except json.JSONDecodeError:
                return None
        return None


__all__ = ["LlmClient", "LlmClientProtocol"]
