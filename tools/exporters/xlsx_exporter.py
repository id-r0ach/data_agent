"""Экспорт результата аналитики в XLSX (4 листа: Результат, Резюме, Параметры, График).

Источники: ``specs/001-data-agent-mvp/contracts/tool-contracts.md`` §4,
``specs/001-data-agent-mvp/tasks.md`` T076.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from tools.exporters.csv_exporter import build_export_filename
from tools.schemas import ExportArtifact, ExportRequest, ExportResult


def _number_format_for(decimals: int) -> str:
    if decimals <= 0:
        return "#,##0"
    return "#,##0." + ("0" * decimals)


def export_xlsx(request: ExportRequest) -> ExportResult:
    """Выгружает ``ExportPayload`` в книгу ``.xlsx`` с четырьмя листами."""
    if request.format != "xlsx":
        return ExportResult(
            ok=False,
            error="RENDER_FAILED",
            message=f"ожидался формат xlsx, получен {request.format}",
        )

    payload = request.payload
    if not payload.table.columns:
        return ExportResult(
            ok=False,
            error="EMPTY_PAYLOAD",
            message="таблица результата не содержит колонок",
        )

    request.output_dir.mkdir(parents=True, exist_ok=True)
    out_path: Path = request.output_dir / build_export_filename(payload, "xlsx")

    wb = Workbook()
    bold = Font(bold=True)

    # 1. Лист «Результат»
    ws_res = wb.active
    ws_res.title = "Результат"
    headers = [
        f"{col.name} [{col.unit}]" if col.unit else col.name
        for col in payload.table.columns
    ]
    ws_res.append(headers)
    for col_idx in range(1, len(headers) + 1):
        ws_res.cell(row=1, column=col_idx).font = bold
    ws_res.freeze_panes = "A2"

    for row_idx, row in enumerate(payload.table.rows, start=2):
        ws_res.append(list(row))
        for col_idx, (col_meta, val) in enumerate(zip(payload.table.columns, row, strict=True), start=1):
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                ws_res.cell(row=row_idx, column=col_idx).number_format = _number_format_for(col_meta.decimals)

    for col_idx, header in enumerate(headers, start=1):
        ws_res.column_dimensions[get_column_letter(col_idx)].width = min(max(len(header) + 4, 14), 40)

    # 2. Лист «Резюме»
    ws_sum = wb.create_sheet("Резюме")
    ws_sum.append(["Раздел", "Метка", "Текст"])
    for col_idx in range(1, 4):
        ws_sum.cell(row=1, column=col_idx).font = bold
    for fact in payload.summary.facts:
        ws_sum.append(["Факты", "Факт", fact.text])
    for hyp in payload.summary.hypotheses:
        ws_sum.append(["Гипотезы", hyp.label, hyp.text])
    ws_sum.column_dimensions["A"].width = 16
    ws_sum.column_dimensions["B"].width = 14
    ws_sum.column_dimensions["C"].width = 80

    # 3. Лист «Параметры»
    ws_par = wb.create_sheet("Параметры")
    ws_par.append(["Параметр", "Значение"])
    ws_par.cell(row=1, column=1).font = bold
    ws_par.cell(row=1, column=2).font = bold
    params = payload.parameters
    filters_str = (
        "; ".join(f"{f.field} {f.operator} {f.value}" for f in params.filters)
        if params.filters
        else "без фильтров"
    )
    formulas_str = (
        "; ".join(f"{f.name}: {f.expression}" for f in params.formulas)
        if params.formulas
        else "—"
    )
    param_rows = [
        ("Датасет", params.dataset_display_name),
        ("ID датасета", params.dataset_id),
        ("Сценарий", params.scenario),
        ("Период", params.period or payload.chart.period_label),
        ("Фильтры", filters_str),
        ("Единицы", ", ".join(params.units) if params.units else payload.chart.units_label),
        ("Формулы", formulas_str),
        ("Версия карточки", params.card_version),
        ("SQL", params.sql or "—"),
        ("Сформирован", params.generated_at.isoformat()),
    ]
    for k, v in param_rows:
        ws_par.append([k, v])
    ws_par.column_dimensions["A"].width = 24
    ws_par.column_dimensions["B"].width = 80

    # 4. Лист «График»
    ws_chart = wb.create_sheet("График")
    ws_chart.append(["Свойство", "Значение"])
    ws_chart.cell(row=1, column=1).font = bold
    ws_chart.cell(row=1, column=2).font = bold
    chart = payload.chart
    for k, v in [
        ("Тип графика", chart.chart_type),
        ("Заголовок", chart.title),
        ("Период", chart.period_label),
        ("Фильтры", chart.filters_label),
        ("Единицы", chart.units_label),
        ("Ось X", chart.x_field),
        ("Ось Y", ", ".join(chart.y_fields)),
        ("Примечания", "; ".join(chart.notes) if chart.notes else "—"),
    ]:
        ws_chart.append([k, v])
    ws_chart.column_dimensions["A"].width = 20
    ws_chart.column_dimensions["B"].width = 60

    wb.save(out_path)
    raw_bytes = out_path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    return ExportResult(
        ok=True,
        artifact=ExportArtifact(
            format="xlsx",
            path=out_path,
            bytes_size=len(raw_bytes),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            degraded=False,
            notes=[],
            sha256=sha256,
        ),
    )


__all__ = ["export_xlsx"]
