"""Пакет экспортёров.

CSV, XLSX и PDF. Экспорт работает только с ``ExportPayload``: не выполняет SQL и не
обращается к модели (инвариант X-1 в contracts/tool-contracts.md).

``pdf_exporter`` — единственный модуль проекта, которому разрешено импортировать
``kaleido`` (конституция v1.0.1, Additional Constraints).
"""
