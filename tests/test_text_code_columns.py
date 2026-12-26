"""Symbolic code columns are text even when Excel stores a digit-only code."""
import csv
import json

import pytest
from openpyxl import Workbook

from anonymizer.csv_reader import parse_csv
from anonymizer.errors import AnonymizerError
from anonymizer.generic_input import InputInference
from anonymizer.metadata import Model
from anonymizer.pipeline import Options, run
from anonymizer.sql_reader import parse_sql
from anonymizer.store import Store
from anonymizer.xlsx_reader import parse_xlsx


def make_source(tmp_path, kind, rows, table="custom", date_style=False):
    directory = tmp_path / "source"
    directory.mkdir(exist_ok=True)
    if kind == "xlsx":
        path = directory / f"{table}.xlsx"
        book = Workbook()
        for row in rows:
            book.active.append(row)
        if date_style:
            book.active["A2"].number_format = "yyyy-mm-dd"
        book.save(path)
        book.close()
        return path
    with (directory / f"{table}.csv").open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream, delimiter=";").writerows(rows)
    return directory


@pytest.mark.parametrize("column", ["comp", "item", "loc", "locfr", "locto", "COMP", "Item", "Loc", "LOCFR", "LocTo",
                                    "mot", "MOT", "Transport_Type", "LOC_FROM", "loc_to",
                                    "Product", "CLIENT", "dmdstream", "prodsource", "BOMNUM", "RES", "Resource",
                                    "prodver", "PRODVER"])
@pytest.mark.parametrize("reverse", [False, True])
def test_code_type_is_text_for_numeric_and_symbolic_values_in_any_order(column, reverse):
    state = InputInference("custom", [column])
    values = ["SYN_CODE_2.9KG", "7300019"]
    for value in reversed(values) if reverse else values:
        state.observe([value])
    assert state.fields()[0]["type"] == "TEXT"


@pytest.mark.parametrize("kind", ["csv", "xlsx"])
@pytest.mark.parametrize("reverse", [False, True])
def test_actual_pipeline_anonymizes_both_code_forms_and_keeps_measures(tmp_path, kind, reverse):
    rows = [["SYN_CODE_2.9KG"] * 3 + ["-2476,700000000000000001"],
            [7300019] * 3 + [12.5 if kind == "xlsx" else "12.500"]]
    if reverse:
        rows.reverse()
    source = make_source(tmp_path, kind, [["comp", "item", "loc", "quantity"], *rows])
    outputs = []
    for index in range(2):
        output = tmp_path / f"out-{index}"
        report = run(Options(source, output, tmp_path / "project.snpanon", bypass_model=True))
        assert report["rows"] == 2 and report["validation"]["preserved_fields_equal"]
        manifest = json.loads((output / "csv/manifest.json").read_text(encoding="utf-8"))
        entry, = manifest["tables"]
        assert [f["sql_type"] for f in entry["fields"]] == ["text", "text", "text", "numeric"]
        with (output / "csv" / entry["file"]).open(encoding="utf-8", newline="") as stream:
            actual = list(csv.DictReader(stream))
        for column in ("comp", "item", "loc"):
            prefix = "loc" if column == "loc" else "item"
            assert [r[column] for r in actual] == [f"{prefix}_000001", f"{prefix}_000002"]
        expected_numbers = [str(row[3]).replace(",", ".") for row in rows]
        assert [r["quantity"] for r in actual] == expected_numbers
        for filename in ("dump.sql", "inserts.sql"):
            with Store(tmp_path / f"decoded-{index}-{filename}.sqlite", Model(), bypass_model=True) as store:
                if filename == "inserts.sql":
                    store.define((entry["schema"], entry["table"]), entry["fields"])
                parse_sql(output / filename, store)
                table, = store.tables.values()
                assert list(store.rows(table["id"])) == [list(row.values()) for row in actual]
        outputs.append(output)
    assert (outputs[0] / "dump.sql").read_bytes() == (outputs[1] / "dump.sql").read_bytes()


@pytest.mark.parametrize("kind", ["csv", "xlsx"])
def test_codes_keep_spelling_null_empty_and_commas_before_anonymizing(tmp_path, kind):
    raw = ["0019", "1,20", "1.20", "1e2", "2026-11-06", "true", "", None]
    rows = [[value if value is not None or kind == "xlsx" else r"\N"] for value in raw]
    source = make_source(tmp_path, kind, [["comp"], *rows])
    with Store(tmp_path / "read.sqlite", Model(), bypass_model=True) as store:
        if kind == "xlsx":
            parse_xlsx(source, store)
        else:
            parse_csv(source, store, delimiter=";")
        assert store.tables[("public", "custom")]["fields"][0]["type"] == "TEXT"
        # A trailing empty XLSX row has no physical data cells and is skipped.
        assert list(store.rows(1)) == [[value] for value in raw[:7 if kind == "xlsx" else 8]]


@pytest.mark.parametrize("column", ["item", "locfr", "locto"])
def test_xlsx_all_numeric_codes_ignore_display_date_format_and_are_anonymized(tmp_path, column):
    source = make_source(tmp_path, "xlsx", [[column], [7300019], [7300020]], date_style=True)
    with Store(tmp_path / "read.sqlite", Model(), bypass_model=True) as store:
        parse_xlsx(source, store)
        assert list(store.rows(1)) == [["7300019"], ["7300020"]]
        assert store.tables[("public", "custom")]["fields"][0]["type"] == "TEXT"
    report = run(Options(source, tmp_path / "out", tmp_path / "project.snpanon", bypass_model=True))
    assert report["rows"] == 2
    assert "7300019" not in (tmp_path / "out/dump.sql").read_text(encoding="utf-8")


def test_explicit_manifest_numeric_type_remains_authoritative(tmp_path):
    source = make_source(tmp_path, "csv", [["comp"], ["7300019"]])
    # Manifest CSV has comma delimiters irrespective of external defaults.
    (source / "custom.csv").write_text("comp\n7300019\n", encoding="utf-8")
    (source / "manifest.json").write_text(json.dumps({"format": "snp-anonymizer-csv-v2", "tables": [
        {"schema": "public", "table": "custom", "file": "custom.csv",
         "fields": [{"name": "comp", "sql_type": "numeric", "nullable": True}]}]}), encoding="utf-8")
    with Store(tmp_path / "read.sqlite", Model(), bypass_model=True) as store:
        parse_csv(source, store)
        assert store.tables[("public", "custom")]["fields"][0]["type"] == "NUMBER"
        assert list(store.rows(1)) == [["7300019"]]


@pytest.mark.parametrize("column", ["quantity", "cost", "item_qty", "loc_capacity", "comp_cost", "locfr_qty", "locto_cost"])
def test_numeric_measure_type_errors_are_not_hidden(column):
    state = InputInference("custom", [column])
    state.observe(["-2476,7"])
    with pytest.raises(AnonymizerError, match="неоднородные типы"):
        state.observe(["SYN_NOT_NUMBER"])


def test_text_profile_matches_digit_code_across_csv_comp_and_native_numeric_xlsx_item(tmp_path):
    source = make_source(tmp_path, "csv", [["comp", "quantity"], [7300019, "-2476,7"]], table="components")
    make_source(tmp_path, "xlsx", [["item"], [7300019]], table="items")
    profile = {"format": "snp-anonymizer-connectivity-v1", "profile_id": "symbolic-code", "version": "1",
        "domains": [{"id": "ITEM", "kind": "text", "prefix": "item", "members": [
            {"table": "components", "column": "comp"}, {"table": "items", "column": "item"}]}],
        "required_checks": ["domain:ITEM"]}
    output = tmp_path / "out"
    report = run(Options(source, output, tmp_path / "project.snpanon", bypass_model=True,
                         connectivity_profile=profile, require_integrity=True))
    assert report["integrity_status"] == "PASSED" and report["rows"] == 2
    manifest = json.loads((output / "csv/manifest.json").read_text(encoding="utf-8"))
    codes = []
    for entry in manifest["tables"]:
        with (output / "csv" / entry["file"]).open(encoding="utf-8", newline="") as stream:
            row, = list(csv.DictReader(stream))
        codes.append(row["comp" if entry["table"] == "components" else "item"])
    assert codes[0] == codes[1] != "7300019"


def exported_codes(output):
    manifest = json.loads((output / "csv/manifest.json").read_text(encoding="utf-8"))
    tables = {}
    for entry in manifest["tables"]:
        with (output / "csv" / entry["file"]).open(encoding="utf-8", newline="") as stream:
            tables[entry["table"]] = list(csv.DictReader(stream))
    return tables


@pytest.mark.parametrize("kind", ["csv", "xlsx"])
@pytest.mark.parametrize("profile", [None, "builtin:snp-v1", "builtin:optimizer-v2"])
def test_optimizer_production_versions_share_codes(tmp_path, kind, profile):
    source = make_source(tmp_path, "csv", [["prodver"], ["001"], [1], ["SYN_V"]], "production_version")
    make_source(tmp_path, kind, [["prodver", "bomnum", "quantity"],
                                 [1, 1, 7], ["SYN_V", "SYN_V", 8], ["001", "001", 9]], "optimizer_production")
    make_source(tmp_path, "csv", [["PRODVER"], [1]], "orders_h")
    output = tmp_path / "out"
    run(Options(source, output, tmp_path / "versions.snpanon", delimiter=";", bypass_model=True,
                connectivity_profile=profile))
    tables = exported_codes(output)
    a, b, c = [row["prodver"] for row in tables["production_version"]]
    assert len({a, b, c}) == 3 and not {a, b, c}.intersection({"001", "1", "SYN_V"})
    assert tables["orders_h"][0]["PRODVER"] == b
    production = tables["optimizer_production"]
    assert [row["prodver"] for row in production] == [b, c, a]
    assert all(row["prodver"] != row["bomnum"] for row in production)
    assert [row["quantity"] for row in production] == ["7", "8", "9"]


@pytest.mark.parametrize("kind", ["csv", "xlsx"])
@pytest.mark.parametrize("profile", [None, "builtin:snp-v1", "builtin:optimizer-v2"])
def test_units_share_codes_and_component_quantity_is_preserved(tmp_path, kind, profile):
    source = make_source(tmp_path, "csv", [["uom"], ["001"], [1], ["BOX"]], "uom")
    make_source(tmp_path, kind, [["baseuom"], ["BOX"], ["001"], [1]], "item")
    make_source(tmp_path, kind, [["unit", "ord_comp_unit", "ord_comp_qnty"],
                                 [1, "001", 1], ["BOX", 1, 21], ["001", "BOX", 3]], "orders_p")
    output = tmp_path / "out"
    run(Options(source, output, tmp_path / "units.snpanon", delimiter=";", bypass_model=True,
                connectivity_profile=profile))
    tables = exported_codes(output)
    a, b, c = [row["uom"] for row in tables["uom"]]
    assert len({a, b, c}) == 3 and not {a, b, c}.intersection({"001", "1", "BOX"})
    assert all(0 < len(code) <= 5 for code in (a, b, c))
    assert [row["baseuom"] for row in tables["item"]] == [c, a, b]
    assert [row["unit"] for row in tables["orders_p"]] == [b, c, a]
    assert [row["ord_comp_unit"] for row in tables["orders_p"]] == [a, b, c]
    assert [row["ord_comp_qnty"] for row in tables["orders_p"]] == ["1", "21", "3"]


def test_snapshot_component_quantity_is_independent_of_units():
    model = Model()
    field = model.field("orders_p", "ord_comp_qnty")
    assert field["type"] == "NUMBER" and not field["fk"] and "FK" not in field["keys"]
    assert model.root("orders_p", "ord_comp_qnty") == ("orders_p", "ord_comp_qnty")
    for column in ("ord_comp_unit", "ord_comp_buom", "unit", "baseuom"):
        assert model.root("orders_p", column) == ("uom", "uom")
    for table, column in (("plords_o", "duration"), ("sp_heuristic_in_demand", "mrsl"),
                          ("sp_heuristic_in_stock", "tsl"), ("sp_heuristic_in_stock", "initialstock")):
        assert model.root(table, column) == (table, column)


@pytest.mark.parametrize("profile", [None, "builtin:snp-v1", "builtin:optimizer-v2"])
def test_order_number_and_quantity_with_reference_model(tmp_path, profile):
    source = make_source(tmp_path, "csv", [["sys_id", "ord_num", "ord_comp_qnty", "ord_comp_unit"],
                                           [1, 983410, "12.750", "SYN"]], "orders_p")
    output = tmp_path / "out"
    run(Options(source, output, tmp_path / "order.snpanon", delimiter=";", connectivity_profile=profile))
    row, = exported_codes(output)["orders_p"]
    assert row["ord_num"] != "983410"
    assert row["ord_comp_qnty"] == "12.750"
    assert row["ord_comp_unit"] != "SYN"


@pytest.mark.parametrize("profile", [None, "builtin:snp-v1", "builtin:optimizer-v2"])
def test_transport_codes_across_snp_and_optimizer(tmp_path, profile):
    source = make_source(tmp_path, "csv", [["mot"], ["001"], ["AIR"], [1001]], "mot")
    make_source(tmp_path, "csv", [["loc"], ["001"], [1001], ["SYN_DC"]], "loc")
    make_source(tmp_path, "csv", [["mot", "locfr", "locto", "quantity"],
                                  ["AIR", "001", 1001, 21], [1001, 1001, "001", 22]], "adjusted_distr_plan")
    make_source(tmp_path, "xlsx", [["transport_type", "loc_from", "loc_to", "cost"],
                                   [1001, 1001, "001", 22], ["AIR", "001", 1001, 21]], "optimizer_transportation")
    make_source(tmp_path, "csv", [["MOT", "Transport_Type"], [1001, "001"]], "other")
    make_source(tmp_path, "csv", [["supplier", "location"], [1001, 1001],
                                  ["SYN_DC", "SYN_DC"], ["001", "001"]], "optimizer_procurement")
    for i in range(2):
        output = tmp_path / f"out{i}"
        run(Options(source, output, tmp_path / "shared.snpanon", delimiter=";", bypass_model=True,
                    connectivity_profile=profile))
        tables = exported_codes(output)
        mot_a, mot_b, mot_c = [row["mot"] for row in tables["mot"]]
        loc_a, loc_b, loc_c = [row["loc"] for row in tables["loc"]]
        assert len({mot_a, mot_b, mot_c, loc_a, loc_b}) == 5
        assert not {mot_a, mot_b, mot_c, loc_a, loc_b}.intersection({"001", "AIR", "1001"})
        a, b = tables["adjusted_distr_plan"]
        c, d = tables["optimizer_transportation"]
        assert a["mot"] == d["transport_type"] == mot_b
        assert b["mot"] == c["transport_type"] == tables["other"][0]["MOT"] == mot_c
        assert tables["other"][0]["Transport_Type"] == mot_a
        assert a["locfr"] == b["locto"] == c["loc_to"] == d["loc_from"] == loc_a
        assert a["locto"] == b["locfr"] == c["loc_from"] == d["loc_to"] == loc_b
        assert a["quantity"] == d["cost"] == "21"
        procurement = tables["optimizer_procurement"]
        assert [row["location"] for row in procurement] == [loc_b, loc_c, loc_a]
        assert [row["supplier"] for row in procurement] == [loc_b, loc_c, loc_a]
    assert (tmp_path / "out0/dump.sql").read_bytes() == (tmp_path / "out1/dump.sql").read_bytes()


@pytest.mark.parametrize("profile", [None, "builtin:snp-v1", "builtin:optimizer-v2"])
def test_optimizer_products_and_clients_match_snp_across_imports(tmp_path, profile):
    source = make_source(tmp_path, "xlsx", [["product", "client", "quantity"],
                                           [1001, "001", 7], ["001", 1001, 8], ["SYN", "SYN", 9]], "optimizer_demand").parent
    project = tmp_path / "products.snpanon"

    def process(name):
        out = tmp_path / name
        run(Options(source, out, project, delimiter=";", bypass_model=True, connectivity_profile=profile))
        return exported_codes(out)

    before = process("first")["optimizer_demand"]
    make_source(tmp_path, "csv", [["dmdstream"], ["SYN"], ["001"], [1001]], "demand_stream")
    make_source(tmp_path, "csv", [["item"], ["001"], ["SYN"], [1001]], "item")
    make_source(tmp_path, "csv", [["comp", "CLIENT", "Product"], [1001, 1001, "SYN"]], "custom")
    data = process("second")
    assert before == data["optimizer_demand"]
    a, b, c = before
    assert [r["quantity"] for r in before] == ["7", "8", "9"]
    assert [r["item"] for r in data["item"]] == [b["product"], c["product"], a["product"]]
    assert [r["dmdstream"] for r in data["demand_stream"]] == [c["client"], a["client"], b["client"]]
    assert data["custom"] == [{"comp": a["product"], "CLIENT": b["client"], "Product": c["product"]}]
    codes = {r[k] for r in before for k in ("product", "client")}
    assert len(codes) == 6 and not codes.intersection({"1001", "001", "SYN"})


@pytest.mark.parametrize("profile", [None, "builtin:snp-v1", "builtin:optimizer-v2"])
def test_production_source_matches_bom_in_both_directions(tmp_path, profile):
    source = make_source(tmp_path, "csv", [["prodsource", "item"], ["001", "001"], [1001, 1001],
                                           ["SYN", "SYN"]], "prodsource_sp")
    make_source(tmp_path, "xlsx", [["bomnum", "product"], ["SYN", "SYN"], ["001", "001"],
                                    [1001, 1001]], "optimizer_bom")
    make_source(tmp_path, "csv", [["bomnum", "cost"], [1001, 17], ["001", 18]], "optimizer_production")
    make_source(tmp_path, "csv", [["BOMNUM", "ProdSource"], ["001", 1001]], "extra")
    for i in range(2):
        out = tmp_path / f"result{i}"
        run(Options(source, out, tmp_path / "shared.snpanon", delimiter=";", bypass_model=True,
                    connectivity_profile=profile))
        tables = exported_codes(out)
        p, q, r = [row["prodsource"] for row in tables["prodsource_sp"]]
        assert [row["bomnum"] for row in tables["optimizer_bom"]] == [r, p, q]
        assert tables["optimizer_production"] == [{"bomnum": q, "cost": "17"}, {"bomnum": p, "cost": "18"}]
        assert tables["extra"] == [{"BOMNUM": p, "ProdSource": q}]
        assert len({p, q, r}) == 3
        assert {p, q, r}.isdisjoint({"001", "1001", "SYN", *(row["item"] for row in tables["prodsource_sp"])})
    assert (tmp_path / "result0/dump.sql").read_bytes() == (tmp_path / "result1/dump.sql").read_bytes()


@pytest.mark.parametrize("profile", [None, "builtin:snp-v1", "builtin:optimizer-v2"])
def test_snp_and_optimizer_resources_share_codes_but_not_measures(tmp_path, profile):
    source = make_source(tmp_path, "csv", [["res"], ["001"], [1001], ["SYN_R"]], "res")
    make_source(tmp_path, "csv", [["res", "loc"], ["SYN_R", "SYN_R"]], "capacity_view_sp")
    make_source(tmp_path, "xlsx", [["resource", "product"], [1001, 1001], ["001", "001"]], "optimizer_production")
    make_source(tmp_path, "csv", [["resource"], ["SYN_R"], [1001]], "optimizer_storage")
    make_source(tmp_path, "csv", [["resource"], ["001"], ["SYN_R"]], "optimizer_transportation")
    measures = ["resource_period", "resource_consumption_per_unit", "resource_consumption_operation"]
    make_source(tmp_path, "csv", [["RESOURCE", *measures], [1001, 1001, "1.25", "0.37"]], "sp_heuristic_marking")
    out = tmp_path / "out"
    run(Options(source, out, tmp_path / "res.snpanon", delimiter=";", bypass_model=True,
                connectivity_profile=profile))
    data = exported_codes(out)
    a, b, c = [row["res"] for row in data["res"]]
    assert len({a, b, c}) == 3 and all(code.startswith("res_") for code in (a, b, c))
    assert [r["resource"] for r in data["optimizer_production"]] == [b, a]
    assert [r["resource"] for r in data["optimizer_storage"]] == [c, b]
    assert [r["resource"] for r in data["optimizer_transportation"]] == [a, c]
    assert data["capacity_view_sp"][0]["res"] == c != data["capacity_view_sp"][0]["loc"]
    assert data["optimizer_production"][0]["product"] != b
    marking, = data["sp_heuristic_marking"]
    assert marking["RESOURCE"] == b
    assert [marking[name] for name in measures] == ["1001", "1.25", "0.37"]


def test_all_model_fields_use_their_correct_dictionaries():
    model = Model()
    for table, entry in model.tables.items():
        for field in entry["fields"]:
            if field["name"] in {"mot", "transport_type"}:
                assert model.root(table, field["name"]) == ("mot", "mot"), table
            if field["name"] in {"loc_from", "loc_to"}:
                assert model.root(table, field["name"]) == ("loc", "loc"), table
            if field["name"] in {"product", "item", "comp"}:
                assert model.root(table, field["name"]) == ("item", "item"), table
            if field["name"] in {"client", "dmdstream"}:
                assert model.root(table, field["name"]) == ("demand_stream", "dmdstream"), table
            if field["name"] in {"prodsource", "bomnum"}:
                assert model.root(table, field["name"]) == ("prodsource_sp", "prodsource"), table
            if field["name"] in {"res", "resource"}:
                assert model.root(table, field["name"]) == ("res", "res"), table


def test_reference_model_transport_does_not_use_unit_dictionary(tmp_path):
    source = tmp_path / "transport.sql"
    source.write_text("""
        CREATE TABLE public.mot(mot text);
        CREATE TABLE public.adjusted_distr_receipts(mot text);
        CREATE TABLE public.optimizer_transportation(transport_type text);
        CREATE TABLE public.uom(uom text);
        INSERT INTO public.mot VALUES ('AIR'), ('KG');
        INSERT INTO public.adjusted_distr_receipts VALUES ('KG'), ('AIR');
        INSERT INTO public.optimizer_transportation VALUES ('KG');
        INSERT INTO public.uom VALUES ('KG');
    """, encoding="utf-8")
    out = tmp_path / "model-out"
    run(Options(source, out, tmp_path / "test.snpanon"))
    tables = exported_codes(out)
    code = tables["mot"][1]["mot"]
    assert code == tables["adjusted_distr_receipts"][0]["mot"] == tables["optimizer_transportation"][0]["transport_type"]
    assert code != tables["uom"][0]["uom"] == "KG"


@pytest.mark.parametrize("profile", [None, "builtin:snp-v1"])
def test_shared_codes_across_partial_imports_and_unknown_tables(tmp_path, profile):
    source = make_source(tmp_path, "csv", [
        ["locfr", "locto", "item", "qty"], ["002", "1001", "1001", 42],
        ["1001", "2", "002", 17]], table="distribution_demand")
    make_source(tmp_path, "xlsx", [["LoC", "COMP", "locTO"], [1001, "002", "002"],
                                   ["002", 1001, 1001]], table="extra")
    project = tmp_path / "codes.snpanon"
    first = tmp_path / "first"
    run(Options(source, first, project, bypass_model=True, connectivity_profile=profile))
    tables = exported_codes(first)
    a, b = tables["distribution_demand"]
    c, d = tables["extra"]
    assert a["locto"] == b["locfr"] == c["LoC"] == d["locTO"]
    assert a["locfr"] == c["locTO"] == d["LoC"] != b["locto"]
    assert a["item"] == d["COMP"] and b["item"] == c["COMP"]
    assert len({a["locfr"], a["locto"], b["locto"], a["item"], b["item"]}) == 5
    assert a["qty"] == "42" and b["qty"] == "17"
    make_source(tmp_path, "csv", [["loc"], ["1001"], ["002"]], table="loc")
    make_source(tmp_path, "csv", [["item"], ["002"], ["1001"]], table="item")
    second = tmp_path / "second"
    run(Options(source, second, project, bypass_model=True, connectivity_profile=profile, delimiter=";"))
    result = exported_codes(second)
    assert result["distribution_demand"] == [a, b]
    assert result["extra"] == [c, d]
    assert result["loc"] == [{"loc": a["locto"]}, {"loc": a["locfr"]}]
    assert result["item"] == [{"item": b["item"]}, {"item": a["item"]}]


@pytest.mark.parametrize("bypass", [True, False])
def test_sql_shared_codes_fit_shortest_column_and_keep_measures(tmp_path, bypass):
    path = tmp_path / "codes.sql"
    path.write_text("""
        CREATE TABLE public.source_a (loc text, item bigint, qty numeric);
        CREATE TABLE public.source_b (locto varchar(5), locfr text, comp numeric);
        INSERT INTO public.source_a VALUES ('SYN_A', 7300019, 7300019);
        INSERT INTO public.source_b VALUES ('SYN_B', 'SYN_A', 7300019.00);
        INSERT INTO public.source_b VALUES ('SYN_A', 'SYN_B', 7300020);
    """, encoding="utf-8")
    out = tmp_path / "out"
    run(Options(path, out, tmp_path / "test.snpanon", bypass_model=bypass))
    result = exported_codes(out)
    a, = result["source_a"]
    b, c = result["source_b"]
    assert a["loc"] == b["locfr"] == c["locto"] != b["locto"]
    assert b["locto"] == c["locfr"]
    assert a["item"] == b["comp"] != c["comp"]
    assert a["item"] != a["qty"] == "7300019"


def test_old_master_wins_over_conflicting_column_map(tmp_path):
    from anonymizer.mapping import Project

    path = tmp_path / "legacy.snpanon"
    project = Project(path, "food")
    try:
        for domain, prefix in [("loc.loc", "loc"), ("extra.locfr", "locfr"),
                               ("demand_stream.dmdstream", "dmdstream"), ("extra.client", "client"),
                               ("extra.product", "product"),
                               ("item.item", "item"), ("extra.comp", "comp")]:
            project.pseudonym("generic:public:" + domain, "SYN_A", text_prefix=prefix, avoid_original=True)
    finally:
        project.finish(True)
    src = make_source(tmp_path, "csv", [["locfr", "comp", "product", "client"], ["SYN_B"] * 4, ["SYN_A"] * 4], "extra")
    out = tmp_path / "out"
    run(Options(src, out, path, industry="food", bypass_model=True))
    assert exported_codes(out)["extra"] == [
        {"locfr": "loc_000002", "comp": "item_000002", "product": "item_000002", "client": "dmdstream_000002"},
        {"locfr": "loc_000001", "comp": "item_000001", "product": "item_000001", "client": "dmdstream_000001"}]
