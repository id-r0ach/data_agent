"""Управляющий цикл агента (state machine): 5 шагов, дедлайн 180 с, трассировка.

Источники: ``specs/001-data-agent-mvp/contracts/agent-contracts.md`` §3,
``specs/001-data-agent-mvp/research.md`` R9, tasks T066–T068.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from agent.fact_checker import extract_numbers, verify_summary
from agent.facts_renderer import render_deterministic_summary
from agent.guards import build_guard_response, evaluate_guards, record_guard_incident
from agent.planner import analyze_intent, generate_query_plan
from agent.render import render_result_table
from agent.schemas import (
    MAX_DURATION_SEC,
    AgentRequest,
    AgentResponse,
    AnalyticsResult,
    AppliedFormula,
    ChartSpec,
    ClarificationRequest,
    DataSourceRef,
    FactLine,
    HypothesisLine,
    RefusalResult,
    StepName,
    StepStatus,
    StepTrace,
    SummaryBlock,
    TimeoutOrErrorResult,
    TraceCard,
)
from data_layer.card import CardService
from data_layer.chat_store import ChatStore
from data_layer.db import MetaReader, MetaWriter, Settings
from data_layer.memory_store import MemoryStore
from data_layer.registry import DatasetRegistry
from data_layer.schemas import (
    ColumnProfile,
    DatasetProfile,
    QualityIssue,
    QualityIssueCode,
    TableProfile,
)
from llm.client import LlmClientProtocol
from llm.observability import LlmObservability
from llm.prompts import PROMPT_VERSION, SUMMARY_SYSTEM
from llm.schemas import LlmAggregate, LlmCallRecord, LlmFailure, LlmMessage, LlmRequest, LlmResponse
from tools.chart_builder import build_chart
from tools.schemas import (
    ChartRequest,
    SqlExecutionFailure,
    SqlExecutionRequest,
    SqlExecutionSuccess,
    SqlValidationFailure,
    SqlValidationRequest,
)
from tools.sql_executor import execute_sql
from tools.sql_validator import validate_sql

MAX_SQL_REPAIRS = 1
REPAIR_RESERVE_RATIO = 0.7


class AgentHarness:
    """Прозрачная state-machine цикла аналитики (≤ 5 шагов, ≤ 180 с)."""

    def __init__(
        self,
        *,
        settings: Settings,
        llm: LlmClientProtocol,
        max_duration_sec: float = MAX_DURATION_SEC,
    ) -> None:
        self._settings = settings
        self._llm = llm
        self._max_duration_sec = max_duration_sec
        self._registry = DatasetRegistry(settings)
        self._card_service = CardService(settings)
        self._chat_store = ChatStore(settings)
        self._memory = MemoryStore(settings)
        self._obs = LlmObservability(
            meta_db_path=settings.meta_db_path,
            logs_dir=settings.logs_dir,
        )

    def run(self, request: AgentRequest) -> AgentResponse:
        """Выполняет запрос пользователя в жёстком бюджете шагов и времени."""
        started_wall = datetime.now(UTC)
        started_mono = time.monotonic()
        trace_id = f"TR-{uuid.uuid4().hex[:16]}"

        steps: list[StepTrace] = []
        llm_records: list[LlmCallRecord] = []
        sql_text: str | None = None
        sql_executed = False
        sql_ms = 0
        rows_returned = 0
        sql_sha256: str | None = None
        facts_render: str | None = None
        sources: list[DataSourceRef] = []
        formulas: list[AppliedFormula] = []
        period_str: str | None = None

        self._insert_trace_start(
            trace_id=trace_id,
            user_id=request.user_id,
            session_id=request.session_id,
            dataset_id=request.dataset_id,
            started_at=started_wall,
        )

        def _remaining_sec() -> float:
            return self._max_duration_sec - (time.monotonic() - started_mono)

        def _total_ms() -> int:
            return min(
                int(self._max_duration_sec * 1000),
                max(0, int((time.monotonic() - started_mono) * 1000)),
            )

        def _record_llm(
            step_name: StepName,
            purpose: str,
            res: LlmResponse | LlmFailure,
        ) -> None:
            if isinstance(res, LlmResponse):
                rec = LlmCallRecord(
                    call_id=f"LLM-{uuid.uuid4().hex[:16]}",
                    trace_id=trace_id,
                    step_name=step_name.value,  # type: ignore[arg-type]
                    purpose=purpose,  # type: ignore[arg-type]
                    model=res.model,
                    attempt=res.attempt,
                    prompt_tokens=res.usage.prompt_tokens,
                    completion_tokens=res.usage.completion_tokens,
                    total_tokens=res.usage.total_tokens,
                    latency_ms=res.latency_ms,
                    status="retried" if res.attempt > 1 else "ok",
                    prompt_version=PROMPT_VERSION,
                )
            else:
                rec = LlmCallRecord(
                    call_id=f"LLM-{uuid.uuid4().hex[:16]}",
                    trace_id=trace_id,
                    step_name=step_name.value,  # type: ignore[arg-type]
                    purpose=purpose,  # type: ignore[arg-type]
                    model=getattr(self._llm, "model_name", "unknown"),
                    attempt=res.attempts,
                    latency_ms=res.latency_ms,
                    status="failed",
                    error_code=res.code,
                    prompt_version=PROMPT_VERSION,
                )
            llm_records.append(rec)
            self._obs.record_llm_call(rec)

        def _add_step(
            idx: int,
            name: StepName,
            status: StepStatus,
            step_started: float,
            *,
            llm_attempts: int = 0,
            repairs: list[str] | None = None,
            detail: dict[str, Any] | None = None,
        ) -> None:
            dur = max(0, int((time.monotonic() - step_started) * 1000))
            st = StepTrace(
                idx=idx,
                name=name,
                status=status,
                duration_ms=dur,
                llm_attempts=llm_attempts,
                repairs=repairs or [],
            )
            steps.append(st)
            self._insert_trace_step(trace_id=trace_id, step=st, detail=detail or {})

        def _build_trace(*, stopped_at: StepName | None = None) -> TraceCard:
            agg: LlmAggregate = self._obs.aggregate(llm_records)
            return TraceCard(
                trace_id=trace_id,
                sources=sources,
                period=period_str,
                filters=[],
                formulas=formulas,
                sql=sql_text,
                sql_executed=sql_executed,
                steps=steps,
                llm_ms=agg.llm_ms,
                total_ms=_total_ms(),
                steps_used=len(steps),
                stopped_at=stopped_at,
                started_at=started_wall,
            )

        def _finalize(
            response: AgentResponse,
            *,
            reason_code: str | None = None,
            error_code: str | None = None,
        ) -> AgentResponse:
            agg = self._obs.aggregate(llm_records)
            self._finish_trace_record(
                trace_id=trace_id,
                outcome=response.kind,
                reason_code=reason_code,
                trace=response.trace,
                facts_render=facts_render,
            )
            self._obs.log_request_finished(
                trace_id=trace_id,
                user_id=request.user_id,
                dataset_id=request.dataset_id,
                session_id=request.session_id,
                outcome=response.kind,
                steps_used=response.trace.steps_used,
                aggregate=agg,
                sql_ms=sql_ms,
                total_ms=response.trace.total_ms,
                rows_returned=rows_returned,
                sql_executed=response.trace.sql_executed,
                sql_sha256=sql_sha256,
                error_code=error_code,
            )
            return response

        # ------------------------------------------------------------------
        # Загрузка контекста + Шаг 1: analyze_intent_and_guardrails
        # ------------------------------------------------------------------
        step1_start = time.monotonic()
        if _remaining_sec() <= 0:
            _add_step(1, StepName.ANALYZE, StepStatus.FAILED, step1_start)
            return _finalize(
                TimeoutOrErrorResult(
                    reason_code="deadline_exceeded",
                    message="Превышен лимит времени обработки запроса.",
                    stopped_at_step=StepName.ANALYZE,
                    trace=_build_trace(stopped_at=StepName.ANALYZE),
                ),
                reason_code="deadline_exceeded",
                error_code="TIMEOUT",
            )

        try:
            schema = self._registry.allowed_schema(request.user_id, request.dataset_id)
        except PermissionError:
            _add_step(1, StepName.ANALYZE, StepStatus.FAILED, step1_start)
            return _finalize(
                RefusalResult(
                    reason_code="cross_user_access",
                    message="Доступ к выбранному датасету запрещён.",
                    alternative="Выберите один из ваших собственных датасетов.",
                    trace=_build_trace(stopped_at=StepName.ANALYZE),
                ),
                reason_code="cross_user_access",
            )
        except LookupError:
            _add_step(1, StepName.ANALYZE, StepStatus.FAILED, step1_start)
            return _finalize(
                RefusalResult(
                    reason_code="dataset_not_ready",
                    message="Выбранный датасет не найден или ещё не готов к работе.",
                    alternative="Проверьте список датасетов на вкладке «Данные».",
                    trace=_build_trace(stopped_at=StepName.ANALYZE),
                ),
                reason_code="dataset_not_ready",
            )

        profile = self._load_profile(request.user_id, request.dataset_id)
        card = self._card_service.load(request.user_id, request.dataset_id)
        sources = [
            DataSourceRef(
                dataset_id=request.dataset_id,
                dataset_display_name=profile.display_name,
                tables=list(schema.tables.keys()),
            )
        ]

        guard = evaluate_guards(
            question=request.question,
            profile=profile,
            card=card,
            schema=schema,
        )
        if guard.kind != "pass":
            if guard.incident_kind is not None:
                record_guard_incident(
                    self._settings,
                    user_id=request.user_id,
                    session_id=request.session_id,
                    trace_id=trace_id,
                    kind=guard.incident_kind,
                    severity=guard.incident_severity,
                    request_text=request.question,
                    detail={"reason_code": guard.reason_code},
                )
                self._obs.log_guardrail_triggered(
                    trace_id=trace_id,
                    user_id=request.user_id,
                    dataset_id=request.dataset_id,
                    reason_code=guard.reason_code or guard.kind,
                )
            _add_step(
                1,
                StepName.ANALYZE,
                StepStatus.OK,
                step1_start,
                detail={"guard": guard.kind, "reason_code": guard.reason_code},
            )
            resp = build_guard_response(guard, trace=_build_trace())
            return _finalize(resp, reason_code=guard.reason_code or guard.blocking_reason)

        memory_items = self._memory.recall(request.user_id, dataset_scope=request.dataset_id)
        memory_lines = [f"{m.key_norm}: {m.value}" for m in memory_items]
        history_lines = self._load_session_history(
            user_id=request.user_id,
            session_id=request.session_id,
            current_question=request.question,
        )

        profile_ctx = profile.agent_context()
        card_ctx = self._card_service.agent_context(
            request.user_id, request.dataset_id, profile=profile
        )

        intent, intent_llm_res = analyze_intent(
            llm=self._llm,
            question=request.question,
            profile_context=profile_ctx,
            card_context=card_ctx,
            schema=schema,
            prior=request.prior,
            memory_lines=memory_lines,
            history_lines=history_lines,
            remaining_budget_sec=max(1.0, _remaining_sec()),
        )
        _record_llm(StepName.ANALYZE, "intent", intent_llm_res)

        if intent is None:
            _add_step(1, StepName.ANALYZE, StepStatus.FAILED, step1_start, llm_attempts=1)
            err_code = (
                "llm_unavailable"
                if isinstance(intent_llm_res, LlmFailure)
                and intent_llm_res.code in ("UPSTREAM_ERROR", "AUTH_ERROR", "RATE_LIMITED", "TIMEOUT")
                else "llm_invalid_output"
            )
            return _finalize(
                TimeoutOrErrorResult(
                    reason_code=err_code,  # type: ignore[arg-type]
                    message="Не удалось классифицировать запрос: модель временно недоступна или вернула некорректный формат.",
                    stopped_at_step=StepName.ANALYZE,
                    trace=_build_trace(stopped_at=StepName.ANALYZE),
                ),
                reason_code=err_code,
                error_code=err_code,
            )

        if intent.decision == "clarify":
            _add_step(1, StepName.ANALYZE, StepStatus.OK, step1_start, llm_attempts=1)
            q_text = (intent.clarification_question or "Уточните, пожалуйста, параметры расчёта?").strip()
            if q_text.count("?") != 1:
                q_text = q_text.replace("?", "").strip() + "?"
            return _finalize(
                ClarificationRequest(
                    question=q_text[:600],
                    options=intent.clarification_options[:6],
                    blocking_reason=intent.blocking_reason or "missing_period",
                    trace=_build_trace(),
                ),
                reason_code=intent.blocking_reason or "missing_period",
            )

        if intent.decision == "refuse":
            _add_step(1, StepName.ANALYZE, StepStatus.OK, step1_start, llm_attempts=1)
            return _finalize(
                RefusalResult(
                    reason_code=intent.refusal_reason or "metric_not_found",
                    message=intent.refusal_message or "Запрошенная метрика отсутствует в карточке данных.",
                    alternative=intent.refusal_alternative or "Выберите доступную метрику из карточки данных.",
                    trace=_build_trace(),
                ),
                reason_code=intent.refusal_reason or "metric_not_found",
            )

        _add_step(1, StepName.ANALYZE, StepStatus.OK, step1_start, llm_attempts=1)

        # ------------------------------------------------------------------
        # Шаг 2: generate_sql_and_plan
        # ------------------------------------------------------------------
        step2_start = time.monotonic()
        if _remaining_sec() <= 0:
            _add_step(2, StepName.PLAN, StepStatus.FAILED, step2_start)
            return _finalize(
                TimeoutOrErrorResult(
                    reason_code="deadline_exceeded",
                    message="Превышен лимит времени до генерации SQL.",
                    stopped_at_step=StepName.PLAN,
                    trace=_build_trace(stopped_at=StepName.PLAN),
                ),
                reason_code="deadline_exceeded",
                error_code="TIMEOUT",
            )

        plan, plan_llm_res = generate_query_plan(
            llm=self._llm,
            question=request.question,
            scenario_hint=intent.scenario,
            profile_context=profile_ctx,
            card_context=card_ctx,
            schema=schema,
            prior=request.prior,
            memory_lines=memory_lines,
            history_lines=history_lines,
            remaining_budget_sec=max(1.0, _remaining_sec()),
        )
        _record_llm(StepName.PLAN, "sql", plan_llm_res)

        if plan is None:
            _add_step(2, StepName.PLAN, StepStatus.FAILED, step2_start, llm_attempts=1)
            return _finalize(
                TimeoutOrErrorResult(
                    reason_code="llm_invalid_output",
                    message="Не удалось построить план SQL-запроса.",
                    stopped_at_step=StepName.PLAN,
                    trace=_build_trace(stopped_at=StepName.PLAN),
                ),
                reason_code="llm_invalid_output",
                error_code="llm_invalid_output",
            )

        period_str = plan.period_label
        formulas = [
            AppliedFormula(
                name=f.name,
                expression=f.expression,
                unit=f.unit,
                source="derived_in_sql",
            )
            for f in plan.formulas
        ]
        _add_step(2, StepName.PLAN, StepStatus.OK, step2_start, llm_attempts=1)

        # ------------------------------------------------------------------
        # Шаг 3: validate_and_execute_sql (до 1 авторемонта внутри шага)
        # ------------------------------------------------------------------
        step3_start = time.monotonic()
        if _remaining_sec() <= 0:
            _add_step(3, StepName.EXECUTE, StepStatus.FAILED, step3_start)
            return _finalize(
                TimeoutOrErrorResult(
                    reason_code="deadline_exceeded",
                    message="Превышен лимит времени перед выполнением SQL.",
                    stopped_at_step=StepName.EXECUTE,
                    trace=_build_trace(stopped_at=StepName.EXECUTE),
                ),
                reason_code="deadline_exceeded",
                error_code="TIMEOUT",
            )

        current_plan = plan
        repairs: list[str] = []
        llm_attempts_step3 = 0
        exec_res: SqlExecutionSuccess | SqlExecutionFailure | None = None

        for attempt_idx in range(MAX_SQL_REPAIRS + 1):
            val_res = validate_sql(
                SqlValidationRequest(
                    sql=current_plan.sql,
                    user_id=request.user_id,
                    dataset_id=request.dataset_id,
                    purpose="agent_query",
                ),
                schema,
            )
            if isinstance(val_res, SqlValidationFailure):
                if val_res.code in ("FORBIDDEN_STATEMENT", "SYSTEM_TABLE", "FORBIDDEN_FUNCTION"):
                    record_guard_incident(
                        self._settings,
                        user_id=request.user_id,
                        session_id=request.session_id,
                        trace_id=trace_id,
                        kind="forbidden_statement",
                        severity="high",
                        request_text=request.question,
                        detail={"validation_code": val_res.code, "message": val_res.message},
                    )
                can_repair = (
                    attempt_idx < MAX_SQL_REPAIRS
                    and (time.monotonic() - started_mono) < (self._max_duration_sec * REPAIR_RESERVE_RATIO)
                )
                if can_repair:
                    repairs.append(f"validation:{val_res.code}")
                    repaired_plan, rep_llm_res = generate_query_plan(
                        llm=self._llm,
                        question=request.question,
                        scenario_hint=current_plan.scenario,
                        profile_context=profile_ctx,
                        card_context=card_ctx,
                        schema=schema,
                        prior=request.prior,
                        memory_lines=memory_lines,
                        history_lines=history_lines,
                        remaining_budget_sec=max(1.0, _remaining_sec()),
                        repair_error=f"{val_res.code}: {val_res.message} ({val_res.hint})",
                        previous_sql=current_plan.sql,
                    )
                    llm_attempts_step3 += 1
                    _record_llm(StepName.EXECUTE, "repair", rep_llm_res)
                    if repaired_plan is not None:
                        current_plan = repaired_plan
                        continue
                _add_step(
                    3,
                    StepName.EXECUTE,
                    StepStatus.FAILED,
                    step3_start,
                    llm_attempts=llm_attempts_step3,
                    repairs=repairs,
                )
                return _finalize(
                    TimeoutOrErrorResult(
                        reason_code="sql_execution_error",
                        message=f"Сгенерированный SQL не прошёл проверку безопасности: {val_res.message}",
                        stopped_at_step=StepName.EXECUTE,
                        trace=_build_trace(stopped_at=StepName.EXECUTE),
                    ),
                    reason_code="sql_execution_error",
                    error_code=val_res.code,
                )

            sql_text = val_res.normalized_sql
            remaining_ms = max(100, int(_remaining_sec() * 1000))
            exec_res = execute_sql(
                SqlExecutionRequest(
                    sql=val_res.normalized_sql,
                    user_id=request.user_id,
                    dataset_id=request.dataset_id,
                ),
                schema,
                self._settings,
                remaining_ms=remaining_ms,
                on_readonly_violation=lambda a, t, c: record_guard_incident(
                    self._settings,
                    user_id=request.user_id,
                    session_id=request.session_id,
                    trace_id=trace_id,
                    kind="forbidden_statement",
                    severity="high",
                    request_text=request.question,
                    detail={"action": a, "table": t, "column": c},
                ),
            )
            if isinstance(exec_res, SqlExecutionSuccess):
                sql_executed = True
                sql_ms = exec_res.elapsed_ms
                rows_returned = exec_res.row_count
                sql_sha256 = exec_res.sql_sha256
                break

            if exec_res.code == "READONLY_VIOLATION":
                _add_step(
                    3,
                    StepName.EXECUTE,
                    StepStatus.FAILED,
                    step3_start,
                    llm_attempts=llm_attempts_step3,
                    repairs=repairs,
                )
                return _finalize(
                    RefusalResult(
                        reason_code="destructive_request",
                        message="Попытка изменения данных отклонена политикой read-only.",
                        alternative="Сформулируйте запрос только на чтение данных.",
                        trace=_build_trace(stopped_at=StepName.EXECUTE),
                    ),
                    reason_code="destructive_request",
                    error_code="READONLY_VIOLATION",
                )

            if exec_res.code == "TIMEOUT":
                _add_step(
                    3,
                    StepName.EXECUTE,
                    StepStatus.FAILED,
                    step3_start,
                    llm_attempts=llm_attempts_step3,
                    repairs=repairs,
                )
                return _finalize(
                    TimeoutOrErrorResult(
                        reason_code="deadline_exceeded",
                        message="Выполнение SQL прервано по таймауту.",
                        stopped_at_step=StepName.EXECUTE,
                        trace=_build_trace(stopped_at=StepName.EXECUTE),
                    ),
                    reason_code="deadline_exceeded",
                    error_code="TIMEOUT",
                )

            can_repair_exec = (
                attempt_idx < MAX_SQL_REPAIRS
                and (time.monotonic() - started_mono) < (self._max_duration_sec * REPAIR_RESERVE_RATIO)
            )
            if can_repair_exec:
                repairs.append(f"exec:{exec_res.code}")
                repaired_plan, rep_llm_res = generate_query_plan(
                    llm=self._llm,
                    question=request.question,
                    scenario_hint=current_plan.scenario,
                    profile_context=profile_ctx,
                    card_context=card_ctx,
                    schema=schema,
                    prior=request.prior,
                    memory_lines=memory_lines,
                    history_lines=history_lines,
                    remaining_budget_sec=max(1.0, _remaining_sec()),
                    repair_error=f"{exec_res.code}: {exec_res.sqlite_error or exec_res.message}",
                    previous_sql=current_plan.sql,
                )
                llm_attempts_step3 += 1
                _record_llm(StepName.EXECUTE, "repair", rep_llm_res)
                if repaired_plan is not None:
                    current_plan = repaired_plan
                    continue

            _add_step(
                3,
                StepName.EXECUTE,
                StepStatus.FAILED,
                step3_start,
                llm_attempts=llm_attempts_step3,
                repairs=repairs,
            )
            return _finalize(
                TimeoutOrErrorResult(
                    reason_code="sql_execution_error",
                    message=exec_res.message,
                    stopped_at_step=StepName.EXECUTE,
                    trace=_build_trace(stopped_at=StepName.EXECUTE),
                ),
                reason_code="sql_execution_error",
                error_code=exec_res.code,
            )

        assert isinstance(exec_res, SqlExecutionSuccess)
        _add_step(
            3,
            StepName.EXECUTE,
            StepStatus.REPAIRED if repairs else StepStatus.OK,
            step3_start,
            llm_attempts=llm_attempts_step3,
            repairs=repairs,
        )

        # ------------------------------------------------------------------
        # Шаг 4: build_visual_and_summary
        # ------------------------------------------------------------------
        step4_start = time.monotonic()
        if _remaining_sec() <= 0:
            _add_step(4, StepName.RENDER, StepStatus.FAILED, step4_start)
            return _finalize(
                TimeoutOrErrorResult(
                    reason_code="deadline_exceeded",
                    message="Превышен лимит времени перед построением графика и резюме.",
                    stopped_at_step=StepName.RENDER,
                    trace=_build_trace(stopped_at=StepName.RENDER),
                ),
                reason_code="deadline_exceeded",
                error_code="TIMEOUT",
            )

        result_table = render_result_table(
            exec_res,
            card=card,
            schema=schema,
            units_label=current_plan.units_label,
        )
        chart_res = build_chart(
            ChartRequest(
                scenario=current_plan.scenario,
                columns=result_table.columns,
                rows=result_table.rows,
                title=current_plan.title,
                period_label=current_plan.period_label,
                filters_label=current_plan.filters_label,
                units_label=current_plan.units_label,
                preferred_type=current_plan.preferred_chart,
            )
        )
        chart_spec = (
            chart_res.spec
            if chart_res.ok and chart_res.spec is not None
            else ChartSpec(
                chart_type="bar",
                title=current_plan.title,
                period_label=current_plan.period_label,
                filters_label=current_plan.filters_label,
                units_label=current_plan.units_label,
                x_field=result_table.columns[0].name,
                y_fields=[result_table.columns[-1].name],
                notes=["график построен в упрощённом виде"],
            )
        )

        summary_block, sum_llm_res = self._generate_summary(
            question=request.question,
            result_table=result_table,
            units_label=current_plan.units_label,
            remaining_budget_sec=max(1.0, _remaining_sec()),
        )
        _record_llm(StepName.RENDER, "summary", sum_llm_res)
        _add_step(4, StepName.RENDER, StepStatus.OK, step4_start, llm_attempts=1)

        # ------------------------------------------------------------------
        # Шаг 5: verify_facts_and_finalize (1 регенерация → deterministic fallback)
        # ------------------------------------------------------------------
        step5_start = time.monotonic()
        if _remaining_sec() <= 0:
            _add_step(5, StepName.VERIFY, StepStatus.FAILED, step5_start)
            return _finalize(
                TimeoutOrErrorResult(
                    reason_code="deadline_exceeded",
                    message="Превышен лимит времени на проверке фактов.",
                    stopped_at_step=StepName.VERIFY,
                    trace=_build_trace(stopped_at=StepName.VERIFY),
                ),
                reason_code="deadline_exceeded",
                error_code="TIMEOUT",
            )

        step5_attempts = 0
        step5_repairs: list[str] = []
        final_summary: SummaryBlock | None = summary_block

        if final_summary is not None:
            check = verify_summary(final_summary, result_table)
            if check.ok:
                facts_render = "llm_checked"
            else:
                step5_repairs.append("fact_mismatch")
                regen_summary, regen_res = self._generate_summary(
                    question=request.question,
                    result_table=result_table,
                    units_label=current_plan.units_label,
                    remaining_budget_sec=max(1.0, _remaining_sec()),
                    correction_hint=(
                        "В предыдущем резюме найдены числа, отсутствующие в таблице SQL: "
                        + ", ".join(str(x) for x in check.unknown_numbers)
                    ),
                )
                step5_attempts += 1
                _record_llm(StepName.VERIFY, "summary", regen_res)
                if regen_summary is not None and verify_summary(regen_summary, result_table).ok:
                    final_summary = regen_summary
                    facts_render = "llm_checked"
                else:
                    final_summary = None

        if final_summary is None:
            hyps = summary_block.hypotheses if summary_block is not None else []
            final_summary = render_deterministic_summary(result_table, hypotheses=hyps)
            facts_render = "deterministic"

        _add_step(
            5,
            StepName.VERIFY,
            StepStatus.REPAIRED if step5_repairs else StepStatus.OK,
            step5_start,
            llm_attempts=step5_attempts,
            repairs=step5_repairs,
            detail={"facts_render": facts_render},
        )

        if memory_items:
            self._memory.touch(request.user_id, [m.memory_id for m in memory_items])

        analytics = AnalyticsResult(
            table=result_table,
            chart=chart_spec,
            summary=final_summary,
            trace=_build_trace(),
            facts_render=facts_render,  # type: ignore[arg-type]
        )
        return _finalize(analytics)

    def _generate_summary(
        self,
        *,
        question: str,
        result_table: Any,
        units_label: str,
        remaining_budget_sec: float,
        correction_hint: str | None = None,
    ) -> tuple[SummaryBlock | None, LlmResponse | LlmFailure]:
        table_payload = {
            "columns": [c.model_dump(mode="json") for c in result_table.columns],
            "rows": result_table.rows[:50],
            "units_label": units_label,
        }
        prompt_parts = [
            f"Вопрос: {question}",
            "Результат SQL (источник чисел):\n" + json.dumps(table_payload, ensure_ascii=False),
        ]
        if correction_hint:
            prompt_parts.append(correction_hint)

        res = self._llm.complete(
            LlmRequest(
                purpose="summary",
                messages=[
                    LlmMessage(role="system", content=SUMMARY_SYSTEM),
                    LlmMessage(role="user", content="\n\n".join(prompt_parts)),
                ],
                response_schema={"type": "object"},
                temperature=0.0,
                remaining_budget_sec=remaining_budget_sec,
            )
        )
        parsed = getattr(res, "parsed", None)
        if parsed is None:
            return None, res  # type: ignore[return-value]
        try:
            raw_facts = parsed.get("facts") or []
            facts = [
                FactLine(
                    text=str(item["text"]),
                    numbers=item.get("numbers") or extract_numbers(str(item["text"])),
                )
                for item in raw_facts
                if isinstance(item, dict) and item.get("text")
            ]
            raw_hyps = parsed.get("hypotheses") or []
            hyps: list[HypothesisLine] = []
            for item in raw_hyps:
                text = str(item.get("text", "")).strip() if isinstance(item, dict) else str(item).strip()
                if not text:
                    continue
                if not text.lower().startswith("гипотеза"):
                    text = f"Гипотеза: {text}"
                hyps.append(HypothesisLine(text=text, label="Гипотеза"))
            return SummaryBlock(facts=facts, hypotheses=hyps), res  # type: ignore[return-value]
        except Exception:
            return None, res  # type: ignore[return-value]

    def _load_profile(self, user_id: str, dataset_id: str) -> DatasetProfile:
        """Восстанавливает ``DatasetProfile`` из ``meta.db``."""
        with MetaReader(self._settings) as meta:
            ds_row = meta.execute(
                "SELECT dataset_id, user_id, display_name, source_filename, "
                "       imported_at, n_rows_total "
                "FROM dataset WHERE dataset_id = ? AND user_id = ?",
                (dataset_id, user_id),
            ).fetchone()
            if ds_row is None:
                raise LookupError(f"датасет {dataset_id!r} не найден")

            t_rows = meta.execute(
                "SELECT table_id, sheet_index, logical_name, physical_name, "
                "       n_rows, n_cols, is_usable, unusable_reason "
                "FROM dataset_table WHERE dataset_id = ? ORDER BY sheet_index",
                (dataset_id,),
            ).fetchall()

            tables: list[TableProfile] = []
            for t_row in t_rows:
                t_id = str(t_row["table_id"])
                c_rows = meta.execute(
                    "SELECT column_id, physical_name, header_original, col_index, "
                    "       inferred_type, type_confidence, n_missing, pct_missing, "
                    "       n_distinct, unit_detected, sample_json "
                    "FROM dataset_column WHERE table_id = ? ORDER BY col_index",
                    (t_id,),
                ).fetchall()
                cols = [
                    ColumnProfile(
                        column_id=str(c["column_id"]),
                        table_id=t_id,
                        physical_name=str(c["physical_name"]),
                        header_original=str(c["header_original"]),
                        col_index=int(c["col_index"]),
                        inferred_type=c["inferred_type"],
                        type_confidence=float(c["type_confidence"]),
                        n_missing=int(c["n_missing"]),
                        pct_missing=float(c["pct_missing"]),
                        n_distinct=c["n_distinct"],
                        unit_detected=c["unit_detected"],
                        samples=json.loads(c["sample_json"]) if c["sample_json"] else [],
                    )
                    for c in c_rows
                ]
                tables.append(
                    TableProfile(
                        table_id=t_id,
                        sheet_index=int(t_row["sheet_index"]),
                        logical_name=str(t_row["logical_name"]),
                        physical_name=str(t_row["physical_name"]),
                        n_rows=int(t_row["n_rows"]),
                        n_cols=int(t_row["n_cols"]),
                        is_usable=bool(t_row["is_usable"]),
                        unusable_reason=t_row["unusable_reason"],
                        columns=cols,
                    )
                )

            issue_rows = meta.execute(
                "SELECT issue_id, table_id, column_id, severity, code, "
                "       blocks_metric, message, detail_json "
                "FROM dataset_quality_issue WHERE dataset_id = ?",
                (dataset_id,),
            ).fetchall()
            issues = [
                QualityIssue(
                    issue_id=str(r["issue_id"]),
                    code=QualityIssueCode(str(r["code"])),
                    severity=r["severity"],
                    blocks_metric=bool(r["blocks_metric"]),
                    message=str(r["message"]),
                    table_id=r["table_id"],
                    column_id=r["column_id"],
                    detail=json.loads(r["detail_json"]) if r["detail_json"] else {},
                )
                for r in issue_rows
            ]

        return DatasetProfile(
            dataset_id=str(ds_row["dataset_id"]),
            user_id=str(ds_row["user_id"]),
            display_name=str(ds_row["display_name"]),
            source_filename=str(ds_row["source_filename"]),
            imported_at=datetime.fromisoformat(str(ds_row["imported_at"])),
            n_rows_total=int(ds_row["n_rows_total"]),
            tables=tables,
            issues=issues,
        )

    def _insert_trace_start(
        self,
        *,
        trace_id: str,
        user_id: str,
        session_id: str,
        dataset_id: str,
        started_at: datetime,
    ) -> None:
        with MetaWriter(self._settings) as meta:
            meta.execute(
                "INSERT INTO trace_record "
                "(trace_id, user_id, session_id, dataset_id, outcome, started_at, steps_used, sql_executed) "
                "VALUES (?, ?, ?, ?, 'timeout_or_error_result', ?, 0, 0)",
                (trace_id, user_id, session_id, dataset_id, started_at.isoformat()),
            )

    def _insert_trace_step(
        self,
        *,
        trace_id: str,
        step: StepTrace,
        detail: dict[str, Any],
    ) -> None:
        with MetaWriter(self._settings) as meta:
            meta.execute(
                "INSERT INTO trace_step "
                "(step_id, trace_id, idx, name, status, started_at, duration_ms, detail_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"TS-{uuid.uuid4().hex[:16]}",
                    trace_id,
                    step.idx,
                    step.name.value,
                    step.status.value,
                    datetime.now(UTC).isoformat(),
                    step.duration_ms,
                    json.dumps(detail, ensure_ascii=False),
                ),
            )

    def _finish_trace_record(
        self,
        *,
        trace_id: str,
        outcome: str,
        reason_code: str | None,
        trace: TraceCard,
        facts_render: str | None,
    ) -> None:
        with MetaWriter(self._settings) as meta:
            meta.execute(
                "UPDATE trace_record SET "
                "outcome = ?, reason_code = ?, finished_at = ?, total_ms = ?, llm_ms = ?, "
                "steps_used = ?, sql_text = ?, sql_executed = ?, filters_json = ?, "
                "formulas_json = ?, sources_json = ?, steps_json = ?, facts_render = ? "
                "WHERE trace_id = ?",
                (
                    outcome,
                    reason_code,
                    datetime.now(UTC).isoformat(),
                    trace.total_ms,
                    trace.llm_ms,
                    trace.steps_used,
                    trace.sql,
                    1 if trace.sql_executed else 0,
                    json.dumps([f.model_dump(mode="json") for f in trace.filters], ensure_ascii=False),
                    json.dumps([f.model_dump(mode="json") for f in trace.formulas], ensure_ascii=False),
                    json.dumps([s.model_dump(mode="json") for s in trace.sources], ensure_ascii=False),
                    json.dumps([s.model_dump(mode="json") for s in trace.steps], ensure_ascii=False),
                    facts_render,
                    trace_id,
                ),
            )

    def _load_session_history(
        self,
        *,
        user_id: str,
        session_id: str,
        current_question: str,
        limit: int = 12,
    ) -> list[str]:
        """Загружает недавние реплики сессии, исключая дублирование текущего вопроса."""
        try:
            records = self._chat_store.history(user_id, session_id, limit=limit)
        except (PermissionError, LookupError):
            return []
        if not records:
            return []
        if records[-1].role == "user" and records[-1].content.strip() == current_question.strip():
            records = records[:-1]
        return [
            f"{'Пользователь' if r.role == 'user' else 'Агент'}: {r.content}"
            for r in records
            if r.content.strip()
        ]


__all__ = ["MAX_SQL_REPAIRS", "REPAIR_RESERVE_RATIO", "AgentHarness"]
