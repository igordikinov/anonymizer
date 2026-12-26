from __future__ import annotations

import csv
import json
from pathlib import Path

from .metadata import SYSTEM, quote


def copy_value(value):
    if value is None:
        return r"\N"
    return value.replace("\\", "\\\\").replace("\t", r"\t").replace("\n", r"\n").replace("\r", r"\r").replace("\b", r"\b").replace("\f", r"\f").replace("\v", r"\v")


def sql_value(value):
    if value is None:
        return "NULL"
    return "E'" + value.replace("\\", "\\\\").replace("'", "''").replace("\n", r"\n").replace("\r", r"\r").replace("\t", r"\t") + "'"


def csv_value(value, empty_null=False):
    if value is None:
        return "" if empty_null else r"\N"
    # Escape leading backslash so a literal \N differs from SQL NULL.
    return "\\" + value if value.startswith("\\") else value


FORMATS = ("csv", "dump", "inserts")


class Exporter:
    def __init__(self, directory, tables, schema_names, formats=FORMATS):
        self.directory, self.tables, self.schema_names = directory, tables, schema_names
        self.formats = formats
        self.csv_stream = self.dump = self.inserts = None
        if "csv" in formats:
            (directory / "csv").mkdir()
        if "dump" in formats:
            self.dump = (directory / "dump.sql").open("w", encoding="utf-8", newline="\n")
        if "inserts" in formats:
            self.inserts = (directory / "inserts.sql").open("w", encoding="utf-8", newline="\n")
        self.manifest = {"format": "snp-anonymizer-csv-v2", "encoding": "utf-8", "delimiter": ",", "null": r"\N", "leading_backslash": "doubled", "tables": []}
        if self.dump:
            self.dump.write("-- SNP Anonymizer: standalone table/data dump\nSET standard_conforming_strings = on;\nBEGIN;\n")
        if self.inserts:
            self.inserts.write("-- SNP Anonymizer: data only; target tables must exist\nSET standard_conforming_strings = on;\nBEGIN;\n")
        if not self.dump:
            return
        for schema in schema_names.values():
            self.dump.write(f"CREATE SCHEMA IF NOT EXISTS {quote(schema)};\n")
        for name, table in tables.items():
            schema, tablename = schema_names[name[0]], name[1]
            full = f"{quote(schema)}.{quote(tablename)}"
            definitions = []
            for field in table["fields"]:
                definitions.append(f"{quote(field['name'])} {field['sql_type']}" + (" NOT NULL" if not field.get("nullable", True) else ""))
            self.dump.write(f"CREATE TABLE {full} (\n  " + ",\n  ".join(definitions) + "\n);\n")
        self.csv_stream = None

    def start(self, name, table):
        schema, table_name = self.schema_names[name[0]], name[1]
        self.full = f"{quote(schema)}.{quote(table_name)}"
        fields = table["fields"]
        # Numeric CSV cells must contain a number or be empty. Inferred
        # null-only columns have no knowable type but can use the same codec.
        # Raw audit timestamps may contain an intentional empty string even
        # with numeric DDL, so retain their lossless legacy representation.
        inherited_empty_null = table.get("csv_empty_null_columns", ())
        self.csv_empty_null = [f["name"] != "update_date_time" and (
            f["type"] in {"NUMBER", "INTEGER"}
            or (f["name"] not in SYSTEM and f["name"] in inherited_empty_null)) for f in fields]
        self.columns = ", ".join(quote(f["name"]) for f in fields)
        # Data-only INSERT targets existing platform tables: omitting sys_id
        # lets their identity/default assign it rather than inserting NULL.
        self.insert_indexes = [index for index, field in enumerate(fields) if field["name"] != "sys_id"]
        self.insert_columns = ", ".join(quote(fields[index]["name"]) for index in self.insert_indexes)
        if self.dump:
            self.dump.write(f"COPY {self.full} ({self.columns}) FROM stdin;\n")
        self.chunk, self.chunk_size = [], 0
        if "csv" not in self.formats:
            return
        sub = self.directory / "csv" / schema
        sub.mkdir(exist_ok=True)
        csv_path = sub / f"{table_name}.csv"
        self.csv_stream = csv_path.open("w", encoding="utf-8", newline="")
        self.csv_writer = csv.writer(self.csv_stream, lineterminator="\n")
        self.csv_writer.writerow([f["name"] for f in fields])
        entry = {"schema": schema, "table": table_name, "file": f"{schema}/{table_name}.csv", "rows": table["rows"],
                 "fields": [{k: f[k] for k in ("name", "sql_type", "nullable")} for f in fields]}
        empty_null_columns = [f["name"] for f, empty_null in zip(fields, self.csv_empty_null) if empty_null]
        if empty_null_columns:
            entry["empty_null_columns"] = empty_null_columns
        # Targets outside the published set keep their original schema name; the
        # group is unverifiable on re-import and must not leak that name.
        groups = []
        for group in table.get("fk_groups", ()):
            if SYSTEM.intersection(group["columns"]) or SYSTEM.intersection(group["target_columns"]):
                continue
            target_schema = self.schema_names.get(group["target_schema"])
            if target_schema:
                groups.append({"columns": list(group["columns"]), "target_schema": target_schema,
                               "target_table": group["target_table"], "target_columns": list(group["target_columns"])})
        if groups:
            entry["foreign_keys"] = groups
        # The model grain is rebuilt from the snapshot on re-import; only exact
        # DDL constraints are persisted.
        keys = [{"columns": list(g["columns"]), "kind": g["kind"], "nulls": g["nulls"]}
                for g in table.get("key_groups", ()) if g["kind"] != "model_bk" and not SYSTEM.intersection(g["columns"])]
        if keys:
            entry["key_groups"] = keys
        self.manifest["tables"].append(entry)

    def row(self, row):
        if self.dump:
            self.dump.write("\t".join(copy_value(v) for v in row) + "\n")
        if self.csv_stream:
            self.csv_writer.writerow([csv_value(v, empty_null) for v, empty_null in zip(row, self.csv_empty_null, strict=True)])
        if not self.inserts:
            return
        text = "(" + ",".join(sql_value(row[index]) for index in self.insert_indexes) + ")"
        self.chunk.append(text)
        self.chunk_size += len(text.encode("utf-8"))
        if len(self.chunk) >= 500 or self.chunk_size >= 1024 * 1024:
            self.flush_inserts()

    def flush_inserts(self):
        if self.chunk:
            self.inserts.write(f"INSERT INTO {self.full} ({self.insert_columns}) VALUES\n" + ",\n".join(self.chunk) + ";\n")
            self.chunk, self.chunk_size = [], 0

    def end(self):
        if self.dump:
            self.dump.write("\\.\n")
        self.flush_inserts()
        if self.csv_stream:
            self.csv_stream.close()
            self.csv_stream = None

    def close(self, success):
        try:
            if success:
                for stream in (self.dump, self.inserts):
                    if stream:
                        stream.write("COMMIT;\n")
                if "csv" in self.formats:
                    (self.directory / "csv/manifest.json").write_text(
                        json.dumps(self.manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            for stream in (self.csv_stream, self.dump, self.inserts):
                if stream:
                    stream.close()
