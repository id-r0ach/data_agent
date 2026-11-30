"""Конфигурация LLM из переменных окружения с необязательной подгрузкой ``.env``.

Источник: ``contracts/llm-contracts.md`` §1, research.md R17.

Ключевое решение: ``python-dotenv`` не используется. Конституция (принцип I) задаёт
закрытый список зависимостей, и ради разбора ``KEY=VALUE`` расширять его не следует —
парсер занимает несколько десятков строк и полностью покрыт тестами.

Приоритет значений: переменная в ``os.environ`` всегда важнее значения из ``.env``.
Это позволяет переопределять конфигурацию на уровне процесса и в CI, не редактируя файл.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from llm.schemas import LLMSettings

#: Имя файла с локальной конфигурацией.
ENV_FILENAME: Final[str] = ".env"

#: Имена поддерживаемых переменных окружения (llm-contracts §1).
ENV_API_KEY: Final[str] = "LLM_API_KEY"
ENV_BASE_URL: Final[str] = "LLM_BASE_URL"
ENV_MODEL: Final[str] = "LLM_MODEL"
ENV_TIMEOUT_SEC: Final[str] = "LLM_TIMEOUT_SEC"
ENV_MAX_RETRIES: Final[str] = "LLM_MAX_RETRIES"

#: Значение по умолчанию для ``LLM_BASE_URL``.
DEFAULT_BASE_URL: Final[str] = "https://api.openai.com/v1"


class LLMConfigError(RuntimeError):
    """Конфигурация LLM отсутствует или некорректна.

    Возбуждается на старте приложения, а не в середине запроса: пользователь должен
    увидеть понятную инструкцию, а не сбой при первом вопросе (llm-contracts §1, L-1).
    """


def parse_env_file(text: str) -> dict[str, str]:
    """Разбирает содержимое ``.env`` в отображение «имя → значение».

    Поддерживается формат ``KEY=VALUE``:

    * пустые строки и строки, начинающиеся с ``#``, игнорируются;
    * префикс ``export`` допускается (совместимость с shell-синтаксисом);
    * обрамляющие кавычки (одинарные или двойные) снимаются, содержимое при этом
      сохраняется дословно — внутри кавычек значение не проходит дополнительную
      обработку, поэтому ``#`` в пароле не считается комментарием;
    * комментарий после значения без кавычек отсекается: ``KEY=value # note``;
    * пробелы вокруг имени и значения незначащи;
    * последняя запись с тем же именем побеждает.
    """
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            # Строка без '=' не является присваиванием; молча пропускается, чтобы
            # случайная заметка в файле не роняла запуск.
            continue
        name, _, raw_value = line.partition("=")
        name = name.strip()
        if not name:
            continue
        value = _strip_value(raw_value)
        result[name] = value
    return result


def _strip_value(raw_value: str) -> str:
    """Снимает кавычки и отсекает комментарий у значения без кавычек."""
    value = raw_value.strip()
    if not value:
        return ""
    if value[0] in {'"', "'"}:
        quote = value[0]
        closing = value.find(quote, 1)
        if closing == -1:
            # Незакрытая кавычка: значение берётся как есть без первой кавычки,
            # чтобы не потерять данные и не упасть на опечатке в файле.
            return value[1:]
        return value[1:closing]
    # Значение без кавычек: комментарий начинается с ' #' (пробел перед решёткой).
    comment_at = value.find(" #")
    if comment_at != -1:
        value = value[:comment_at]
    return value.strip()


def load_env_file(path: Path, *, override: bool = False) -> dict[str, str]:
    """Читает ``.env`` и (при ``override=False``) не перетирает ``os.environ``.

    Возвращает только те пары, которые фактически попали в ``os.environ``.

    Raises:
        LLMConfigError: файл существует, но не читается (права, каталог вместо файла).
    """
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LLMConfigError(f"не удалось прочитать файл {path}: {exc}") from exc

    applied: dict[str, str] = {}
    for name, value in parse_env_file(text).items():
        if not override and name in os.environ:
            # Приоритет у существующей переменной окружения (llm-contracts §1).
            continue
        os.environ[name] = value
        applied[name] = value
    return applied


def _get_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise LLMConfigError(f"{name} должен быть числом, получено {raw!r}") from exc


def _get_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise LLMConfigError(f"{name} должен быть целым числом, получено {raw!r}") from exc


def load_settings(
    *,
    env_file: Path | None = None,
    require_key: bool = True,
    override_env: bool = False,
) -> LLMSettings:
    """Собирает :class:`LLMSettings` из окружения (и ``.env``, если он есть).

    Args:
        env_file: путь к ``.env``; по умолчанию — файл в корне проекта.
        require_key: требовать ли ``LLM_API_KEY`` и ``LLM_MODEL``. ``False`` полезен
            в тестах и в командах, которые не обращаются к модели (например, импорт).
        override_env: разрешить ``.env`` перетирать существующие переменные окружения.

    Raises:
        LLMConfigError: обязательные значения отсутствуют или имеют неверный формат.
    """
    target = env_file if env_file is not None else default_env_path()
    load_env_file(target, override=override_env)

    api_key = os.environ.get(ENV_API_KEY, "").strip()
    model = os.environ.get(ENV_MODEL, "").strip()

    if require_key:
        missing = [name for name, value in ((ENV_API_KEY, api_key), (ENV_MODEL, model)) if not value]
        if missing:
            names = " и ".join(missing)
            raise LLMConfigError(
                f"не задано обязательное значение {names}. "
                f"Скопируйте .env.example в .env и заполните {names} "
                "(файл .env не попадает в репозиторий), либо задайте переменные окружения."
            )

    base_url = os.environ.get(ENV_BASE_URL, "").strip() or DEFAULT_BASE_URL

    try:
        return LLMSettings(
            api_key=SecretStr(api_key),
            base_url=base_url,
            model=model,
            timeout_sec=_get_float(ENV_TIMEOUT_SEC, 45.0),
            max_retries=_get_int(ENV_MAX_RETRIES, 2),
        )
    except ValidationError as exc:
        raise LLMConfigError(f"некорректная конфигурация LLM: {exc}") from exc


def default_env_path() -> Path:
    """Путь к ``.env`` в корне проекта (рядом с ``pyproject.toml``)."""
    return Path(__file__).resolve().parent.parent / ENV_FILENAME


class LLMConfigSummary(BaseModel):
    """Безопасная сводка конфигурации для интерфейса и журнала.

    Содержит только те поля, которые можно показывать: ключ представлен признаком
    наличия и длиной, но не значением (NFR-010).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    configured: bool
    model: str
    base_url: str
    timeout_sec: float
    max_retries: int = Field(ge=0)
    api_key_length: int = Field(ge=0)


def describe_settings(settings: LLMSettings) -> LLMConfigSummary:
    """Сводка конфигурации без раскрытия секрета."""
    key = settings.api_key.get_secret_value()
    return LLMConfigSummary(
        configured=bool(key),
        model=settings.model,
        base_url=settings.base_url,
        timeout_sec=settings.timeout_sec,
        max_retries=settings.max_retries,
        api_key_length=len(key),
    )
