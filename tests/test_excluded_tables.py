"""Synthetic cases for automatic table-name exclusions."""
import json
import zipfile

import pytest

from anonymizer.errors import AnonymizerError
from anonymizer.pipeline import Options, run
from anonymizer.runlog import RunLog
from test_pg_loader import FakePsycopg2, install, pg_options


@pytest.mark.parametrize("bypass", [True, False])
@pytest.mark.parametrize("profile", [None, "builtin:optimizer-v2", "builtin:snp-v1"])
def test_exclude_before_import_and_pg(tmp_path, monkeypatch, bypass, profile):
    source = tmp_path / "input.sql"
    source.write_text(r"""
        CREATE TABLE public.foo_config (setting unsupported_type);
        INSERT INTO public.foo_config VALUES ('SYN_SECRET;'), ('SYN_SECOND');
        ALTER TABLE ONLY public.foo_config ADD PRIMARY KEY (setting);
        CREATE TABLE public.foo_status_history (qty integer);
        INSERT INTO public.foo_status_history VALUES (7);
        COPY public."BAR_ALIAS" FROM stdin;
SYN_SKIPPED
\.
        INSERT INTO hidden_schema.foo_status (item) VALUES ('SYN_SKIPPED');
        COPY public.foo_config (setting) FROM stdin;
SYN_SKIPPED
\.
        INSERT INTO public.foo_status_history VALUES (9);
    """, encoding="utf-8")
    target = "foo_status_history"
    excluded = {"foo_config", "BAR_ALIAS", "foo_status"}
    fake = install(FakePsycopg2(existing_tables=excluded | {target}), monkeypatch)
    log = RunLog()
    output = tmp_path / "out"
    report = run(Options(source, output, tmp_path / "private.snpanon", log=log,
                         schemas=("public", "hidden_schema"), pg=pg_options(),
                         bypass_model=bypass, connectivity_profile=profile))
    assert (report["tables"], report["rows"]) == (1, 2)
    assert "hidden_schema" not in json.dumps(report)
    assert len(report["skipped_tables"]) == 3
    assert {e["table"].split(".")[1] for e in report["skipped_tables"]} == excluded
    assert [e[1] for e in log.entries if e[3] == "table_excluded"] == ["info"] * 3
    manifest = json.loads((output / "csv/manifest.json").read_text(encoding="utf-8"))
    assert [entry["table"] for entry in manifest["tables"]] == [target]
    for path in ("dump.sql", "inserts.sql"):
        text = (output / path).read_text(encoding="utf-8")
        assert target in text and "SYN_" not in text and "foo_config" not in text
    assert fake.commits == 1 and len(fake.copied) == 1
    assert fake.copied[0][1].splitlines() == ["7", "9"]
    assert all(fake.rows[name] == [f"OLD_{name}"] for name in excluded)


@pytest.mark.parametrize("bypass", [True, False])
def test_excluded_files_not_opened_in_zip(tmp_path, bypass):
    source = tmp_path / "input.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("a_CONFIG_202612250001.csv", b"\xff")
        archive.writestr("a_config.xlsx", b"invalid")
        archive.writestr("a_status.xlsx", b"invalid")
        archive.writestr("b_alias.csv", b"\xff")
        archive.writestr("item.csv", "item,proddescr\nSYN_A,SYN_B\n")
    report = run(Options(source, tmp_path / "out", tmp_path / "private.snpanon", bypass_model=bypass))
    assert report["rows"] == report["tables"] == 1
    assert len(report["skipped_tables"]) == 3


def test_manifest_table_name_takes_precedence(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    (source / "keep_config.csv").write_text("item,qty\nSYN_A,2\n", encoding="utf-8")
    (source / "other.csv").write_bytes(b"\xff")
    entries = [{"schema": "public", "table": "xconfig", "file": "keep_config.csv"},
               {"schema": "public", "table": "x_Alias", "file": "other.csv"}]
    (source / "manifest.json").write_text(json.dumps({
        "format": "snp-anonymizer-csv-v2", "tables": entries}), encoding="utf-8")
    report = run(Options(source, tmp_path / "out", tmp_path / "private.snpanon", bypass_model=True))
    assert report["rows"] == 1 and report["fields"][0]["table"] == "xconfig"
    assert report["skipped_tables"][0]["table"].endswith(".x_Alias")


def test_only_excluded_has_no_output(tmp_path):
    source = tmp_path / "a_status.xlsx"
    source.write_bytes(b"invalid")
    options = Options(source, tmp_path / "out", tmp_path / "private.snpanon")
    with pytest.raises(AnonymizerError, match="по имени"):
        run(options)
    assert not options.output.exists() and not options.project.exists()
