"""Synthetic-only PG input tests. Real tests require an explicitly opted-in local cluster."""
import json
import os
import secrets
import threading
import time
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import psycopg2
import pytest

from anonymizer import pg_reader as pg
from anonymizer.errors import AnonymizerError, Cancelled
from anonymizer.metadata import Model
from anonymizer.pipeline import Options, PgOptions, run


def test_chunks_are_bounded_and_lossless(monkeypatch):
    collected = []
    store = SimpleNamespace(count=1, add_row=lambda name, cols, row: collected.append(row))
    sink = pg.CopySink(store, ("public_1", "x"), ("a", "b", "c"), lambda: None, lambda: None)
    for byte in "Ж\\tX\\nY\t\\N\t\\\\N\n".encode():
        sink.write(bytes([byte]))
    assert collected == [["Ж\tX\nY", None, "\\N"]]
    monkeypatch.setattr(pg, "MAX_FIELD", 3)
    with pytest.raises(AnonymizerError):
        sink.write(b"abcd")


@pytest.mark.parametrize("schema,table", [("public", "item"), ("public_2.foo", "item"),
                                          ("public_4", "sp_tt_x"), ("public_1", "x;select")])
def test_fail_before_connection(schema, table):
    src = pg.PgSource("localhost", 5432, "Data", "reader", "SYN_SECRET", schema, (table,))
    assert "SYN_SECRET" not in repr(src)
    with pytest.raises(AnonymizerError):
        pg.validate(src)


def test_dependency_cycle_and_missing():
    def table(*parents):
        return pg.Table(1, 0, "", frozenset(parents), frozenset())
    tables = {"a": table("b"), "b": table("a", "c"), "c": table("missing")}
    assert pg.dependencies(tables, {"a"}, Model()) == ({"b", "c"}, {"missing"})
    tables.update(child=table("parent"), parent=table())
    order = pg._ordered(tables, ("a", "child", "parent", "b", "c"))
    assert order.index("parent") < order.index("child")
    profile = {"relations": [{"source": {"members": [{"table": "parent"}]},
                              "target": {"members": [{"table": "a"}]}}]}
    assert pg.dependencies(tables, {"child"}, Model(), profile) == ({"parent", "a", "b", "c"}, {"missing"})


def test_failed_connection_hides_details(monkeypatch):
    def failure(**kwargs):
        raise psycopg2.OperationalError("SYN_SECRET")
    monkeypatch.setattr(psycopg2, "connect", failure)
    with pytest.raises(AnonymizerError) as exc:
        pg.versions(pg.PgSource("localhost", 5432, "Data", "reader", "SYN_SECRET"))
    assert "SYN_SECRET" not in str(exc.value)


@pytest.fixture()
def dataset():
    if os.getenv("SNP_TEST_SOURCE") != "1":
        pytest.skip("Не задан изолированный тестовый PostgreSQL")
    schema = f"public_{secrets.randbits(42)}"
    target = "destination_" + schema[7:]
    src = pg.PgSource("127.0.0.1", int(os.environ["SNP_PG_PORT"]), os.environ["SNP_PG_DB"],
                      os.environ["SNP_PG_USER"], os.environ["PGPASSWORD"], schema, ("parent", "child"))
    with closing(psycopg2.connect(host=src.host, port=src.port, dbname=src.dbname, user=src.user)) as db:
        with db, db.cursor() as c:
            c.execute(f"""CREATE SCHEMA {schema};
                CREATE SCHEMA {target};
                CREATE TABLE {schema}.parent(code varchar(8), site text, PRIMARY KEY (code,site));
                CREATE TABLE {schema}.child(code varchar(8), site text, qty numeric(30,12), day date,
                    sys_id bigint, note text, FOREIGN KEY(code,site) REFERENCES {schema}.parent(code,site));
                INSERT INTO {schema}.parent VALUES ('SYN_A','SYN_B');
                INSERT INTO {schema}.child VALUES ('SYN_A','SYN_B',1.123456789012,'2025-01-02',999,NULL);
                CREATE TABLE {schema}.empty(x text);
                CREATE TABLE {schema}.abc_config(x text);
                CREATE VIEW {schema}.shadow AS SELECT * FROM {schema}.child;
                CREATE TABLE {target}.parent(LIKE {schema}.parent);
                ALTER TABLE {target}.parent ADD PRIMARY KEY(code,site);
                CREATE TABLE {target}.child(LIKE {schema}.child,
                    FOREIGN KEY(code,site) REFERENCES {target}.parent(code,site));
                CREATE TABLE {schema}.limited(x text);
                ALTER TABLE {schema}.limited ENABLE ROW LEVEL SECURITY;
                CREATE TABLE {target}.outside(key text PRIMARY KEY);
                CREATE TABLE {schema}.edge(code text REFERENCES {target}.outside);
                CREATE TABLE {schema}.unsupported(data bytea);
                ANALYZE {schema}.parent;""")
        try:
            yield src, db, target
        finally:
            with db, db.cursor() as c:
                c.execute(f"DROP SCHEMA {schema} CASCADE")
                c.execute(f"DROP SCHEMA {target} CASCADE")


def test_catalog_snapshot_and_copy(dataset, tmp_path):
    src, db, target = dataset
    assert src.schema in pg.versions(src)
    tables = pg.catalog(src)
    assert tables["parent"].estimate == 1
    assert not {"shadow", "abc_config", "outside", "limited"}.intersection(tables)
    assert pg.dependencies(tables, ["child", "edge"], Model()) == ({"parent"}, {"outside (внешний FK)"})
    with pg._snapshot(src) as cur:
        cur.execute("SHOW row_security")
        assert cur.fetchone()[0] == "off"
        cur.execute("SHOW transaction_read_only")
        assert cur.fetchone()[0] == "on"
        cur.execute("SHOW transaction_isolation")
        assert cur.fetchone()[0] == "repeatable read"
    target_pg = PgOptions(src.host, src.port, src.dbname, src.user, src.password, target)
    opts = Options(None, tmp_path/"out", tmp_path/"local.snpanon", source_pg=replace(src, tables=("child", "parent")), pg=target_pg)
    with pytest.raises(AnonymizerError, match="исходную"):
        run(replace(opts, pg=replace(target_pg, schema=src.schema)))
    with pytest.raises(Cancelled):
        run(replace(opts, confirm_pg=lambda pg, tables: False))
    result = run(opts)
    assert result["rows"] == 2 and result["relationships_checked"] and result["keys_checked"]
    leaked = any(v in json.dumps(result) for v in (src.password, src.schema))
    assert not leaked
    with db, db.cursor() as c:
        c.execute(f"SELECT code,site,qty::text,day::text,sys_id,note FROM {target}.child")
        row = c.fetchone()
        assert row[0] != "SYN_A" and row[1] != "SYN_B"
        assert row[2:] == ("1.123456789012", "2025-01-02", None, None)
        c.execute(f"SELECT code,site FROM {target}.parent")
        assert c.fetchone() == row[:2]
        c.execute(f"SELECT sys_id FROM {src.schema}.child")
        assert c.fetchone()[0] == 999
    sql = tmp_path/"equivalent.sql"
    sql.write_text(f"""CREATE TABLE {src.schema}.parent(code varchar(8), site text, PRIMARY KEY(code,site));
        CREATE TABLE {src.schema}.child(code varchar(8),site text,qty numeric(30,12),day date,sys_id bigint,note text,
            FOREIGN KEY(code,site) REFERENCES {src.schema}.parent(code,site));
        INSERT INTO {src.schema}.parent VALUES ('SYN_A','SYN_B');
        INSERT INTO {src.schema}.child VALUES ('SYN_A','SYN_B',1.123456789012,'2025-01-02',999,NULL);""")
    other = run(Options(sql, tmp_path/"files", tmp_path/"other.snpanon"))
    assert result["output_values_sha256"] == other["output_values_sha256"]


def test_read_only_selected_no_master_and_cancel(dataset, tmp_path):
    src, db, _ = dataset
    opts = Options(None, tmp_path/"out", tmp_path/"project.snpanon", bypass_model=True,
                   source_pg=replace(src, tables=("child", "empty")))
    result = run(opts)
    assert result["rows"] == 1 and result["tables"] == 2
    for table in ("shadow", "outside", "unsupported", "empty"):
        with pytest.raises(AnonymizerError):
            run(replace(opts, output=tmp_path/table, source_pg=replace(src, tables=(table,))))
        assert not (tmp_path/table).exists()
    cancel = threading.Event()
    with db.cursor() as cur:
        cur.execute(f"LOCK TABLE {src.schema}.child IN ACCESS EXCLUSIVE MODE")
        timer = threading.Timer(.5, cancel.set)
        timer.start()
        start = time.monotonic()
        try:
            with pytest.raises(Cancelled):
                run(replace(opts, output=tmp_path/"cancel"), cancel=cancel)
            assert time.monotonic()-start < 8
        finally:
            timer.cancel()
            db.rollback()
    assert not (tmp_path/"cancel").exists()


def test_selection_dialog_and_processing(tk_root, dataset, tmp_path, monkeypatch):
    from anonymizer import gui
    from anonymizer.pg_picker import SourceDialog
    src, _, _ = dataset
    for child in tk_root.winfo_children():
        child.destroy()
    app = gui.Application(tk_root)
    app.source_mode.set("PostgreSQL")
    app.switch_source()
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args, **kw: errors.append(args))
    dlg = SourceDialog(app)
    for key, var in dlg.values.items():
        var.set(str(getattr(src, key)))

    def pump(done):
        end = time.monotonic()+25
        while not done() and time.monotonic()<end:
            tk_root.update()
            time.sleep(.01)
        assert done()

    dlg.connect()
    pump(lambda: not dlg.busy)
    assert src.schema in dlg.combo["values"]
    dlg.version.set(src.schema)
    dlg.load()
    pump(lambda: not dlg.busy)
    dlg.search.set("child")
    assert [r.key for r in dlg.grid.rows] == ["child"]
    dlg.toggle("child")
    assert dlg.related == {"parent"}
    dlg.all()
    assert dlg.selected == set(dlg.tables)
    dlg.clear()
    assert not dlg.selected
    dlg.toggle("child")
    from tkinter import Toplevel, ttk
    dlg.include()
    tk_root.update()
    preview = next(w for w in dlg.window.winfo_children() if isinstance(w, Toplevel))
    buttons = [w for frame in preview.winfo_children() for w in frame.winfo_children()
               if isinstance(w, ttk.Button)]
    next(b for b in buttons if b.cget("text") == "Добавить").invoke()
    assert dlg.selected == {"child", "parent"} and not dlg.related
    dlg.search.set("")
    assert {r.key for r in dlg.grid.rows if r.status == "chosen"} == {"parent", "child"}
    assert dlg.grid.header_state == "partial"
    dlg.accept()
    app.output.set(str(tmp_path/"out"))
    app.project.set(str(tmp_path/"project.snpanon"))
    app.start()
    pump(lambda: not app.running)
    assert not errors and (tmp_path/"out/dump.sql").exists() and not (tmp_path/"out/inserts.sql").exists()


def test_connection_lost_during_copy(dataset, tmp_path, monkeypatch):
    src, _, _ = dataset
    original = pg._define

    def disconnect(cur, *args):
        fields = original(cur, *args)
        cur.connection.close()
        return fields

    monkeypatch.setattr(pg, "_define", disconnect)
    with pytest.raises(AnonymizerError, match="PostgreSQL"):
        run(Options(None, tmp_path/"out", tmp_path/"local.snpanon", source_pg=src))
    assert not (tmp_path/"out").exists()


def test_exe_source(dataset, tmp_path):
    import subprocess
    exe = os.getenv("SNP_SOURCE_EXE")
    if not exe:
        pytest.skip("Не задан EXE")
    src, _, _ = dataset
    out = tmp_path / "out"
    subprocess.run([exe, "--source-pg-host", src.host, "--source-pg-port", str(src.port),
                    "--source-pg-db", src.dbname, "--source-pg-user", src.user,
                    "--source-pg-schema", src.schema, "--source-pg-table", "child",
                    "--source-pg-table", "parent", "--output", str(out),
                    "--project", str(tmp_path / "exe.snpanon"), "--formats", "csv", "dump"],
                   check=True, timeout=90, env={**os.environ, "PATH": os.environ["SystemRoot"] + "/System32",
                                               "SNP_SOURCE_PG_PASSWORD": src.password})
    assert (out / "dump.sql").exists() and not (out / "inserts.sql").exists()
