# Контракт экспорта и сохранённых отчётов

**Модули**: `tools/exporters/{csv_exporter,xlsx_exporter,pdf_exporter}.py`,
`data_layer/reports_store.py`, `ui/components/report_view.py`
**Требования**: FR-051…FR-057, SC-010, R12, R13

Зависимые модели: `ResultTable`, `SummaryBlock`, `ChartSpec`, `TraceCard`, `FilterRef`,
`AppliedFormula`, `AnalyticsResult` — определены в
[agent-contracts.md](./agent-contracts.md) §2; здесь не дублируются (C6: единственное определение
на модель).

---

## 1. Полезная нагрузка экспорта

```python
class ReportParameters(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    dataset_id: str
    dataset_display_name: str
    scenario: Literal["comparison", "dynamics", "structure"]
    period: str | None                        # «01.01.2025 – 30.06.2025»
    filters: list[FilterRef]
    units: list[str]                          # «руб.», «%», «шт.»
    formulas: list[AppliedFormula]
    sql: str | None
    card_version: int
    generated_at: datetime

class ExportPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    parameters: ReportParameters
    table: ResultTable
    summary: SummaryBlock
    chart: ChartSpec
    trace: TraceCard
```

Инварианты:

- **EP-1.** `ExportPayload` собирается только из уже готового `AnalyticsResult`; никаких новых
  запросов к данным при экспорте (X-1).
- **EP-2.** `parameters.period`, `parameters.filters`, `parameters.units` обязательны к показу в
  каждом формате: пустое значение передаётся как «не задано», а не как отсутствующая секция
  (FR-057).
- **EP-3.** `trace` включается всегда: PDF содержит карточку трассировки, XLSX — лист «Параметры»
  с SQL, CSV — комментарий-шапку с периодом и фильтрами.

---

## 2. Форматы

### 2.1 CSV (FR-054)

```text
# Датасет: Кредитный портфель; Период: 01.01.2025 – 30.06.2025
# Фильтры: валюта = RUB; Единицы: руб.
Показатель;Просроченная задолженность [руб.];Доля [%]
2025-01-01;1234567.89;12.34
```

- Кодировка UTF-8 с BOM, разделитель `;`, перевод строки `\r\n` (совместимость с Excel).
- Числа — в машинном формате (`1234.56`, точка), чтобы файл оставался машинночитаемым.
- Единица измерения — в имени колонки в `[ ]`.
- Строки-комментарии начинаются с `#`; их ровно три (датасет/период, фильтры/единицы, пометка об
  усечении при `truncated=True`).

### 2.2 XLSX (FR-055)

| Лист | Содержимое |
|------|-----------|
| `Результат` | таблица с заголовками, единицами во второй строке, числовыми форматами по `decimals` |
| `Резюме` | блок «Факты» (строки) и блок «Гипотезы» (каждая строка с префиксом «Гипотеза») |
| `Параметры` | датасет, период, фильтры, формулы, SQL (моношрифт), время LLM, общее время, `card_version` |
| `График` | изображение PNG (если рендер доступен), иначе таблица данных графика |

Требования: заморозка первой строки на листе «Результат», автоширина по содержимому (≤ 60),
`number_format` для денежных и процентных колонок.

### 2.3 PDF (FR-056, R12)

Порядок блоков:

1. Заголовок: сценарий + датасет.
2. Параметры: период, фильтры, единицы, автор (`user_id`), время формирования.
3. График (изображение) либо фоллбэк-таблица с подписью «изображение недоступно».
4. Таблица результата (≤ 200 строк; при усечении — пометка с общим числом строк).
5. «Факты» — маркированный список.
6. «Гипотезы» — каждая строка с меткой **«Гипотеза»** в начале.
7. Карточка трассировки: источник, применённые формулы, SQL (моношрифт, перенос по ширине),
   шаги с длительностью, время модели, общее время.

Технические требования:

- Шрифт `DejaVuSans` (и `DejaVuSans-Bold`) из `assets/fonts/`; попытка рендера без него —
  ошибка конфигурации, а не «пустой» PDF (X-3).
- Поля 15 мм, нумерация страниц, перенос длинных таблиц с повтором заголовка.
- Числа форматируются тем же рендерером, что и в интерфейсе (X-5).

---

## 3. Артефакт

```python
class ExportArtifact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    format: Literal["csv", "xlsx", "pdf"]
    path: Path                                # внутри storage/exports/
    bytes_size: int = Field(gt=0)
    media_type: str
    degraded: bool = False                    # изображение графика не встроено
    notes: list[str] = []
    sha256: str

class ExportResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    artifact: ExportArtifact | None = None
    error: Literal[
        "RENDER_FAILED",       # ошибка записи файла
        "FONT_MISSING",        # нет TTF для кириллицы
        "TOO_LARGE",           # превышен предел размера
        "EMPTY_PAYLOAD",       # нет таблицы или резюме
    ] | None = None
    message: str | None = None
```

- Имя файла: `<scenario>_<sanitized_dataset>_<YYYYMMDD-HHMMSS>_<sha8>.<ext>`; санитизация до
  `[A-Za-z0-9_.-]`, длина ≤ 120.
- Файл пишется атомарно: во временный `.tmp` в том же каталоге, затем `os.replace`.
- `storage/exports/` создаётся при первом экспорте; каталог в `.gitignore`.

---

## 4. Сохранённые отчёты (FR-051…FR-053)

```python
class SavedReportSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    report_id: str
    name: str
    dataset_id: str
    dataset_display_name: str
    scenario: Literal["comparison", "dynamics", "structure"]
    created_at: datetime
    is_demo: bool
    row_count: int

class SaveReportRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    user_id: str
    name: str = Field(min_length=1, max_length=120)
    result: AnalyticsResult
    card_version: int

class SaveReportResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    report_id: str | None = None
    error: Literal["DUPLICATE_NAME", "EMPTY_NAME", "NOT_ANALYTICS_RESULT"] | None = None
    message: str | None = None
```

Инварианты:

- **SR-1.** Сохранить можно только `AnalyticsResult`; отказ и уточнение не сохраняются
  (`NOT_ANALYTICS_RESULT`).
- **SR-2.** Снимок самодостаточен: открытие отчёта не выполняет SQL и не обращается к карточке
  (FR-052, SR-3).
- **SR-3.** Изменение или удаление карточки/датасета не меняет сохранённый отчёт.
- **SR-4.** Три демонстрационных отчёта (`is_demo=1`) создаются скриптом
  `scripts/seed_demo_reports.py` на фикстуре `bench01`: сравнение (`CMP-02`), динамика (`DYN-01`),
  структура (`STR-01`). Их наличие проверяется в `quickstart.md` и в приёмке SC-010.
- **SR-5.** `UNIQUE(user_id, dataset_id, name)` — повторное имя даёт `DUPLICATE_NAME` с
  предложением переименовать, а не перезапись.

---

## 5. Связь контракта с требованиями

| Требование | Элемент |
|------------|---------|
| FR-051 | `SaveReportRequest`, SR-1 |
| FR-052 | SR-2, SR-3 |
| FR-053 | SR-4 |
| FR-054 | §2.1 |
| FR-055 | §2.2 |
| FR-056 | §2.3, X-3 |
| FR-057 | EP-2, EP-3 |
| SC-010 | §2, SR-4, `ExportResult` |
| X-4 (деградация) | `ExportArtifact.degraded` |
