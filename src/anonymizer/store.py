from __future__ import annotations

import json
import re
import sqlite3

from .errors import AnonymizerError
from .generic_input import InputInference, InputLimitError, inferred_type, normalize_decimal_comma
from .metadata import SYSTEM, physical_type, sql_type, system_field

MAX_INPUT_METADATA = 16 * 1024**2
EXCLUDED_SUFFIXES = ("_config", "_alias", "_status")
EXCLUDED_TABLES = frozenset({"settings_sp", "b_key_figures_sp", "key_figures_sp"})


class Store:
    def __init__(self, path, model, bypass_model=False, input_text_hints=()):
        self._input_text_hints = frozenset(input_text_hints)
        hint_bytes = sum(128 + sum(len(part.encode("utf-8")) * 4 for part in hint)
                         for hint in self._input_text_hints)
        if hint_bytes > MAX_INPUT_METADATA:
            raise InputLimitError("Превышен общий лимит подсказок типов профиля.")
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=OFF")
        self.db.execute("PRAGMA cache_size=-16384")
        self.db.executescript("""
          CREATE TABLE rows (id INTEGER PRIMARY KEY, tid INTEGER NOT NULL, body TEXT NOT NULL);
          CREATE INDEX row_table ON rows(tid,id);
        """)
        self.model, self.tables, self.skipped = model, {}, {}
        self.bypass_model = bypass_model
        self._input_inference = {}
        self._input_metadata_used, self._input_metadata_costs = hint_bytes, {}
        # A private, bounded declaration registry survives normalisation and
        # table skipping. It contains schema only, never input row values.
        self.declarations, self._declaration_costs, self._declaration_bytes = {}, {}, 0
        self.dropped_columns: list[tuple[str, str]] = []
        self.dropped_tables: list[tuple[str, str]] = []  # (schema.table, причина)
        self.excluded_tables: dict[tuple[str, str], str] = {}
        self._dropped_names: set = set()
        self.count, self.batch, self.batch_bytes = 0, [], 0
        self._next_table_id = 1

    @staticmethod
    def exclusion_reason(table):
        table = table.casefold()
        if table in EXCLUDED_TABLES:
            reason = "Таблица исключена по точному имени."
        elif table.startswith("sp_tt_"):
            reason = "Таблица исключена по префиксу sp_tt_."
        elif table.endswith(EXCLUDED_SUFFIXES):
            suffix = table[table.rfind("_"):]
            reason = f"Таблица исключена по окончанию имени {suffix}."
        else:
            return None
        return reason

    def exclude_by_name(self, name):
        """Record one bounded diagnostic per table, before reading its data."""
        reason = self.exclusion_reason(name[1])
        if not reason:
            return False
        if name not in self.excluded_tables:
            self._reserve_input_drop(name, reason)
            self._dropped_names.add(name)
            self.excluded_tables[name] = reason
        return True

    def define(self, name, fields, fk_groups=(), key_groups=(), from_model=False):
        if name in self._dropped_names:
            return  # таблица уже отброшена в skip-режиме; не воскресаем
        identifiers = [*name, *(f["name"] for f in fields)]
        if any(not isinstance(n, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9$]{0,62}", n) for n in identifiers):
            raise AnonymizerError("Некорректное имя схемы, таблицы или колонки. Поддерживаются технические имена SNP.")
        if not fields or len({f['name'] for f in fields}) != len(fields):
            raise AnonymizerError("Пустой или повторяющийся список колонок в структуре.")
        if any("collation_declared" in f and type(f["collation_declared"]) is not bool for f in fields):
            raise AnonymizerError("Некорректная декларация сравнения поля.")
        if name in self.tables:
            raise AnonymizerError(f"Повторное CREATE TABLE: {name[1]}.")
        groups = self._normalize_groups(name, fields, fk_groups) if not self.bypass_model else []
        keys = self._normalize_keys(name, fields, key_groups) if not self.bypass_model else []
        # Logical model grain: only flags that come from the YAML snapshot, before
        # they merge with DDL PK/UK flags in enrich. Audit fields do not define
        # business grain or participate in validated constraints.
        model_grain = [] if self.bypass_model else [f["name"] for f in fields if f["name"] not in SYSTEM
                       and set((self.model.field(name[1], f["name"]) or {}).get("keys") or []) & {"BK", "PK", "UK"}]
        if model_grain:
            descriptor = {"columns": model_grain, "kind": "model_bk", "nulls": "distinct"}
            if descriptor not in keys:
                keys.append(descriptor)
        # Dropping a table must not reuse the ID of another live table.
        tid = self._next_table_id
        self._next_table_id += 1
        if self.bypass_model:
            self._reserve_input_metadata(name, fields)
        try:
            effective_fields = [self._effective_field(name[1], f) for f in fields]
        except BaseException:
            self._release_input_metadata(name)
            raise
        self.tables[name] = {"id": tid, "fields": effective_fields, "rows": 0,
                             "fk_groups": groups, "key_groups": keys, "from_model": from_model and not self.bypass_model,
                             "structure_source": "input" if self.bypass_model else "model" if from_model else "ddl",
                             "physical_columns": set() if from_model else {f["name"] for f in fields},
                             "nonnull_columns": set()}
        self.record_declarations(name, fields, fk_groups, key_groups, from_model=from_model)
        if not self.bypass_model:
            snapshot_fields = [known for f in fields if (known := self.model.field(name[1], f["name"]))]
            # Input DDL can override the effective field FK. Preserve the
            # snapshot declaration too so the contract compiler can detect a
            # disagreement rather than silently selecting the DDL reference.
            self.record_declarations(name, snapshot_fields, (), (), from_model=True)
            # Enrichment can introduce declared snapshot references on a
            # physical DDL field; keep them alongside its own declarations.
            self.record_declarations(name, effective_fields, (), model_grain and [{
                "columns": model_grain, "kind": "model_bk", "nulls": "distinct"}] or (), from_model=True)

    def record_declarations(self, name, fields=(), fk_groups=(), key_groups=(), *, from_model=False):
        """Retain only bounded, scalar metadata; defaults/comments are excluded."""
        if not isinstance(fk_groups, (list, tuple)) or not isinstance(key_groups, (list, tuple)):
            raise AnonymizerError("Некорректный реестр деклараций таблицы.")
        previous = self.declarations.get(name, {"fields": [], "fk_groups": [], "key_groups": []})
        record = {key: list(previous[key]) for key in ("fields", "fk_groups", "key_groups")}
        source = "model" if from_model else "input"
        cost = self._declaration_costs.get(name, 512 + sum(len(part) * 4 for part in name))
        previous_cost = self._declaration_costs.get(name, 0)

        def append(key, item):
            nonlocal cost
            if item in record[key]:
                return
            cost += 128 + len(json.dumps(item, ensure_ascii=False)) * 4
            if self._declaration_bytes - previous_cost + cost + self._input_metadata_used > MAX_INPUT_METADATA:
                raise InputLimitError("Превышен общий лимит реестра деклараций таблиц.")
            record[key].append(item)

        for field in fields:
            item = {key: field[key] for key in ("name", "type", "sql_type", "size", "nullable", "source_pk", "collation_declared")
                    if key in field and isinstance(field[key], (str, int, bool, type(None)))}
            item["origin"] = source
            append("fields", item)
            if from_model and field["name"] in SYSTEM and "PK" in (field.get("keys") or ()):
                append("key_groups", {"columns": [field["name"]], "kind": "pk", "nulls": "distinct"})
            fk = field.get("fk")
            if isinstance(fk, dict) and isinstance(fk.get("table"), str) and isinstance(fk.get("field"), str):
                group = {"columns": [field["name"]], "target_schema": fk.get("schema", name[0]),
                         "target_table": fk["table"], "target_columns": [fk["field"]], "match": "simple"}
                # A table-level composite has one declaration, not an
                # additional fabricated single-column FK for each component.
                covered = False
                for declaration in [*record["fk_groups"], *fk_groups]:
                    if not isinstance(declaration, dict) or field["name"] not in declaration.get("columns", ()):
                        continue
                    index = declaration["columns"].index(field["name"])
                    targets = declaration.get("target_columns", ())
                    if (index < len(targets) and targets[index] == fk["field"]
                            and declaration.get("target_table") == fk["table"]
                            and declaration.get("target_schema", name[0]) == fk.get("schema", name[0])):
                        covered = True
                        break
                if not covered:
                    append("fk_groups", group)
        for key, groups in (("fk_groups", fk_groups), ("key_groups", key_groups)):
            if not isinstance(groups, (list, tuple)):
                raise AnonymizerError("Некорректный реестр деклараций таблицы.")
            for group in groups:
                if not isinstance(group, dict):
                    raise AnonymizerError("Некорректный реестр деклараций таблицы.")
                allowed = ("columns", "target_columns", "target_schema", "target_table", "match") if key == "fk_groups" else ("columns", "kind", "nulls")
                item = {}
                for attr in allowed:
                    value = group.get(attr)
                    if value is None:
                        continue
                    if attr in {"columns", "target_columns"}:
                        if not isinstance(value, (list, tuple)) or any(not isinstance(col, str) for col in value):
                            raise AnonymizerError("Некорректный реестр деклараций таблицы.")
                        item[attr] = list(value)
                    elif isinstance(value, str):
                        item[attr] = value
                    else:
                        raise AnonymizerError("Некорректный реестр деклараций таблицы.")
                append(key, item)
        self._declaration_bytes += cost - previous_cost
        self._declaration_costs[name] = cost
        self.declarations[name] = record

    def note_input_columns(self, name, columns):
        """The header is physical input, even when a model adds absent fields."""
        if name in self.tables:
            self.tables[name]["physical_columns"] = set(columns)

    def _reserve_input_metadata(self, name, fields):
        # Include dictionary/list/string overhead conservatively. This protects
        # the complete retained catalog, not just one table or one worksheet.
        cost = 512 + sum(len(part) * 4 for part in name)
        for field in fields:
            if any(field.get(key) is not None and not isinstance(field.get(key), (str, int, bool))
                   for key in ("name", "type", "sql_type", "size")):
                raise AnonymizerError("Некорректные метаданные поля входной таблицы.")
            cost += 1024 + sum(len(str(field.get(key, ""))) * 4
                               for key in ("name", "type", "sql_type", "size"))
        previous = self._input_metadata_costs.get(name, 0)
        if self._input_metadata_used - previous + cost + self._declaration_bytes > MAX_INPUT_METADATA:
            raise InputLimitError("Превышен общий лимит структуры таблиц без эталона.")
        self._input_metadata_used += cost - previous
        self._input_metadata_costs[name] = cost

    def _release_input_metadata(self, name):
        self._input_metadata_used -= self._input_metadata_costs.pop(name, 0)

    def _reserve_input_drop(self, name, reason):
        # A dropped table still retains a name in both a dict and a set, plus a
        # display name/reason in the report list. Replacing the live-table
        # reservation with this tombstone prevents skip streams from evading
        # the catalog limit by repeatedly defining and dropping new tables.
        cost = 1024 + sum(len(part) * 12 for part in name) + len(reason) * 4
        previous = self._input_metadata_costs.get(name, 0)
        if self._input_metadata_used - previous + cost + self._declaration_bytes > MAX_INPUT_METADATA:
            raise InputLimitError("Превышен общий лимит структуры таблиц без эталона.")
        self._input_metadata_used += cost - previous
        self._input_metadata_costs[name] = cost

    def _effective_field(self, table, field):
        result = self._input_field(field) if self.bypass_model else self.model.enrich(table, field)
        result.pop("replacement_length", None)  # Never trust a limit supplied by a manifest.
        # Keep the physical length for source validation and export. Only
        # generated text must also fit the corresponding snapshot column.
        if result["type"] == "TEXT" and result["name"] not in SYSTEM:
            known = self.model.field(table.casefold(), result["name"].casefold())
            if known and known["type"] == "TEXT" and str(known.get("size")).isdigit():
                limit = int(known["size"])
                if limit and (not result.get("length") or limit < result["length"]):
                    result["replacement_length"] = limit
        return result

    @staticmethod
    def _input_field(field):
        # A manifest may contain arbitrary nested attributes. Retain only the
        # scalar input schema actually used here, so the catalog byte budget
        # cannot be bypassed by descriptions or another unaccounted payload.
        result = {key: field[key] for key in ("name", "type", "sql_type", "size", "nullable", "collation_declared") if key in field}
        result.setdefault("nullable", True)
        if type(result["nullable"]) is not bool:
            raise AnonymizerError("Некорректная обязательность поля входной таблицы.")
        result.update(keys=[], fk=None)
        if "sql_type" in field:
            if not isinstance(field["sql_type"], str):
                raise AnonymizerError("Некорректный тип поля входной таблицы.")
            safe, kind, length = physical_type(field["sql_type"])
            result.update(sql_type=safe, type=kind, length=length)
        else:
            if result.get("type") not in {"TEXT", "NUMBER", "INTEGER", "BOOLEAN", "DATE", "DATE_TIME", "TIME", "UUID", "JSONB"}:
                raise AnonymizerError("Неподдерживаемый тип поля входной таблицы.")
            if result.get("size") is not None:
                if isinstance(result["size"], bool) or not isinstance(result["size"], (str, int)):
                    raise AnonymizerError("Некорректный размер поля входной таблицы.")
                result["size"] = str(result["size"])
            safe, _, length = physical_type(sql_type(result))
            result.update(sql_type=safe, length=length)
        return system_field(result)

    def define_input(self, name, columns):
        """Define only the submitted header; never add fields from the snapshot."""
        if not self.bypass_model:
            raise AnonymizerError("Режим обхода эталона не включён.")
        state = InputInference(name[1], columns, text_columns=(col for table, col in self._input_text_hints
                                                             if table == name[1]))
        self.define(name, state.fields())
        if name in self.tables:
            self._input_inference[name] = state

    def input_text_column(self, name, index):
        """Zero-based physical header index; no per-row hint expansion."""
        state = self._input_inference.get(name)
        return state is not None and index in state.text_codes

    def observe_input(self, name, row_values, native_types=None):
        state = self._input_inference.get(name)
        if state is not None:
            # Infer external comma decimals before storing them, so every
            # downstream numeric comparator/exporter receives the same exact
            # dot spelling. Do not reinterpret other native XLSX text codes.
            for index, (column, value) in enumerate(zip(state.columns, row_values)):
                if column in SYSTEM or index in state.text_codes or value is None or "," not in value:
                    continue
                normalized = normalize_decimal_comma(value)
                if normalized != value and inferred_type(normalized) == "NUMBER":
                    if native_types is not None and native_types[index] not in {None, "TEXT", "NUMBER"}:
                        continue
                    row_values[index] = normalized
                    if native_types is not None:
                        native_types[index] = "NUMBER"
            state.observe(row_values, native_types)

    def finish_input(self, name, check=lambda: None):
        """Finish inference and normalize numeric blanks through the disk spool."""
        state = self._input_inference.pop(name, None)
        if state is None or name not in self.tables:
            return
        check()
        table = self.tables[name]
        fields = state.fields()
        self._reserve_input_metadata(name, fields)
        table["fields"] = [self._effective_field(name[1], field) for field in fields]
        self.record_declarations(name, fields)
        # These columns contain only NULL, not even an explicit empty TEXT.
        # Keep their type unknown (TEXT), but allow readable empty CSV cells
        # with an explicit per-column NULL declaration in the manifest.
        table["csv_empty_null_columns"] = frozenset(column for column, kind, empty in
            zip(state.columns, state.types, state.empty)
            if column not in SYSTEM and kind is None and not empty)
        table["inferred_null_only_columns"] = table["csv_empty_null_columns"]
        typed_blanks = {index for index, (kind, empty) in enumerate(zip(state.types, state.empty))
                        if kind is not None and kind != "TEXT" and empty}
        if typed_blanks:
            self.flush()
            # No fetchall/update batch proportional to the input: each row is
            # bounded by the reader's field/row limit and released immediately.
            cursor = self.db.execute("SELECT id,body FROM rows WHERE tid=? ORDER BY id", (table["id"],))
            for row_id, encoded in cursor:
                check()
                values = json.loads(encoded)
                changed = False
                for index in typed_blanks:
                    if values[index] == "":
                        values[index], changed = None, True
                if changed:
                    self.db.execute("UPDATE rows SET body=? WHERE id=?", (json.dumps(values, ensure_ascii=False), row_id))
            self.db.commit()

    def finish_import(self):
        """SQL ALTER may append constraints after define; bypass never uses them."""
        if self.bypass_model:
            if self._input_inference:
                raise AnonymizerError("Не завершено определение типов таблицы без эталона.")
            for table in self.tables.values():
                table["fk_groups"], table["key_groups"] = [], []
                for field in table["fields"]:
                    field["keys"], field["fk"] = [], None
        # SQL ALTER can restore constraints after initial field normalization.
        # A group with an audit component is skipped whole, never shortened.
        for table in self.tables.values():
            table["fields"] = [system_field(field) for field in table["fields"]]
            table["key_groups"] = [group for group in table.get("key_groups", ())
                                   if not SYSTEM.intersection(group["columns"])]
            table["fk_groups"] = [group for group in table.get("fk_groups", ())
                                  if not SYSTEM.intersection(group["columns"])
                                  and not SYSTEM.intersection(group["target_columns"])]
            for field in table["fields"]:
                if field.get("fk") and field["fk"]["field"] in SYSTEM:
                    field["fk"] = None

    @staticmethod
    def _normalize_keys(name, fields, key_groups):
        """Single writer contract for key groups; manifest input is untrusted."""
        if not isinstance(key_groups, (list, tuple)):
            raise AnonymizerError(f"Таблица {name[1]}: некорректная группа PK/UNIQUE.")
        known = {f["name"] for f in fields}
        groups = []
        for group in key_groups:
            if not isinstance(group, dict):
                raise AnonymizerError(f"Таблица {name[1]}: некорректная группа PK/UNIQUE.")
            columns = group.get("columns")
            if (not isinstance(columns, list) or not columns
                    or any(not isinstance(c, str) for c in columns)
                    or len(set(columns)) != len(columns)
                    or any(c not in known for c in columns)
                    or group.get("kind") not in {"pk", "unique"}):
                raise AnonymizerError(f"Таблица {name[1]}: некорректная группа PK/UNIQUE.")
            nulls = group.get("nulls", "distinct")
            if nulls not in {"distinct", "not distinct"}:
                raise AnonymizerError(f"Таблица {name[1]}: некорректное уточнение NULLS.")
            descriptor = {"columns": list(columns), "kind": group["kind"], "nulls": nulls}
            if descriptor not in groups:
                groups.append(descriptor)
        return groups

    @staticmethod
    def _normalize_groups(name, fields, fk_groups):
        """Single writer contract for the composite FK catalog; manifest input is untrusted."""
        if not isinstance(fk_groups, (list, tuple)):
            raise AnonymizerError(f"Таблица {name[1]}: некорректная группа FOREIGN KEY.")
        known = {f["name"] for f in fields}
        groups = []
        for group in fk_groups:
            if not isinstance(group, dict):
                raise AnonymizerError(f"Таблица {name[1]}: некорректная группа FOREIGN KEY.")
            columns, targets = group.get("columns"), group.get("target_columns")
            if (not isinstance(columns, list) or not isinstance(targets, list) or not columns
                    or len(columns) != len(targets)
                    or any(not isinstance(c, str) for c in columns + targets)
                    or len(set(columns)) != len(columns)
                    or any(c not in known for c in columns)):
                raise AnonymizerError(f"Таблица {name[1]}: некорректная группа FOREIGN KEY.")
            target_name = (group.get("target_schema"), group.get("target_table"))
            if any(not isinstance(n, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9$]{0,62}", n) for n in target_name):
                raise AnonymizerError("Некорректное имя схемы, таблицы или колонки. Поддерживаются технические имена SNP.")
            if group.get("match", "simple") != "simple":
                raise AnonymizerError("MATCH FULL/PARTIAL не поддерживается; переизвлеките данные или уберите MATCH")
            descriptor = {"columns": list(columns), "target_schema": target_name[0], "target_table": target_name[1],
                          "target_columns": list(targets), "match": "simple"}
            if descriptor not in groups:  # CREATE + ALTER can restate the same constraint
                groups.append(descriptor)
        return groups

    def columns(self, name):
        if name not in self.tables:
            if self.bypass_model:
                raise AnonymizerError(f"Таблица {name[1]}: без эталона требуется DDL или заголовок CSV/XLSX.")
            raise AnonymizerError(f"Таблица {name[1]}: нет DDL и списка колонок.")
        return [f["name"] for f in self.tables[name]["fields"]]

    def ensure(self, name, columns):
        """Validates data columns against the table and returns the kept list.

        Columns absent from the model/DDL are dropped (recorded in
        dropped_columns, warned in the journal) — they are not published
        because no anonymization rule exists for them. An empty intersection
        means the data does not belong to this table and blocks processing.
        """
        if not columns or len(set(columns)) != len(columns):
            raise AnonymizerError(f"Таблица {name[1]}: пустые или повторяющиеся колонки.")
        if name in self._dropped_names:
            return []  # отброшенная таблица: колонок к обработке нет
        if name not in self.tables:
            if self.bypass_model:
                raise AnonymizerError(f"Таблица {name[1]}: без эталона требуется DDL или заголовок CSV/XLSX.")
            if name[1] in self.model.tables:
                # Data-only вход (как CSV): структура — полная таблица модели;
                # входные колонки отфильтруются ниже, BK-проверка — по эталону.
                self.define(name, self.model.fields(name[1]), from_model=True)
            else:
                fields = []
                for col in columns:
                    field = self.model.field(name[1], col)
                    if not field and col in {"sys_id", "change_author", "update_date_time"}:
                        field = {"name": col, "type": {"sys_id": "INTEGER", "change_author": "UUID", "update_date_time": "DATE_TIME"}[col], "nullable": True}
                    if not field:
                        self.dropped_columns.append((f"{name[0]}.{name[1]}", col))
                        continue
                    fields.append(field)
                if not fields:
                    raise AnonymizerError(f"Таблица {name[1]}: ни одна колонка данных не совпала с моделью; данные не относятся к этой таблице.")
                self.define(name, fields)
        available = self.columns(name)
        if self.tables[name].get("from_model"):
            self.tables[name]["physical_columns"].update(columns)
        if self.bypass_model and set(columns) - set(available):
            raise AnonymizerError(f"Таблица {name[1]}: колонки входа отсутствуют в его структуре.")
        kept = [col for col in columns if col in available]
        for col in columns:
            if col not in available:
                self.dropped_columns.append((f"{name[0]}.{name[1]}", col))
        if not kept:
            raise AnonymizerError(f"Таблица {name[1]}: ни одна колонка данных не совпала с DDL/моделью; данные не относятся к этой таблице.")
        # Идентичность по бизнес-ключам: структура из модели (CSV без manifest,
        # data-only SQL), а вход не содержит всех BK-полей эталона — таблица не
        # опознана; пропускаем целиком с причиной, это не ошибка прогона.
        if self.tables[name].get("from_model"):
            bk = [f["name"] for f in self.tables[name]["fields"] if "BK" in (f.get("keys") or [])]
            missing_bk = [col for col in bk if col not in columns]
            if missing_bk:
                self.drop_table(name, f"не совпадает по бизнес-ключам модели: отсутствуют {', '.join(missing_bk)}")
                return []
        return kept

    def add_row(self, name, columns, row):
        table = self.tables.get(name)
        if table is None:
            return  # таблица отброшена в skip-режиме
        values = dict(zip(columns, row, strict=True))
        body = [values.get(f["name"]) for f in table["fields"]]
        for f, value in zip(table["fields"], body):
            if value is not None:
                table["nonnull_columns"].add(f["name"])
            if value is None and not f.get("nullable", True) and f["name"] not in SYSTEM:
                raise AnonymizerError(f"Таблица {name[1]}, колонка {f['name']}: NULL в обязательном поле или пропущен DEFAULT.")
        encoded = json.dumps(body, ensure_ascii=False)
        self.batch.append((table["id"], encoded))
        self.batch_bytes += len(encoded) * 4
        self.count += 1
        table["rows"] += 1
        if len(self.batch) >= 1000 or self.batch_bytes >= 4 * 1024 * 1024:
            self.flush()

    def flush(self):
        if self.batch:
            self.db.executemany("INSERT INTO rows(tid,body) VALUES (?,?)", self.batch)
            self.batch.clear()
            self.batch_bytes = 0
            self.db.commit()

    def drop_table(self, name, reason):
        """Убирает таблицу из обработки (skip-режим): спул, структура, счётчик.

        Решение окончательно: последующие define/ensure для этой таблицы
        игнорируются, чтобы поздний CREATE/INSERT не воскресил отброшенное.
        """
        self.flush()  # незакоммиченный батч мог уже содержать строки таблицы
        record = self.declarations.get(name)
        dropped_record = None
        dropped_cost = 0
        old_cost = self._declaration_costs.get(name, 0)
        if record and (record["fk_groups"] or record["key_groups"]):
            # A skipped table needs its constraints for coverage, not its full
            # field catalogue. Keep only bounded diagnostic declarations.
            dropped_record = {"fields": [], "fk_groups": record["fk_groups"], "key_groups": record["key_groups"]}
            dropped_cost = 512 + sum(len(part) * 4 for part in name) + sum(
                128 + len(json.dumps(group, ensure_ascii=False)) * 4
                for key in ("fk_groups", "key_groups") for group in dropped_record[key])
        if name not in self._dropped_names:
            # Reserve before removing fields or retaining another diagnostic;
            # failure leaves the prior catalog accounting intact.
            self._declaration_bytes += dropped_cost - old_cost
            try:
                self._reserve_input_drop(name, reason)
            except BaseException:
                self._declaration_bytes += old_cost - dropped_cost
                raise
        else:
            self._declaration_bytes += dropped_cost - old_cost
        if dropped_record is None:
            self.declarations.pop(name, None)
            self._declaration_costs.pop(name, None)
        else:
            self.declarations[name] = dropped_record
            self._declaration_costs[name] = dropped_cost
        data = self.tables.pop(name, None)
        self._input_inference.pop(name, None)
        if data is not None:
            self.db.execute("DELETE FROM rows WHERE tid=?", (data["id"],))
            self.count -= data["rows"]
        if name not in self._dropped_names:
            self._dropped_names.add(name)
            self.dropped_tables.append((f"{name[0]}.{name[1]}", reason))

    def rows(self, tid):
        self.flush()
        cursor = self.db.execute("SELECT body FROM rows WHERE tid=? ORDER BY id", (tid,))
        for (body,) in cursor:
            yield json.loads(body)

    def rows_with_ids(self, tid):
        self.flush()
        cursor = self.db.execute("SELECT id,body FROM rows WHERE tid=? ORDER BY id", (tid,))
        for row_id, body in cursor:
            yield row_id, json.loads(body)

    def close(self):
        self.db.close()

    def root(self, schema, table, column):
        if self.bypass_model:
            return schema, table, column
        seen = set()
        while (schema, table, column) not in seen:
            seen.add((schema, table, column))
            if column in SYSTEM:
                return schema, table, column
            field = next((f for f in self.tables.get((schema, table), {}).get("fields", []) if f["name"] == column), None)
            if field and field.get("fk") and field["fk"]["field"] not in SYSTEM:
                fk = field["fk"]
                target = fk.get("schema", schema), fk["table"], fk["field"]
                if target == (schema, table, column):
                    return target
                schema, table, column = target
            else:
                root = self.model.root(table, column)
                return schema, *root
        raise AnonymizerError("Цикл ссылок между полями. Нужен исправленный профиль модели.")

    def field(self, schema, table, column):
        field = next((f for f in self.tables.get((schema, table), {}).get("fields", []) if f["name"] == column), None)
        return field if self.bypass_model else field or self.model.field(table, column)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
