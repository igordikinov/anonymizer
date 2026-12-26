"""Synthetic PG benchmark on a disposable local test database only."""
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from contextlib import closing

import psutil
import psycopg2

from anonymizer.pg_reader import PgSource
from anonymizer.pipeline import Options, run


def measure(connection, count):
    schema = f"public_{secrets.randbits(48)}"
    source = PgSource(connection.info.host, int(connection.info.port), connection.info.dbname,
                      connection.info.user, os.environ["PGPASSWORD"], schema, ("synthetic",))
    with connection, connection.cursor() as cur:
        cur.execute(f"CREATE SCHEMA {schema}")
        cur.execute(f"""CREATE TABLE {schema}.synthetic AS SELECT 'SYN'||(i%%1000) AS item,
            'L'||(i%%20) AS loc,i AS qty,date '2026-01-01' AS day,21.45::numeric AS price,
            'NOTE'||(i%%50) AS note FROM generate_series(1,%s) i""", (count,))
        cur.execute(f"ANALYZE {schema}.synthetic")
    peak = 0
    stop = threading.Event()
    process = psutil.Process()
    stages = {}

    def sample():
        nonlocal peak
        while not stop.wait(.15):
            size = 0
            for proc in [process, *process.children(recursive=True)]:
                try:
                    size += proc.memory_info().rss
                except psutil.NoSuchProcess:
                    pass
            peak = max(peak, size)

    def progress(stage, amount, message):
        if stage == "import" and amount == 1:
            stages["import"] = time.monotonic() - started

    thread = threading.Thread(target=sample, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            started = time.monotonic()
            report = run(Options(None, path / "out", path / "project.snpanon", source_pg=source,
                                 formats=("csv", "dump"), bypass_model=True), progress)
            elapsed = time.monotonic() - started
            assert report["rows"] == count and report["validation"]["preserved_fields_equal"]
            assert {c["id"] for c in report["checks"] if c["kind"] == "export" and c["status"] == "PASS"} == {
                "export:csv", "export:dump"}
            print(json.dumps(dict(rows=count, seconds=round(elapsed, 2), read_seconds=round(stages["import"], 2),
                                  rows_per_sec=round(count/elapsed), peak_tree_rss_mib=round(peak/1024**2, 1))), flush=True)
    finally:
        stop.set()
        thread.join()
        with connection, connection.cursor() as cur:
            cur.execute(f"DROP TABLE {schema}.synthetic")
            cur.execute(f"DROP SCHEMA {schema}")


if __name__ == "__main__":
    with closing(psycopg2.connect(host="127.0.0.1", port=int(os.environ["SNP_PG_PORT"]),
                                  user=os.environ["SNP_PG_USER"], dbname=os.environ["SNP_PG_DB"])) as db:
        for size in (100000, 1000000):
            measure(db, size)
