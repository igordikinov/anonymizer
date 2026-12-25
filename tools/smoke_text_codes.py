"""Portable EXE regression for product, demand stream, location and transport codes."""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

from openpyxl import Workbook, load_workbook


def check(exe):
    exe = exe.resolve()
    env = dict(os.environ)
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        env.pop(key, None)
    env["PATH"] = str(Path(os.environ["SystemRoot"]) / "System32")
    with tempfile.TemporaryDirectory(prefix="snp-text-codes-exe-") as temporary:
        root = Path(temporary)
        subprocess.run([str(exe), "--smoke-gui", "--smoke-gui-report", str(root / "gui.json")],
                       cwd=root, env=env, check=True, timeout=90, creationflags=subprocess.CREATE_NO_WINDOW)
        gui = json.loads((root / "gui.json").read_text(encoding="utf-8"))
        assert gui["fonts"]["resolved"]["bundled"]
        assert gui["processing_progress"]["queue_drained"] and gui["processing_progress"]["poll_scheduled"]
        for kind in ("csv", "xlsx"):
            source = root / kind
            source.mkdir()
            for name in ("a_CONFIG_202612250001.csv", "b_alias.xlsx", "c_status.csv",
                         "Sp_TT_Route_202612250001.csv", "sp_tt_test.xlsx", "sp_process_config.csv",
                         "settings_sp.csv", "B_KEY_FIGURES_SP_202612250001.csv", "key_figures_sp.xlsx"):
                (source / name).write_bytes(b"\xff")
            columns = ("comp", "item", "loc", "locfr", "locto", "mot", "dmdstream", "prodsource", "res")
            rows = [[*columns, "quantity"],
                    ["SYN_CODE_2.9KG"] * len(columns) + ["-2476,700000000000000001"],
                    [7300019] * len(columns) + ["12,50"]]
            if kind == "xlsx":
                book = Workbook()
                for row in rows:
                    book.active.append(row)
                book.save(source / "distribution_demand.xlsx")
                book.close()
            else:
                with (source / "distribution_demand.csv").open("w", encoding="utf-8", newline="") as stream:
                    csv.writer(stream, delimiter=";").writerows(rows)
            # Reverse input order in a different table to detect separate counters.
            with (source / "extra.csv").open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream, delimiter=";").writerows([
                    ["loc", "comp", "locto"], [7300019, 7300019, "SYN_CODE_2.9KG"],
                    ["SYN_CODE_2.9KG", "SYN_CODE_2.9KG", 7300019]])
            with (source / "optimizer_transportation.csv").open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream, delimiter=";").writerows([
                    ["transport_type", "loc_from", "loc_to"], [7300019, 7300019, "SYN_CODE_2.9KG"],
                    ["SYN_CODE_2.9KG", "SYN_CODE_2.9KG", 7300019]])
            with (source / "optimizer_demand.csv").open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream, delimiter=";").writerows([
                    ["product", "client"], [7300019, "SYN_CODE_2.9KG"], ["SYN_CODE_2.9KG", 7300019]])
            with (source / "optimizer_procurement.csv").open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream, delimiter=";").writerows([
                    ["location", "supplier"], [7300019, "SYN_CODE_2.9KG"], ["SYN_CODE_2.9KG", 7300019]])
            with (source / "optimizer_bom.csv").open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream, delimiter=";").writerows([
                    ["bomnum", "product"], [7300019, "SYN_CODE_2.9KG"], ["SYN_CODE_2.9KG", 7300019]])
            with (source / "optimizer_production.csv").open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream, delimiter=";").writerows([
                    ["resource", "resource_period", "prodver"], [7300019, 17, "SYN_CODE_2.9KG"],
                    ["SYN_CODE_2.9KG", 18, 7300019]])
            with (source / "production_version.csv").open("w", encoding="utf-8", newline="") as stream:
                csv.writer(stream, delimiter=";").writerows([
                    ["prodver", "qty"], [7300019, 1], ["SYN_CODE_2.9KG", 2]])
            dumps = []
            for repeat in range(2):
                output = root / f"out-{kind}-{repeat}"
                private_map = root / f"map-{kind}-{repeat}.xlsx"
                subprocess.run([str(exe), "--input", str(source), "--output", str(output),
                                "--project", str(root / f"{kind}.snpanon"), "--bypass-model",
                                "--mapping-xlsx", str(private_map)], cwd=root, env=env, check=True,
                               timeout=90, creationflags=subprocess.CREATE_NO_WINDOW)
                manifest = json.loads((output / "csv/manifest.json").read_text(encoding="utf-8"))
                entries = {entry["table"]: entry for entry in manifest["tables"]}
                entry = entries["distribution_demand"]
                assert [f["sql_type"] for f in entry["fields"]] == ["text"] * len(columns) + ["numeric"]
                with (output / "csv" / entry["file"]).open(encoding="utf-8", newline="") as stream:
                    actual = list(csv.DictReader(stream))
                assert [r["quantity"] for r in actual] == ["-2476.700000000000000001", "12.50"]
                with (output / "csv" / entries["extra"]["file"]).open(encoding="utf-8", newline="") as stream:
                    extra = list(csv.DictReader(stream))
                with (output / "csv" / entries["optimizer_transportation"]["file"]).open(encoding="utf-8", newline="") as stream:
                    routes = list(csv.DictReader(stream))
                with (output / "csv" / entries["optimizer_demand"]["file"]).open(encoding="utf-8", newline="") as stream:
                    demand = list(csv.DictReader(stream))
                with (output / "csv" / entries["optimizer_procurement"]["file"]).open(encoding="utf-8", newline="") as stream:
                    procurement = list(csv.DictReader(stream))
                with (output / "csv" / entries["optimizer_bom"]["file"]).open(encoding="utf-8", newline="") as stream:
                    bom = list(csv.DictReader(stream))
                with (output / "csv" / entries["optimizer_production"]["file"]).open(encoding="utf-8", newline="") as stream:
                    production = list(csv.DictReader(stream))
                assert [row["resource_period"] for row in production] == ["17", "18"]
                with (output / "csv" / entries["production_version"]["file"]).open(encoding="utf-8", newline="") as stream:
                    versions = list(csv.DictReader(stream))
                assert [r["prodver"] for r in production] == [r["prodver"] for r in reversed(versions)]
                assert all(r["prodver"].startswith("prodver_") for r in versions)
                for i, row in enumerate(actual):
                    assert row["loc"] == row["locfr"] == row["locto"] == extra[1-i]["loc"] == extra[i]["locto"]
                    assert row["item"] == row["comp"] == extra[1-i]["comp"] == demand[1-i]["product"]
                    assert row["dmdstream"] == demand[i]["client"] and row["dmdstream"].startswith("dmdstream_")
                    assert row["prodsource"] == bom[1-i]["bomnum"] and row["prodsource"].startswith("prodsource_")
                    assert row["item"] == bom[i]["product"]
                    assert row["loc"].startswith("loc_") and row["item"].startswith("item_")
                    assert row["loc"] == procurement[1-i]["location"] == procurement[i]["supplier"]
                    assert row["mot"] == routes[1-i]["transport_type"] and row["mot"].startswith("mot_")
                    assert row["locfr"] == routes[1-i]["loc_from"] == routes[i]["loc_to"]
                    assert row["res"] == production[1-i]["resource"] and row["res"].startswith("res_")
                assert len({r[c] for r in actual for c in columns}) == 12
                for filename in ("dump.sql", "inserts.sql"):
                    text = (output / filename).read_text(encoding="utf-8")
                    assert "7300019" not in text and "SYN_CODE" not in text
                    assert "-2476.700000000000000001" in text
                report = json.loads((output / "report.json").read_text(encoding="utf-8"))
                assert {e["table"].split(".")[1] for e in report["skipped_tables"]} == {
                    "a_config", "b_alias", "c_status", "settings_sp", "b_key_figures_sp", "key_figures_sp",
                    "sp_tt_route", "sp_tt_test", "sp_process_config"}
                assert report["dataset_published"] and report["validation"]["preserved_fields_equal"]
                book = load_workbook(private_map, read_only=True, data_only=False)
                try:
                    mappings = list(book.active.values)[1:]
                    expected = [actual[1][key] for key in ("dmdstream", "item", "loc", "mot", "prodsource", "res")]
                    assert sorted(new for _, old, new in mappings if old == "7300019") == sorted(expected + [versions[0]["prodver"]])
                finally:
                    book.close()
                dumps.append(hashlib.sha256((output / "dump.sql").read_bytes()).hexdigest())
            assert dumps[0] == dumps[1]
    print("EXE CSV/XLSX: SNP + Optimizer transport, locations, products, demand streams, production sources, measures, private map and repeat PASS; no Python on child PATH")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("exe", type=Path)
    check(parser.parse_args().exe)
