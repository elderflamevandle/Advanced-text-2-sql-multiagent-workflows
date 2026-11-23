"""One read-only view over whatever schema knowledge the caller has.

Accepts, in order of richness:

* a ``catalog.models.Catalog`` (or anything with a ``tables`` mapping of objects that
  carry ``columns``) — gives column values (``enum_values``, ``sample_values``),
  cardinality and the ``is_pii`` flag;
* the JSON view produced by ``CatalogService.describe()``;
* the legacy schema dict ``{table: {"columns": [{"name", "type"}], ...}}``.

Both may be given: the catalog wins, the schema dict only adds what the catalog does
not know. Everything is matched case-insensitively; the view keeps the real spelling so
an identifier repair can restore it.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class ColumnView:
    name: str
    data_type: str = ""
    is_pii: bool = False
    enum_values: tuple[str, ...] = ()
    sample_values: tuple[str, ...] = ()
    cardinality: str | None = None
    distinct_count: int | None = None

    @property
    def known_values(self) -> tuple[str, ...]:
        """Values we may compare a literal against: the full list first, then samples."""
        if self.is_pii:
            return ()
        return self.enum_values or self.sample_values

    @property
    def values_are_complete(self) -> bool:
        """True when the known values are the column's *whole* value set.

        Only then does "not among the known values" prove that a filter cannot match.
        """
        return bool(self.enum_values) and not self.is_pii


@dataclass
class TableView:
    name: str
    columns: dict[str, ColumnView] = field(default_factory=dict)   # folded name -> column

    def column(self, name: str) -> ColumnView | None:
        return self.columns.get((name or "").lower())

    @property
    def column_names(self) -> list[str]:
        return [c.name for c in self.columns.values()]


class SchemaView:
    """Case-insensitive lookup of tables and columns, plus known column values."""

    def __init__(self) -> None:
        self._tables: dict[str, TableView] = {}        # lower-case key -> table
        # True only when the view lists every table of the database (a catalog does; the
        # legacy schema dict is narrowed to the tables selected for one question, so a
        # table missing from it proves nothing and must never be "repaired").
        self.complete = False

    # ------------------------------------------------------------------ building
    def _table(self, name: str) -> TableView:
        key = (name or "").lower()
        table = self._tables.get(key)
        if table is None:
            table = TableView(name=name)
            self._tables[key] = table
            tail = key.rsplit(".", 1)[-1]
            if tail != key:
                self._tables.setdefault(tail, table)
        return table

    def _add_column(self, table: TableView, column: ColumnView) -> None:
        table.columns.setdefault(column.name.lower(), column)

    # ------------------------------------------------------------------ lookup
    def __bool__(self) -> bool:
        return bool(self._tables)

    @property
    def table_names(self) -> list[str]:
        seen: dict[int, str] = {}
        for table in self._tables.values():
            seen[id(table)] = table.name
        return list(seen.values())

    def table(self, name: str) -> TableView | None:
        if not name:
            return None
        key = name.lower()
        hit = self._tables.get(key)
        if hit is None:
            hit = self._tables.get(key.rsplit(".", 1)[-1])
        return hit

    def column(self, table_name: str, column_name: str) -> ColumnView | None:
        table = self.table(table_name)
        return table.column(column_name) if table else None


def _as_str_tuple(values) -> tuple[str, ...]:
    if not values:
        return ()
    out = []
    for value in values:
        if value is None:
            continue
        out.append(str(value))
    return tuple(out)


def _column_from_catalog(col) -> ColumnView:
    return ColumnView(
        name=str(getattr(col, "name", "")),
        data_type=str(getattr(col, "data_type", "") or ""),
        is_pii=bool(getattr(col, "is_pii", False)),
        enum_values=_as_str_tuple(getattr(col, "enum_values", None)),
        sample_values=_as_str_tuple(getattr(col, "sample_values", None)),
        cardinality=getattr(col, "cardinality", None),
        distinct_count=getattr(col, "distinct_count", None),
    )


def _column_from_dict(spec: dict) -> ColumnView:
    return ColumnView(
        name=str(spec.get("name") or ""),
        data_type=str(spec.get("data_type") or spec.get("type") or ""),
        is_pii=bool(spec.get("is_pii", False)),
        enum_values=_as_str_tuple(spec.get("enum_values")),
        sample_values=_as_str_tuple(spec.get("sample_values")),
        cardinality=spec.get("cardinality"),
        distinct_count=spec.get("distinct_count"),
    )


def _load_catalog_object(view: SchemaView, catalog) -> bool:
    tables = getattr(catalog, "tables", None)
    if not isinstance(tables, dict):
        return False
    for name, table in tables.items():
        columns = getattr(table, "columns", None)
        if columns is None:
            continue
        target = view._table(str(getattr(table, "name", name) or name))
        for col in columns:
            if getattr(col, "name", None):
                view._add_column(target, _column_from_catalog(col))
    return True


def _load_describe_dict(view: SchemaView, catalog: dict) -> bool:
    tables = catalog.get("tables")
    if not isinstance(tables, list):
        return False
    for spec in tables:
        if not isinstance(spec, dict) or not spec.get("name"):
            continue
        target = view._table(str(spec["name"]))
        for col in spec.get("columns") or []:
            if isinstance(col, dict) and col.get("name"):
                view._add_column(target, _column_from_dict(col))
    return True


def _load_legacy_schema(view: SchemaView, schema: dict) -> None:
    for name, spec in schema.items():
        if not isinstance(spec, dict):
            continue
        target = view._table(str(name))
        for col in spec.get("columns") or []:
            if isinstance(col, dict) and col.get("name"):
                view._add_column(target, _column_from_dict(col))
            elif isinstance(col, str):
                view._add_column(target, ColumnView(name=col))


def build_schema_view(catalog=None, schema=None) -> SchemaView:
    """Build the view. Returns an empty view when neither source says anything."""
    view = SchemaView()
    if catalog is not None:
        if isinstance(catalog, dict):
            if _load_describe_dict(view, catalog):
                view.complete = True
            else:
                _load_legacy_schema(view, catalog)
        elif _load_catalog_object(view, catalog):
            view.complete = True
    if isinstance(schema, dict):
        _load_legacy_schema(view, schema)
    return view
