"""AST-валидатор SQL на базе ``sqlglot`` (диалект ``sqlite``).

Источники: ``specs/001-data-agent-mvp/contracts/tool-contracts.md`` §1,
``specs/001-data-agent-mvp/research.md`` R7, R8.

Семь последовательных проверок (первая же неудача возвращает ``ValidationFailure``):

1. ``sqlglot.parse(sql, read="sqlite")``: ровно 1 выражение (``EMPTY_STATEMENT`` /
   ``MULTI_STATEMENT`` / ``PARSE_ERROR``).
2. Корневой узел — ``exp.Select`` (``WITH ... SELECT`` допустим), иначе ``NOT_A_SELECT``.
3. Обход ``root.walk()``: нет узлов записи/управления
   (``Insert/Update/Delete/Drop/Alter/Create/Command/Pragma/Attach/Detach/Transaction/
   Merge/TruncateTable/Grant``) → ``FORBIDDEN_STATEMENT``.
4. Сбор CTE и разрешение алиасов таблиц.
5. Белый список таблиц: системные каталоги ``sqlite_*`` → ``SYSTEM_TABLE``; остальные
   ``exp.Table`` обязаны быть CTE этого запроса или физической таблицей из
   ``AllowedSchema.tables`` → ``TABLE_NOT_ALLOWED``.
6. Белый список колонок: ``SELECT *`` / ``t.*`` запрещены (``SELECT_STAR_NOT_ALLOWED``),
   ``COUNT(*)`` разрешён; каждый ``exp.Column`` проверяется по разрешённым таблицам,
   алиасам, CTE и SELECT-алиасам (``COLUMN_NOT_ALLOWED`` / ``AMBIGUOUS_COLUMN``).
7. Whitelist SQL-функций и блок-лист опасных функций → ``FORBIDDEN_FUNCTION``.

Инварианты:

* V-1: валидатор не обращается к БД — схема передаётся через ``AllowedSchema``.
* V-2: никаких литералов физических имён или человеческих полей фикстур (CG-5).
* V-5: полная детерминированность.
"""

from __future__ import annotations

from typing import Final

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError
from sqlglot.optimizer.scope import Scope, traverse_scope

from data_layer.db import AUTHORIZER_ALLOWED_FUNCTIONS, SYSTEM_TABLE_PREFIXES
from data_layer.registry import AllowedSchema
from tools.schemas import (
    SqlValidationFailure,
    SqlValidationRequest,
    SqlValidationResult,
    SqlValidationSuccess,
    ValidationCode,
)

# --- Белый и чёрный списки функций (tool-contracts §1.3) --------------------

#: Whitelist функций SQLite; синхронизирован с ``AUTHORIZER_ALLOWED_FUNCTIONS``.
ALLOWED_FUNCTIONS: Final[frozenset[str]] = AUTHORIZER_ALLOWED_FUNCTIONS

#: Опасные функции расширения/файловой системы (R7, шаг 7).
BLOCKED_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        "load_extension",
        "readfile",
        "writefile",
        "eval",
        "edit",
        "fts3_tokenizer",
    }
)

#: Узлы sqlglot, соответствующие типовым SQL-функциям и стандартным выражениям
#: (``CASE``, ``CAST``, ``DATE`` и т.д.), имеющим специальные классы в AST.
_ALLOWED_FUNC_CLASSES: Final[tuple[type[exp.Expression], ...]] = (
    exp.Sum,
    exp.Avg,
    exp.Count,
    exp.Min,
    exp.Max,
    exp.Round,
    exp.Abs,
    exp.Coalesce,
    exp.Nullif,
    exp.Cast,
    exp.Case,
    exp.If,
    exp.Substring,
    exp.Length,
    exp.Trim,
    exp.Lower,
    exp.Upper,
    exp.TimeToStr,
    exp.TsOrDsToTimestamp,
    exp.Date,
)

#: Классы узлов sqlglot, безусловно запрещённые в запросе (проверка 3).
_FORBIDDEN_NODE_TYPES: Final[tuple[type[exp.Expression], ...]] = tuple(
    node_cls
    for node_cls in (
        getattr(exp, name, None)
        for name in (
            "Insert",
            "Update",
            "Delete",
            "Drop",
            "Alter",
            "Create",
            "Command",
            "Pragma",
            "Attach",
            "Detach",
            "Transaction",
            "Commit",
            "Rollback",
            "Merge",
            "TruncateTable",
            "Grant",
            "Revoke",
        )
    )
    if node_cls is not None
)

#: Имена системных таблиц SQLite, запрещённых всегда (проверка 4).
_SYSTEM_TABLE_NAMES: Final[frozenset[str]] = frozenset(
    {"sqlite_master", "sqlite_schema", "sqlite_temp_master", "sqlite_temp_schema"}
)

#: Агрегатные узлы sqlglot для флага ``is_aggregated``.
_AGGREGATE_CLASSES: Final[tuple[type[exp.Expression], ...]] = (
    exp.Sum,
    exp.Avg,
    exp.Count,
    exp.Min,
    exp.Max,
)


def _fail(
    code: ValidationCode,
    message: str,
    hint: str = "",
    *,
    node: exp.Expression | None = None,
) -> SqlValidationFailure:
    return SqlValidationFailure(
        code=code,
        message=message,
        hint=hint,
        node_kind=type(node).__name__ if node is not None else None,
    )


def _extract_function_name(node: exp.Func) -> str:
    """Возвращает нормализованное имя SQL-функции в нижнем регистре."""
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    if isinstance(node, exp.TimeToStr):
        return "strftime"
    if isinstance(node, exp.Substring):
        return "substr"
    sql_name = node.sql_name()
    if sql_name:
        return sql_name.lower()
    return str(node.name).lower()


def _check_star_and_functions(root: exp.Select) -> SqlValidationFailure | None:
    """Проверка 7: запрет ``SELECT *`` / ``t.*`` (кроме ``COUNT(*)``) и проверка функций."""
    for node in root.walk():
        if isinstance(node, exp.Star):
            parent = node.parent
            if isinstance(parent, exp.Count):
                continue
            return _fail(
                "SELECT_STAR_NOT_ALLOWED",
                "использование '*' в выборке запрещено — укажите конкретные колонки",
                "перечислите физические имена колонок (например, c_1, c_2) вместо '*'",
                node=node,
            )

        if isinstance(node, exp.Func):
            # Внутренний узел-обёртка, который sqlglot создаёт для первого аргумента STRFTIME.
            if isinstance(node, exp.TsOrDsToTimestamp) and isinstance(
                node.parent, exp.TimeToStr
            ):
                continue
            func_name = _extract_function_name(node)
            if func_name in BLOCKED_FUNCTIONS:
                return _fail(
                    "FORBIDDEN_FUNCTION",
                    f"функция {func_name}() запрещена политикой безопасности",
                    "используйте только стандартные агрегатные и строковые функции SQLite",
                    node=node,
                )
            if func_name in ALLOWED_FUNCTIONS:
                continue
            if isinstance(node, _ALLOWED_FUNC_CLASSES):
                continue
            return _fail(
                "FORBIDDEN_FUNCTION",
                f"функция {func_name}() не входит в белый список разрешённых функций",
                "разрешены: " + ", ".join(sorted(ALLOWED_FUNCTIONS)),
                node=node,
            )
    return None


def _cte_output_columns(cte_node: exp.CTE) -> set[str]:
    """Извлекает имена выходных колонок CTE из объявления ``cte(c1, c2)`` или его ``SELECT``."""
    cols: set[str] = set()
    alias_node = cte_node.args.get("alias")
    if isinstance(alias_node, exp.TableAlias):
        for col in alias_node.columns:
            if col.name:
                cols.add(col.name.lower())

    query = cte_node.this
    if isinstance(query, exp.Union):
        query = query.left
    if isinstance(query, exp.Select):
        for expr in query.expressions:
            alias = expr.alias_or_name
            if alias:
                cols.add(alias.lower())
    return cols


def _select_aliases(select_node: exp.Select) -> set[str]:
    """Имена алиасов выражений ``SELECT ... AS alias`` на уровне ``select_node``."""
    aliases: set[str] = set()
    for expr in select_node.expressions:
        if isinstance(expr, exp.Alias) and expr.alias:
            aliases.add(expr.alias.lower())
    return aliases


def _validate_scopes(
    root: exp.Select,
    schema: AllowedSchema,
) -> tuple[SqlValidationFailure | None, set[str], set[str], set[str]]:
    """Проверки 4–6: CTE, белый список таблиц и белый список колонок по scope."""
    allowed_tables_lc: dict[str, set[str]] = {
        t_name.lower(): {c_name.lower() for c_name in t_schema.columns}
        for t_name, t_schema in schema.tables.items()
    }
    phys_name_by_lc: dict[str, str] = {
        t_name.lower(): t_name for t_name in schema.tables
    }

    referenced_tables: set[str] = set()
    referenced_columns: set[str] = set()
    cte_names_lc: set[str] = set()
    cte_columns_lc: dict[str, set[str]] = {}

    for cte in root.find_all(exp.CTE):
        alias_name = cte.alias_or_name
        if alias_name:
            name_lc = alias_name.lower()
            cte_names_lc.add(name_lc)
            cte_columns_lc[name_lc] = _cte_output_columns(cte)

    # Проверка 5 (ранний проход по всем exp.Table в дереве).
    for table_node in root.find_all(exp.Table):
        raw_name = table_node.name or ""
        name_lc = raw_name.lower()
        if not name_lc:
            continue
        if name_lc in _SYSTEM_TABLE_NAMES or name_lc.startswith(SYSTEM_TABLE_PREFIXES):
            return (
                _fail(
                    "SYSTEM_TABLE",
                    f"обращение к системной таблице {raw_name!r} запрещено",
                    "используйте только физические таблицы активного датасета",
                    node=table_node,
                ),
                set(),
                set(),
                set(),
            )
        if name_lc in cte_names_lc:
            continue
        if name_lc not in allowed_tables_lc:
            return (
                _fail(
                    "TABLE_NOT_ALLOWED",
                    f"таблица {raw_name!r} не принадлежит активному датасету",
                    f"доступны таблицы активного датасета: {len(schema.tables)}",
                    node=table_node,
                ),
                set(),
                set(),
                set(),
            )
        referenced_tables.add(phys_name_by_lc[name_lc])

    # Построение карт источников и проверка колонок для каждого scope.
    try:
        scopes: list[Scope] = traverse_scope(root)
    except Exception:
        scopes = []

    if not scopes:
        # Фоллбэк: если traverse_scope не справился, проверяем корень вручную.
        err = _validate_select_columns(
            select_node=root,
            allowed_tables_lc=allowed_tables_lc,
            phys_name_by_lc=phys_name_by_lc,
            cte_columns_lc=cte_columns_lc,
            referenced_columns=referenced_columns,
        )
        if err is not None:
            return err, set(), set(), set()
        return None, referenced_tables, referenced_columns, cte_names_lc

    for scope in scopes:
        expr = scope.expression
        if not isinstance(expr, exp.Select):
            continue
        err = _validate_scope_columns(
            scope=scope,
            select_node=expr,
            allowed_tables_lc=allowed_tables_lc,
            phys_name_by_lc=phys_name_by_lc,
            cte_columns_lc=cte_columns_lc,
            referenced_columns=referenced_columns,
        )
        if err is not None:
            return err, set(), set(), set()

    return None, referenced_tables, referenced_columns, cte_names_lc


def _resolve_scope_sources(
    scope: Scope,
    select_node: exp.Select,
    allowed_tables_lc: dict[str, set[str]],
    cte_columns_lc: dict[str, set[str]],
) -> tuple[dict[str, tuple[str, set[str]]], set[str]]:
    """Собирает карту ``alias_or_name -> (source_name, allowed_cols)`` для одного scope."""
    sources: dict[str, tuple[str, set[str]]] = {}
    ordered_tables: set[str] = set()

    # Собираем локальные FROM / JOIN таблицы текущего Select (не спускаясь в подзапросы).
    local_tables: list[exp.Table] = []
    from_clause = select_node.args.get("from")
    if isinstance(from_clause, exp.From) and isinstance(from_clause.this, exp.Table):
        local_tables.append(from_clause.this)
    for join in select_node.args.get("joins") or []:
        if isinstance(join, exp.Join) and isinstance(join.this, exp.Table):
            local_tables.append(join.this)

    for tbl in local_tables:
        t_name_lc = (tbl.name or "").lower()
        alias_lc = (tbl.alias_or_name or t_name_lc).lower()
        if t_name_lc in cte_columns_lc:
            cols = cte_columns_lc[t_name_lc]
            sources[alias_lc] = (t_name_lc, cols)
            sources[t_name_lc] = (t_name_lc, cols)
            ordered_tables.add(t_name_lc)
        elif t_name_lc in allowed_tables_lc:
            cols = allowed_tables_lc[t_name_lc]
            sources[alias_lc] = (t_name_lc, cols)
            sources[t_name_lc] = (t_name_lc, cols)
            ordered_tables.add(t_name_lc)

    # Дополняем источниками из scope.sources (например, подзапросы во FROM или рекурсивный CTE).
    for src_alias, src_node in scope.sources.items():
        alias_lc = src_alias.lower()
        if alias_lc in sources:
            continue
        if alias_lc in cte_columns_lc:
            sources[alias_lc] = (alias_lc, cte_columns_lc[alias_lc])
            ordered_tables.add(alias_lc)
            continue
        if isinstance(src_node, exp.Table):
            t_name_lc = (src_node.name or "").lower()
            if t_name_lc in cte_columns_lc:
                sources[alias_lc] = (t_name_lc, cte_columns_lc[t_name_lc])
                ordered_tables.add(t_name_lc)
            elif t_name_lc in allowed_tables_lc:
                sources[alias_lc] = (t_name_lc, allowed_tables_lc[t_name_lc])
                ordered_tables.add(t_name_lc)
        elif isinstance(src_node, Scope):
            inner_expr = src_node.expression
            if isinstance(inner_expr, exp.Union):
                inner_expr = inner_expr.left
            if isinstance(inner_expr, exp.Select):
                sub_cols = {
                    e.alias_or_name.lower() for e in inner_expr.expressions if e.alias_or_name
                }
                sources[alias_lc] = (alias_lc, sub_cols)
                ordered_tables.add(alias_lc)

    return sources, ordered_tables


def _direct_columns_in_select(select_node: exp.Select) -> list[exp.Column]:
    """Возвращает ``exp.Column`` текущего ``SELECT``, не заходя во вложенные ``Select``."""
    found: list[exp.Column] = []

    def _walk(node: exp.Expression) -> None:
        for child in node.iter_expressions():
            if isinstance(child, exp.Select):
                continue
            if isinstance(child, exp.Column):
                found.append(child)
            _walk(child)

    _walk(select_node)
    return found


def _validate_scope_columns(
    *,
    scope: Scope,
    select_node: exp.Select,
    allowed_tables_lc: dict[str, set[str]],
    phys_name_by_lc: dict[str, str],
    cte_columns_lc: dict[str, set[str]],
    referenced_columns: set[str],
) -> SqlValidationFailure | None:
    """Проверяет все ``exp.Column`` в пределах одного ``Select``-scope."""
    sources, active_source_names = _resolve_scope_sources(
        scope, select_node, allowed_tables_lc, cte_columns_lc
    )
    select_aliases = _select_aliases(select_node)

    # Карта уникальных источников (чтобы алиас и имя одной таблицы не давали ложную неоднозначность).
    unique_sources: dict[str, set[str]] = {}
    for src_name, cols in sources.values():
        if src_name in active_source_names:
            unique_sources[src_name] = cols

    for col_node in _direct_columns_in_select(select_node):
        if isinstance(col_node.this, exp.Star):
            # SELECT t1.* обрабатывается в _check_star_and_functions как SELECT_STAR_NOT_ALLOWED.
            continue
        col_name = col_node.name or ""
        col_lc = col_name.lower()
        table_qual = (col_node.table or "").lower()

        if table_qual:
            if table_qual not in sources:
                return _fail(
                    "TABLE_NOT_ALLOWED",
                    f"алиас или таблица {col_node.table!r} не объявлена в запросе",
                    "используйте только объявленные таблицы или алиасы",
                    node=col_node,
                )
            src_name, cols = sources[table_qual]
            if col_lc not in cols:
                return _fail(
                    "COLUMN_NOT_ALLOWED",
                    f"колонка {col_name!r} отсутствует в таблице {col_node.table!r}",
                    "проверьте физические имена колонок по схеме датасета",
                    node=col_node,
                )
            if src_name in phys_name_by_lc:
                referenced_columns.add(f"{phys_name_by_lc[src_name]}.{col_name}")
            continue

        # Неквалифицированная колонка: может быть SELECT-алиасом (в GROUP BY / ORDER BY / HAVING).
        if col_lc in select_aliases and not _is_inside_projection(col_node, select_node):
            continue

        matching_sources = [
            src_name for src_name, cols in unique_sources.items() if col_lc in cols
        ]
        if not matching_sources:
            return _fail(
                "COLUMN_NOT_ALLOWED",
                f"колонка {col_name!r} не найдена в разрешённых таблицах запроса",
                "проверьте имена колонок по схеме датасета",
                node=col_node,
            )
        if len(matching_sources) > 1:
            return _fail(
                "AMBIGUOUS_COLUMN",
                f"колонка {col_name!r} присутствует в нескольких таблицах запроса",
                "укажите алиас таблицы перед именем колонки (например, t1.c_1)",
                node=col_node,
            )
        src_name = matching_sources[0]
        if src_name in phys_name_by_lc:
            referenced_columns.add(f"{phys_name_by_lc[src_name]}.{col_name}")

    return None


def _is_inside_projection(col_node: exp.Column, select_node: exp.Select) -> bool:
    """True, если ``col_node`` находится в списке выражений ``SELECT ...``."""
    for expr in select_node.expressions:
        if col_node is expr:
            return True
        for sub in expr.walk():
            if sub is col_node:
                return True
    return False


def _validate_select_columns(
    *,
    select_node: exp.Select,
    allowed_tables_lc: dict[str, set[str]],
    phys_name_by_lc: dict[str, str],
    cte_columns_lc: dict[str, set[str]],
    referenced_columns: set[str],
) -> SqlValidationFailure | None:
    """Резервная проверка колонок без ``traverse_scope``."""
    all_allowed = set().union(*allowed_tables_lc.values()) if allowed_tables_lc else set()
    for col_node in select_node.find_all(exp.Column):
        col_lc = (col_node.name or "").lower()
        if col_lc not in all_allowed:
            return _fail(
                "COLUMN_NOT_ALLOWED",
                f"колонка {col_node.name!r} не найдена в разрешённых таблицах",
                node=col_node,
            )
    return None


def _has_top_level_aggregation(root: exp.Select) -> bool:
    """True, если в запросе есть ``GROUP BY`` или агрегат верхнего уровня."""
    if root.args.get("group") is not None:
        return True
    for expr in root.expressions:
        for node in expr.walk():
            if isinstance(node, _AGGREGATE_CLASSES):
                return True
            if isinstance(node, exp.Anonymous) and str(node.name).lower() == "total":
                return True
    return False


def validate_sql(
    request: SqlValidationRequest,
    schema: AllowedSchema,
) -> SqlValidationResult:
    """Выполняет 7 AST-проверок SQL-запроса по ``AllowedSchema``.

    Raises:
        ValueError: если ``schema.dataset_id != request.dataset_id``.
    """
    if schema.dataset_id != request.dataset_id:
        raise ValueError(
            f"несоответствие dataset_id: запрос={request.dataset_id!r}, "
            f"схема={schema.dataset_id!r}"
        )

    sql_text = request.sql.strip()
    if not sql_text:
        return _fail("EMPTY_STATEMENT", "получен пустой SQL-запрос")

    # Проверка 1: разбор ровно одного выражения.
    try:
        parsed = sqlglot.parse(sql_text, read="sqlite")
    except ParseError as exc:
        return _fail(
            "PARSE_ERROR",
            f"синтаксическая ошибка SQL: {exc}",
            "исправьте синтаксис SQL для диалекта SQLite",
        )

    statements = [stmt for stmt in parsed if stmt is not None]
    if not statements:
        return _fail("EMPTY_STATEMENT", "SQL-запрос не содержит выражений")
    if len(statements) > 1:
        return _fail(
            "MULTI_STATEMENT",
            "разрешён только один SQL-запрос; пакетные инструкции запрещены",
            "удалите точку с запятой и лишние инструкции",
        )

    root = statements[0]

    # Проверка 3 (ранняя для Command/Pragma/Attach/DDL/DML, которые могут быть корнем).
    for node in root.walk():
        if isinstance(node, _FORBIDDEN_NODE_TYPES):
            return _fail(
                "FORBIDDEN_STATEMENT",
                f"запрещённая SQL-инструкция ({type(node).__name__}): разрешено только чтение",
                "используйте только SELECT-запрос",
                node=node,
            )

    # Проверка 2: корень обязан быть SELECT (CTE допускается).
    if not isinstance(root, exp.Select):
        return _fail(
            "NOT_A_SELECT",
            f"ожидался SELECT-запрос, получено: {type(root).__name__}",
            "сформируйте запрос, начинающийся с SELECT или WITH ... SELECT",
            node=root,
        )

    # Проверки 4–6: CTE, таблицы, алиасы, колонки.
    scope_error, ref_tables, ref_cols, cte_names = _validate_scopes(root, schema)
    if scope_error is not None:
        return scope_error

    # Проверка 7: запрет SELECT * / t.* и whitelist функций.
    star_func_error = _check_star_and_functions(root)
    if star_func_error is not None:
        return star_func_error

    normalized_sql = root.sql(dialect="sqlite")
    return SqlValidationSuccess(
        normalized_sql=normalized_sql,
        referenced_tables=sorted(ref_tables),
        referenced_columns=sorted(ref_cols),
        cte_names=sorted(cte_names),
        is_aggregated=_has_top_level_aggregation(root),
        has_order_by=root.args.get("order") is not None,
    )


# Псевдоним по имени из спецификации contracts/tool-contracts.md §1.1.
validate = validate_sql

__all__ = [
    "ALLOWED_FUNCTIONS",
    "BLOCKED_FUNCTIONS",
    "validate",
    "validate_sql",
]
