# Contracts — межслойные интерфейсы

**Feature**: `001-data-agent-mvp`
**Основание**: [plan.md](../plan.md), [data-model.md](../data-model.md), [research.md](../research.md)

Каждый документ описывает ровно одну границу между слоями. Правила, действующие для всех контрактов:

- **C1.** Модели — Pydantic v2 (`BaseModel`, `model_config = ConfigDict(frozen=True, extra="forbid")`
  для ответов и `extra="forbid"` для запросов). «Сырые» `dict`/`tuple` через границу слоя не
  передаются.
- **C2.** `user_id` — обязательный параметр каждого вызова, затрагивающего пользовательские данные.
  Значения по умолчанию, «текущий пользователь» из глобального состояния и неявные источники
  запрещены (NFR-006).
- **C3.** Контракт описывает поведение, а не реализацию: сигнатуры, инварианты, коды ошибок. Тела
  функций в контрактах не приводятся.
- **C4.** Наружный слой (UI) не вызывает `sqlite3`, не формирует SQL и не пересчитывает числа.
  Всё, что показывает интерфейс, приходит из контракта (CG-8).
- **C5.** Любая ошибка пересекает границу как типизированный объект (`ValidationFailure`,
  `RefusalResult`, `TimeoutOrErrorResult`, `ImportFailure`), а не как исключение с текстом.
  Исключения допустимы только внутри слоя.
- **C6.** Контракты — единственное место, где перечислены коды ошибок. Добавление кода в код
  без обновления контракта считается дефектом.

## Состав

| Файл | Граница | Ключевые модели |
|------|---------|-----------------|
| [data-layer-contracts.md](./data-layer-contracts.md) | импорт/профиль/карточка → агент и UI | `ImportResult`, `DatasetProfile`, `DataCard`, `MetricDefinition` |
| [storage-contracts.md](./storage-contracts.md) | слой данных → файлы SQLite | `DatasetRegistry`, `MetaStore`, репозитории, политика соединений |
| [tool-contracts.md](./tool-contracts.md) | агент → инструменты | `SqlValidationRequest/Result`, `SqlExecutionRequest/Result`, `ChartSpec` |
| [agent-contracts.md](./agent-contracts.md) | UI ↔ агент | `AgentRequest`, `AgentResponse` (union), `TraceCard` |
| [llm-contracts.md](./llm-contracts.md) | агент → LLM и журнал | `LlmRequest`, `LlmResponse`, `LlmCallRecord` |
| [export-contracts.md](./export-contracts.md) | UI → экспорт | `ExportPayload`, `ExportArtifact` |
| [ui-contracts.md](./ui-contracts.md) | Streamlit → слои | разрешённые вызовы по страницам |
| [benchmark-contracts.md](./benchmark-contracts.md) | бенчмарк → агент | `BenchmarkCase`, `CaseVerdict`, `BenchmarkReport` |

## Карта зависимостей (направление стрелок — допустимое направление импорта)

```text
ui/  ──────────────►  agent/  ──────────►  tools/  ──────►  datasets.db (ro)
 │                      │  │
 │                      │  └───────────►  llm/    ──────►  OpenAI-совместимый API
 │                      └──────────────►  data_layer/ (только чтение карточки и профиля)
 └─────────────────────────────────────►  data_layer/ (импорт, карточка, чаты, отчёты)

tools/     ─X─► ui/            (запрещено)
agent/     ─X─► ui/            (запрещено)
data_layer ─X─► agent/, tools/ (запрещено)
tools/     ─X─► meta.db        (запрещено физически: путь известен только data_layer)
llm/       ─X─► tools/, data_layer/ (запрещено)
```

Проверка направления импортов входит в quality gate: `tests/unit/test_layer_boundaries.py`
разбирает `ast` модулей и падает при нарушении (принцип II).
