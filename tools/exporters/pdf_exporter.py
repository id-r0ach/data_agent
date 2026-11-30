"""Экспорт результата аналитики в PDF с кириллическим TTF и безопасным kaleido-фоллбэком.

Источники: ``specs/001-data-agent-mvp/tasks.md`` (уточнение R-3, T077–T078),
``specs/001-data-agent-mvp/contracts/tool-contracts.md`` §4.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import os
from pathlib import Path

from fpdf import FPDF
from fpdf.enums import XPos, YPos

from tools.exporters.csv_exporter import build_export_filename
from tools.schemas import ExportArtifact, ExportPayload, ExportRequest, ExportResult

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

#: Цепочка поиска кириллического TTF согласно уточнению R-3.
FONT_SEARCH_CHAIN: tuple[Path, ...] = (
    _PROJECT_ROOT / "assets" / "fonts" / "DejaVuSans.ttf",
    Path(r"C:\Windows\Fonts\arial.ttf"),
    Path(r"C:\Windows\Fonts\calibri.ttf"),
    Path(r"C:\Windows\Fonts\segoeui.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
)

MAX_PDF_ROWS = 200
KALEIDO_TIMEOUT_SEC = 10.0


def resolve_cyrillic_font(search_paths: tuple[Path, ...] = FONT_SEARCH_CHAIN) -> Path | None:
    """Возвращает первый существующий TTF-файл из цепочки R-3 либо ``None``."""
    for candidate in search_paths:
        if os.path.exists(candidate):
            return candidate
    return None


def _render_chart_png_sync(payload: ExportPayload, out_png: Path) -> None:
    """Рендерит график через plotly + kaleido (вызывается в отдельном потоке с таймаутом)."""
    import plotly.graph_objects as go
    import plotly.io as pio

    spec = payload.chart
    col_index = {col.name: idx for idx, col in enumerate(payload.table.columns)}
    x_idx = col_index.get(spec.x_field, 0)
    x_vals = [row[x_idx] for row in payload.table.rows]

    fig = go.Figure()
    if spec.chart_type == "pie" and spec.y_fields:
        y_idx = col_index.get(spec.y_fields[0], min(1, len(payload.table.columns) - 1))
        y_vals = [row[y_idx] for row in payload.table.rows]
        fig.add_trace(go.Pie(labels=x_vals, values=y_vals))
    else:
        for y_name in spec.y_fields:
            y_idx = col_index.get(y_name, min(1, len(payload.table.columns) - 1))
            y_vals = [row[y_idx] for row in payload.table.rows]
            if spec.chart_type == "line":
                fig.add_trace(go.Scatter(x=x_vals, y=y_vals, mode="lines+markers", name=y_name))
            else:
                fig.add_trace(go.Bar(x=x_vals, y=y_vals, name=y_name))

    fig.update_layout(
        title=f"{spec.title}<br><sup>{spec.period_label} | {spec.filters_label} | {spec.units_label}</sup>",
        width=800,
        height=420,
    )
    img_bytes = pio.to_image(fig, format="png", engine="kaleido")
    out_png.write_bytes(img_bytes)


def _try_render_chart_png(
    payload: ExportPayload,
    tmp_png: Path,
    *,
    timeout_sec: float = KALEIDO_TIMEOUT_SEC,
) -> tuple[bool, str | None]:
    """Безопасный вызов ``kaleido`` с таймаутом ≤ 10 с и перехватом любых исключений."""
    if not payload.table.rows:
        return False, "нет данных для построения изображения"
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(_render_chart_png_sync, payload, tmp_png)
    try:
        future.result(timeout=timeout_sec)
        return tmp_png.exists() and tmp_png.stat().st_size > 0, None
    except concurrent.futures.TimeoutError:
        return False, f"рендер графика превысил таймаут {timeout_sec:.0f} с"
    except Exception as exc:
        return False, f"изображение недоступно ({type(exc).__name__})"
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def export_pdf(
    request: ExportRequest,
    *,
    kaleido_timeout_sec: float = KALEIDO_TIMEOUT_SEC,
) -> ExportResult:
    """Выгружает ``ExportPayload`` в PDF; при недоступности ``kaleido`` ставит ``degraded=True``."""
    if request.format != "pdf":
        return ExportResult(
            ok=False,
            error="RENDER_FAILED",
            message=f"ожидался формат pdf, получен {request.format}",
        )

    font_path = resolve_cyrillic_font()
    if font_path is None:
        return ExportResult(
            ok=False,
            error="FONT_MISSING",
            message="не найден кириллический TTF-шрифт из цепочки R-3",
        )

    payload = request.payload
    if not payload.table.columns:
        return ExportResult(
            ok=False,
            error="EMPTY_PAYLOAD",
            message="таблица результата не содержит колонок",
        )

    request.output_dir.mkdir(parents=True, exist_ok=True)
    out_path: Path = request.output_dir / build_export_filename(payload, "pdf")
    tmp_png = out_path.with_suffix(".chart.png")

    chart_ok, chart_note = _try_render_chart_png(
        payload,
        tmp_png,
        timeout_sec=kaleido_timeout_sec,
    )
    degraded = not chart_ok
    notes: list[str] = []
    if degraded:
        notes.append(chart_note or "изображение недоступно — показан табличный фоллбэк")

    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.add_font("BodyFont", "", str(font_path))
    pdf.add_page()

    # Заголовок и параметры
    pdf.set_font("BodyFont", size=14)
    pdf.multi_cell(pdf.epw, 8, payload.chart.title, new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(2)

    params = payload.parameters
    filters_str = (
        "; ".join(f"{f.field} {f.operator} {f.value}" for f in params.filters)
        if params.filters
        else "без фильтров"
    )
    pdf.set_font("BodyFont", size=9)
    pdf.multi_cell(
        pdf.epw,
        5,
        f"Датасет: {params.dataset_display_name} | Сценарий: {params.scenario} | "
        f"Период: {params.period or payload.chart.period_label}\n"
        f"Фильтры: {filters_str} | Единицы: {payload.chart.units_label} | "
        f"Версия карточки: {params.card_version}",
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
    )
    pdf.ln(3)

    # График или табличный фоллбэк
    if chart_ok and tmp_png.exists():
        pdf.image(str(tmp_png), w=180)
        pdf.ln(3)
    else:
        pdf.set_font("BodyFont", size=9)
        pdf.multi_cell(pdf.epw, 5, f"[График: изображение недоступно — {notes[0]}]", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.ln(2)

    # Таблица (≤ 200 строк)
    pdf.set_font("BodyFont", size=11)
    pdf.cell(pdf.epw, 7, "Таблица результатов", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font("BodyFont", size=8)
    headers = [
        f"{col.name} [{col.unit}]" if col.unit else col.name
        for col in payload.table.columns
    ]
    pdf.multi_cell(pdf.epw, 5, " | ".join(headers), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    for row in payload.table.rows[:MAX_PDF_ROWS]:
        pdf.multi_cell(pdf.epw, 4.5, " | ".join("" if v is None else str(v) for v in row), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    if len(payload.table.rows) > MAX_PDF_ROWS:
        pdf.multi_cell(pdf.epw, 5, f"... показаны первые {MAX_PDF_ROWS} строк из {len(payload.table.rows)}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(3)

    # Резюме: Факты и Гипотезы
    pdf.set_font("BodyFont", size=11)
    pdf.cell(pdf.epw, 7, "Резюме", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font("BodyFont", size=9)
    for fact in payload.summary.facts:
        pdf.multi_cell(pdf.epw, 5, f"Факт: {fact.text}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    for hyp in payload.summary.hypotheses:
        pdf.multi_cell(pdf.epw, 5, f"[{hyp.label}] {hyp.text}", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(2)

    # Трассировка
    pdf.set_font("BodyFont", size=8)
    pdf.multi_cell(
        pdf.epw,
        4.5,
        f"Трассировка: trace_id={payload.trace.trace_id}, шагов={payload.trace.steps_used}, "
        f"общее время={payload.trace.total_ms} мс, LLM={payload.trace.llm_ms} мс\n"
        f"SQL: {params.sql or payload.trace.sql or '—'}",
        new_x=XPos.LMARGIN,
        new_y=YPos.NEXT,
    )

    pdf.output(str(out_path))
    if tmp_png.exists():
        tmp_png.unlink(missing_ok=True)

    raw_bytes = out_path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    return ExportResult(
        ok=True,
        artifact=ExportArtifact(
            format="pdf",
            path=out_path,
            bytes_size=len(raw_bytes),
            media_type="application/pdf",
            degraded=degraded,
            notes=notes,
            sha256=sha256,
        ),
    )


__all__ = ["FONT_SEARCH_CHAIN", "KALEIDO_TIMEOUT_SEC", "MAX_PDF_ROWS", "export_pdf", "resolve_cyrillic_font"]
