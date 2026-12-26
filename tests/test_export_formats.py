"""Synthetic publication, parallel verification and output selection."""
import itertools
import json
import sqlite3
from contextlib import closing
from threading import Event

import pytest

from anonymizer import integrity
from anonymizer.errors import AnonymizerError, IntegrityError
from anonymizer.exporters import Exporter, FORMATS
from anonymizer.pipeline import Options, run

FILES = {"csv": "csv", "dump": "dump.sql", "inserts": "inserts.sql"}


def assert_rolled_back(path):
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("SELECT COUNT(*) FROM mapping").fetchone()[0] == 0


def job(root, formats, count=3):
    src = root / "data.sql"
    src.write_text("CREATE TABLE public.sample(id integer PRIMARY KEY, sys_id bigint, label text, qty numeric);\n"
                   "COPY public.sample (id,sys_id,label,qty) FROM stdin;\n"
                   + "".join(f"{i}\t{i}\tSYNTHETIC_{i}\t1.2300\n" for i in range(count))
                   + "\\.\n", encoding="utf8")
    return Options(src, root / "out", root / "private.snpanon", formats=formats)


@pytest.mark.parametrize("formats", [c for n in (1, 2, 3) for c in itertools.combinations(FORMATS, n)])
def test_formats_recheck_every_selected_file_and_keys(tmp_path, formats):
    opts = job(tmp_path, formats)
    result = run(opts)
    assert result["export_formats"] == list(formats)
    assert result["keys_checked"] and result["validation"]["preserved_fields_equal"]
    assert {c["id"] for c in result["checks"] if c["kind"] == "export" and c["status"] == "PASS"} == {
        "export:" + f for f in formats}
    assert {k for k, path in FILES.items() if (opts.output / path).exists()} == set(formats)


@pytest.mark.parametrize("formats", [(), ("other",), ("csv",)])
def test_refuse_empty_unknown_and_pg_without_copy(tmp_path, formats):
    opts = job(tmp_path, formats)
    if formats == ("csv",):
        opts.pg = object()
    with pytest.raises(AnonymizerError, match="формат"):
        run(opts)
    assert not opts.project.exists() and not opts.output.exists()


@pytest.mark.parametrize("artifact", FORMATS)
def test_parallel_corruption_is_diagnostic_only(tmp_path, monkeypatch, artifact):
    original = Exporter.close

    def corrupt(self, success):
        original(self, success)
        if success:
            path = self.directory / FILES[artifact]
            if artifact == "csv":
                path = next(path.rglob("*.csv"))
            raw = path.read_bytes()
            assert b"1.2300" in raw
            path.write_bytes(raw.replace(b"1.2300", b"2.2300", 1))

    monkeypatch.setattr(Exporter, "close", corrupt)
    monkeypatch.setattr(integrity, "PARALLEL_ROWS", 1)
    opts = job(tmp_path, FORMATS if artifact == "csv" else ("dump", "inserts"))
    with pytest.raises(IntegrityError):
        run(opts)
    assert [p.name for p in opts.output.iterdir()] == ["report.json"]
    report = json.loads((opts.output / "report.json").read_text(encoding="utf8"))
    assert any(c["id"] == "export:" + artifact and c["status"] == "FAIL" for c in report["checks"])
    assert_rolled_back(opts.project)


def test_cancel_parallel_readback(tmp_path, monkeypatch):
    monkeypatch.setattr(integrity, "PARALLEL_ROWS", 1)
    opts = job(tmp_path, FORMATS, count=2001)
    cancel = Event()

    def progress(stage, amount, message):
        if stage == "verify_exports" and amount > 0:
            cancel.set()

    with pytest.raises(IntegrityError):
        run(opts, progress, cancel)
    assert cancel.is_set()
    assert_rolled_back(opts.project)
    assert [p.name for p in opts.output.iterdir()] == ["report.json"]


def test_gui_pg_requires_copy(tk_root):
    from anonymizer.gui import Application
    for child in tk_root.winfo_children():
        child.destroy()
    app = Application(tk_root)
    assert {k: v.get() for k, v in app.export_formats.items()} == {"csv": True, "dump": True, "inserts": False}
    app.export_formats["dump"].set(False)
    app.pg_enabled.set(True)
    app.pg_toggle()
    assert app.export_formats["dump"].get() and app.dump_control.instate(["disabled"])
    app.pg_enabled.set(False)
    app.pg_toggle()
    assert app.dump_control.instate(["!disabled"])


def test_eta_and_rate_for_transformation(tmp_path, monkeypatch):
    from anonymizer import pipeline
    clock = itertools.count()
    monkeypatch.setattr(pipeline, "monotonic", lambda: next(clock))
    messages = []
    run(job(tmp_path, ("csv",), 1001), lambda stage, _, text: messages.append((stage, text)))
    assert any("строк/с" in text and "этап ещё" in text for stage, text in messages if stage == "transform")


def test_fast_insert_mixed_with_escaped_and_boundary_rows(tmp_path):
    from anonymizer.export_readback import read_sql_output
    from anonymizer.exporters import sql_value
    table = ("public", "sample")
    fields = [{"name": "a"}, {"name": "sys_id"}, {"name": "b"}]
    expected = [["abc", None, None], ["'x\\y\n", None, ""], ["A" * 66000, None, "Ж"], ["", None, "x,y)"]]
    values = ",\n".join(f"({sql_value(a)},{sql_value(b)})" for a, _, b in expected)
    sql = tmp_path / "inserts.sql"
    sql.write_text('BEGIN;\nINSERT INTO "s"."sample" ("a", "b") VALUES\n' + values + ';\nCOMMIT;\n',
                   encoding="utf-8", newline="\n")
    actual = []
    read_sql_output(sql, {table: {"fields": fields}}, {"public": "s"},
                    lambda name, row: actual.append(row), inserts=True)
    assert actual == expected


@pytest.mark.parametrize("bypass", [False, True])
def test_windows_csv_quoted_final_decimal_auto_delimiter(tmp_path, bypass):
    source = tmp_path / "source"
    source.mkdir()
    (source / "item.csv").write_bytes(b'item,volume\r\nSYN_COMMA,"-2476,700000000000000001"\r\n')
    opts = Options(source, tmp_path / "out", tmp_path / "private.snpanon", bypass_model=bypass)
    report = run(opts)
    assert report["rows"] == 1 and report["validation"]["preserved_fields_equal"]
    assert "-2476.700000000000000001" in (opts.output / "dump.sql").read_text(encoding="utf8")
