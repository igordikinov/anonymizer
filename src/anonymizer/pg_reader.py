"""Read physical version tables from a single PostgreSQL snapshot."""
from __future__ import annotations

import json
import re
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from importlib.resources import files

from .errors import AnonymizerError, Cancelled
from .metadata import Model, SYSTEM, physical_type, quote
from .pg_loader import CONNECT_TIMEOUT, valid_name
from .sql_reader import MAX_FIELD, decode_escape
from .store import Store

MAX_TABLES = 10000
MAX_EDGES = 50000


@dataclass(frozen=True)
class PgSource:
    host: str
    port: int
    dbname: str
    user: str
    password: str = field(repr=False)
    schema: str = ""
    tables: tuple[str, ...] = ()


@dataclass(frozen=True)
class Table:
    oid: int
    estimate: int
    title: str
    parents: frozenset[str]
    external: frozenset[str]


def validate(source, *, selection=True):
    if not all((source.host, source.dbname, source.user)) or not 1 <= source.port <= 65535:
        raise AnonymizerError("Проверьте хост, порт, имя базы и пользователя источника.")
    if selection:
        if not re.fullmatch(r"public_[0-9]{1,56}", source.schema):
            raise AnonymizerError("Выберите схему версии public_<ID>.")
        if (not source.tables or len(source.tables) > MAX_TABLES or len(set(source.tables)) != len(source.tables)
                or any(not valid_name(t) or Store.exclusion_reason(t) for t in source.tables)):
            raise AnonymizerError("Выберите допустимые таблицы версии без повторений.")


@contextmanager
def _snapshot(source, cancel=None):
    import psycopg2
    validate(source, selection=False)
    conn = watcher = None
    stop = threading.Event()

    def interrupt():
        while not stop.wait(.1):
            if cancel.is_set():
                with suppress(psycopg2.Error):
                    conn.cancel()
                return

    try:
        conn = psycopg2.connect(host=source.host, port=source.port, dbname=source.dbname,
                                user=source.user, password=source.password, connect_timeout=CONNECT_TIMEOUT,
                                application_name="snp-anonymizer-reader", client_encoding="UTF8", options="-c search_path=pg_catalog")
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True, autocommit=False)
        if cancel is not None:
            if cancel.is_set():
                raise Cancelled("Чтение PostgreSQL отменено.")
            watcher = threading.Thread(target=interrupt, daemon=True)
            watcher.start()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL row_security = off")
            cur.execute("SET LOCAL DateStyle TO 'ISO, YMD'")
            cur.execute("SET LOCAL lock_timeout TO '10s'")
            yield cur
    except (psycopg2.Error, UnicodeError, OSError, ValueError) as error:
        if cancel is not None and cancel.is_set():
            raise Cancelled("Чтение PostgreSQL отменено.") from None
        raise AnonymizerError(f"Ошибка чтения PostgreSQL ({type(error).__name__}). Проверьте подключение, "
                              "доступ к таблицам и структуру версии.") from None
    finally:
        stop.set()
        if watcher:
            watcher.join()
        if conn:
            with suppress(psycopg2.Error):
                conn.rollback()
            conn.close()


def versions(source, cancel=None):
    with _snapshot(source, cancel) as cur:
        cur.execute("""SELECT nspname FROM pg_namespace
                       WHERE nspname ~ '^public_[0-9]+$' AND has_schema_privilege(oid,'USAGE')
                       ORDER BY length(nspname) DESC,nspname DESC LIMIT %s""", (MAX_TABLES+1,))
        if cur.rowcount > MAX_TABLES:
            raise AnonymizerError("Превышен лимит списка версий.")
        return [r[0] for r in cur]


def _catalog(cur, schema):
    if not re.fullmatch(r"public_[0-9]{1,56}", schema):
        raise AnonymizerError("Неверная схема версии.")
    cur.execute("""SELECT c.relname,c.oid,c.reltuples::bigint
                   FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                   WHERE n.nspname=%s AND c.relkind='r' AND NOT c.relispartition AND NOT c.relrowsecurity
                   AND has_schema_privilege(n.oid,'USAGE') AND has_table_privilege(c.oid,'SELECT')
                   ORDER BY c.relname LIMIT %s""", (schema, MAX_TABLES+1))
    if cur.rowcount > MAX_TABLES:
        raise AnonymizerError("Превышен лимит каталога таблиц.")
    items = {t: (oid, count, set(), set()) for t, oid, count in cur
             if valid_name(t) and not Store.exclusion_reason(t)}
    cur.execute("""SELECT c.relname, p.relname, c.relnamespace=p.relnamespace
                   FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
                   JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_class p ON p.oid=k.confrelid
                   WHERE n.nspname=%s AND k.contype='f' LIMIT %s""", (schema, MAX_EDGES+1))
    if cur.rowcount > MAX_EDGES:
        raise AnonymizerError("Превышен лимит связей версии.")
    for child, parent, local in cur:
        if child in items and valid_name(parent):
            items[child][2 if local else 3].add(parent)
    titles = json.loads(files("anonymizer").joinpath("resources/table_titles.json").read_text(encoding="utf8"))
    return {t: Table(oid, count, titles.get(t, ""), frozenset(parents), frozenset(external))
            for t, (oid, count, parents, external) in items.items()}


def catalog(source, cancel=None):
    with _snapshot(source, cancel) as cur:
        return _catalog(cur, source.schema)


def dependencies(tables, selected, model: Model, profile=None):
    """Propose parent tables, never follow a foreign schema or reverse a reference."""
    graph = {t: set(info.parents) for t, info in tables.items()}
    for t, info in tables.items():
        for f in model.tables.get(t, {}).get("fields", ()):
            if f.get("fk") and f["name"] not in SYSTEM:
                graph[t].add(f["fk"]["table"])
    for rel in (profile or {}).get("relations", ()):
        targets = {m["table"] for m in rel["target"]["members"]}
        for member in rel["source"]["members"]:
            if member["table"] in graph:
                graph[member["table"]].update(targets)
    pending = list(selected)
    found, missing = set(), set()
    while pending:
        t = pending.pop()
        if t in found:
            continue
        if t not in tables:
            missing.add(t)
            continue
        found.add(t)
        missing.update(f"{p} (внешний FK)" for p in tables[t].external)
        pending.extend(graph[t] - found)
    return found - set(selected), missing


def _define(cur, store, name, oid):
    cur.execute("""SELECT a.attname, format_type(a.atttypid,a.atttypmod), NOT a.attnotnull,
                          a.attcollation<>t.typcollation, t.typnamespace='pg_catalog'::regnamespace
                   FROM pg_attribute a JOIN pg_type t ON t.oid=a.atttypid
                   WHERE a.attrelid=%s AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum""", (oid,))
    fields = {}
    for col, sql_type, nullable, collated, builtin in cur:
        if not builtin or not valid_name(col):
            raise AnonymizerError(f"Таблица {name[1]} содержит неподдерживаемые колонки.")
        safe, kind, length = physical_type(sql_type)
        fields[col] = dict(name=col, sql_type=safe, type=kind, length=length, nullable=nullable,
                           keys=[], collation_declared=collated)
    cur.execute("""SELECT k.contype,
                    ARRAY(SELECT a.attname FROM unnest(k.conkey) WITH ORDINALITY x(num,pos)
                          JOIN pg_attribute a ON a.attrelid=k.conrelid AND a.attnum=x.num ORDER BY pos),
                    n.nspname,c.relname,
                    ARRAY(SELECT a.attname FROM unnest(k.confkey) WITH ORDINALITY x(num,pos)
                          JOIN pg_attribute a ON a.attrelid=k.confrelid AND a.attnum=x.num ORDER BY pos),
                    k.confmatchtype, COALESCE((to_jsonb(i)->>'indnullsnotdistinct')::boolean,false)
                   FROM pg_constraint k LEFT JOIN pg_class c ON c.oid=k.confrelid
                   LEFT JOIN pg_namespace n ON n.oid=c.relnamespace
                   LEFT JOIN pg_index i ON i.indexrelid=k.conindid
                   WHERE k.conrelid=%s AND k.contype IN ('p','u','f') ORDER BY k.oid LIMIT 4097""", (oid,))
    if cur.rowcount > 4096:
        raise AnonymizerError("Слишком много ограничений таблицы.")
    groups, keys = [], []
    for kind, cols, schema, table, targets, match, nulls in cur:
        if kind in ("p", "u"):
            pk = kind == "p"
            keys.append(dict(columns=cols, kind="pk" if pk else "unique",
                             nulls="not distinct" if nulls else "distinct"))
            for col in cols:
                fields[col]["keys"].append("PK" if pk else "UNIQUE")
                if pk:
                    fields[col]["source_pk"] = True
        else:
            if match != "s" or not all(valid_name(t) for t in (schema, table, *targets)):
                raise AnonymizerError("Неподдерживаемый внешний ключ PostgreSQL.")
            groups.append(dict(columns=cols, target_schema=schema, target_table=table,
                               target_columns=targets, match="simple"))
            if not SYSTEM.intersection(cols + targets):
                for col, target in zip(cols, targets, strict=True):
                    fields[col].setdefault("fk", dict(schema=schema, table=table, field=target))
    store.define(name, list(fields.values()), groups, keys)
    return tuple(fields)


class CopySink:
    """COPY OUT text protocol. Only an incomplete physical line is retained."""
    def __init__(self, store, name, columns, check, progress):
        self.store, self.name, self.columns = store, name, columns
        self.check, self.progress = check, progress
        self.pending = bytearray()
        self.error = None

    def write(self, data):
        try:
            self.check()
            start = 0
            while start < len(data):
                end = data.find(b"\n", start)
                stop = end if end >= 0 else len(data)
                if len(self.pending) + stop - start > MAX_FIELD:
                    raise AnonymizerError("Строка COPY превышает 8 МиБ.")
                self.pending.extend(data[start:stop])
                if end < 0:
                    break
                values = self.pending.decode("utf8").split("\t")
                self.pending.clear()
                if len(values) != len(self.columns):
                    raise AnonymizerError("Неверная ширина строки COPY.")
                row = [None if v == r"\N" else decode_escape(v) if "\\" in v else v for v in values]
                self.store.add_row(self.name, self.columns, row)
                if self.store.count % 1000 == 0:
                    self.check()
                    self.progress()
                start = end + 1
            return len(data)
        except AnonymizerError as error:
            self.error = error
            raise


def _ordered(tables, selected):
    names = set(selected)
    graph = {t: sorted((tables[t].parents & names) - {t}) for t in selected}
    # Postorder keeps parents first even when another branch contains
    # a cycle. Back edges require deferred constraints on the target.
    seen, order = set(), []
    for root in selected:
        stack = [(root, False)]
        while stack:
            name, finished = stack.pop()
            if finished:
                order.append(name)
            elif name not in seen:
                seen.add(name)
                stack.append((name, True))
                stack.extend((parent, False) for parent in reversed(graph[name]))
    return tuple(order)


def _copy_statement(full, columns):
    projection = ", ".join('NULL AS "sys_id"' if c == "sys_id" else quote(c) for c in columns)
    # libpq materializes each COPY record. Reject oversized rows on the
    # server, never filter one out. The sink also limits escaped UTF-8 bytes.
    sizes = [f"coalesce(octet_length({quote(c)}::text),0)" for c in columns if c != "sys_id"]
    size = " + ".join(["0::bigint", *sizes])
    return (f"COPY (SELECT {projection} FROM ONLY {full} "
            f"WHERE 1 / (({size}) <= {MAX_FIELD})::integer = 1) TO STDOUT WITH (FORMAT text, ENCODING 'UTF8')")


def read(source, store, check, progress, cancel=None, target=None):
    validate(source)
    with _snapshot(source, cancel) as cur:
        cur.execute("SELECT current_database()")
        database = cur.fetchone()[0]
        if target and source.schema == target.schema and database == target.dbname:
            raise AnonymizerError("Загрузка в исходную базу и схему запрещена.")
        tables = _catalog(cur, source.schema)
        if set(source.tables) - tables.keys():
            raise AnonymizerError("Таблица отсутствует или недоступна в выбранной версии. Обновите список.")
        started = time.monotonic()
        estimated = sum(max(0, tables[t].estimate) for t in source.tables)
        order = _ordered(tables, source.tables) if target else source.tables
        for index, table in enumerate(order):
            check()
            name = (source.schema, table)
            full = ".".join(map(quote, name))
            cur.execute(f"LOCK TABLE ONLY {full} IN ACCESS SHARE MODE")
            oid = tables[table].oid
            cur.execute("SELECT %s::regclass::oid", (full,))
            if cur.fetchone()[0] != oid:
                raise AnonymizerError("Состав версии изменился. Обновите список.")
            columns = _define(cur, store, name, oid)

            def notify():
                rate = store.count / max(.001, time.monotonic() - started)
                remaining = f" · ≈ {round((estimated-store.count)/rate)} с" if rate and estimated > store.count else ""
                progress("import", min(.99, store.count / estimated) if estimated else index / len(source.tables),
                         f"{table} ({index+1}/{len(source.tables)}) · {store.count:,} строк · {rate:,.0f} строк/с{remaining}")

            notify()
            sink = CopySink(store, name, columns, check, notify)
            try:
                cur.copy_expert(_copy_statement(full, columns), sink)
            except Exception as error:
                check()
                if getattr(error, "pgcode", None) == "22012":
                    raise AnonymizerError("Строка COPY превышает 8 МиБ.") from None
                if sink.error:
                    raise sink.error from None
                raise
            if sink.pending:
                raise AnonymizerError("Незавершённая строка COPY.")
        check()
        progress("import", 1, f"Прочитано строк из PostgreSQL: {store.count:,}")
        return database
