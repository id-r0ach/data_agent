"""Журналирование вызовов LLM в ``meta.db`` (``llm_call``) и JSONL-лог.

Источники: ``specs/001-data-agent-mvp/contracts/llm-contracts.md`` §4,
``specs/001-data-agent-mvp/contracts/storage-contracts.md`` §4, tasks T059.

Изоляция слоёв: модуль ``llm/`` не импортирует ``data_layer/`` и ``tools/``.
Для записи в ``meta.db`` принимаются пути ``meta_db_path`` и ``logs_dir``.
Секреты (``LLM_API_KEY``), тексты SQL и сырые строки данных в JSONL не пишутся.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from llm.schemas import LlmAggregate, LlmCallRecord


def pseudonymize_user_id(user_id: str) -> str:
    """Псевдонимизация ``user_id`` для внешнего JSONL-журнала (storage-contracts J-2)."""
    digest = hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:12]
    return f"u_{digest}"


class LlmObservability:
    """Синхронная запись ``llm_call`` в ``meta.db`` и best-effort JSONL-лог."""

    def __init__(self, *, meta_db_path: Path, logs_dir: Path) -> None:
        self._meta_db_path = Path(meta_db_path)
        self._logs_dir = Path(logs_dir)
        self._consecutive_log_failures = 0

    @property
    def consecutive_log_failures(self) -> int:
        return self._consecutive_log_failures

    def record_llm_call(self, record: LlmCallRecord) -> None:
        """Записывает вызов модели в таблицу ``llm_call`` и в JSONL-журнал."""
        conn = sqlite3.connect(str(self._meta_db_path))
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute(
                "INSERT INTO llm_call "
                "(call_id, trace_id, step_name, model, attempt, "
                " prompt_tokens, completion_tokens, total_tokens, "
                " latency_ms, status, error_code) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.call_id,
                    record.trace_id,
                    record.step_name,
                    record.model,
                    record.attempt,
                    record.prompt_tokens,
                    record.completion_tokens,
                    record.total_tokens,
                    record.latency_ms,
                    record.status,
                    record.error_code,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        self.write_jsonl(
            {
                "ts": datetime.now(UTC).isoformat(),
                "event": "llm_call",
                "trace_id": record.trace_id,
                "step_name": record.step_name,
                "purpose": record.purpose,
                "model": record.model,
                "attempt": record.attempt,
                "latency_ms": record.latency_ms,
                "status": record.status,
                "error_code": record.error_code,
                "prompt_version": record.prompt_version,
            }
        )

    def log_request_finished(
        self,
        *,
        trace_id: str,
        user_id: str,
        dataset_id: str,
        session_id: str,
        outcome: str,
        steps_used: int,
        aggregate: LlmAggregate,
        sql_ms: int,
        total_ms: int,
        rows_returned: int,
        sql_executed: bool,
        sql_sha256: str | None = None,
        error_code: str | None = None,
    ) -> None:
        """Фиксирует завершение запроса в JSONL без ключей и содержимого данных."""
        self.write_jsonl(
            {
                "ts": datetime.now(UTC).isoformat(),
                "event": "request_finished",
                "trace_id": trace_id,
                "user_id": pseudonymize_user_id(user_id),
                "dataset_id": dataset_id,
                "session_id": session_id,
                "outcome": outcome,
                "steps_used": steps_used,
                "llm_calls": aggregate.calls,
                "llm_ms": aggregate.llm_ms,
                "sql_ms": sql_ms,
                "total_ms": total_ms,
                "rows_returned": rows_returned,
                "sql_executed": sql_executed,
                "sql_sha256": sql_sha256,
                "error_code": error_code,
            }
        )

    def log_guardrail_triggered(
        self,
        *,
        trace_id: str,
        user_id: str,
        dataset_id: str,
        reason_code: str,
    ) -> None:
        """Фиксирует срабатывание гарда в JSONL."""
        self.write_jsonl(
            {
                "ts": datetime.now(UTC).isoformat(),
                "event": "guardrail_triggered",
                "trace_id": trace_id,
                "user_id": pseudonymize_user_id(user_id),
                "dataset_id": dataset_id,
                "reason_code": reason_code,
            }
        )

    def write_jsonl(self, event: dict[str, Any]) -> None:
        """Пишет одну строку JSONL; сбой записи не роняет запрос (J-4)."""
        try:
            self._logs_dir.mkdir(parents=True, exist_ok=True)
            day = datetime.now(UTC).strftime("%Y%m%d")
            target = self._logs_dir / f"observability-{day}.jsonl"
            line = json.dumps(event, ensure_ascii=False) + "\n"
            with target.open("a", encoding="utf-8") as handle:
                handle.write(line)
            self._consecutive_log_failures = 0
        except OSError:
            self._consecutive_log_failures += 1

    def cleanup_old_logs(self, *, keep_days: int = 14) -> int:
        """Удаляет JSONL-логи старше ``keep_days`` дней (J-3)."""
        if not self._logs_dir.exists():
            return 0
        cutoff = datetime.now(UTC) - timedelta(days=keep_days)
        removed = 0
        for path in self._logs_dir.glob("observability-*.jsonl"):
            try:
                mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
                if mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    @staticmethod
    def aggregate(records: list[LlmCallRecord], model: str = "") -> LlmAggregate:
        """Вычисляет агрегат по списку вызовов."""
        return LlmAggregate.from_records(records, model=model)


__all__ = ["LlmObservability", "pseudonymize_user_id"]
