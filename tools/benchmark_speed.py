"""Repeatable, local-only benchmark of the entire synthetic pipeline."""
import argparse
import json
import os
import statistics
import subprocess
import tempfile
import time
from collections import defaultdict
from pathlib import Path

from anonymizer.pipeline import Options, run


def measure(rows, kind, formats, exe):
    with tempfile.TemporaryDirectory(prefix="snp-speed-") as directory:
        root = Path(directory)
        source = root / "input"
        source.mkdir()
        sql = kind == "sql"
        path = source / ("synthetic.sql" if sql else "synthetic.csv")
        with path.open("w", encoding="utf8") as stream:
            if sql:
                stream.write("CREATE TABLE public.synthetic(item text,loc text,qty numeric,day date,price numeric,note text);\n"
                             "COPY public.synthetic (item,loc,qty,day,price,note) FROM stdin;\n")
            else:
                stream.write("item;loc;qty;day;price;note\n")
            sep = "\t" if sql else ";"
            for i in range(rows):
                stream.write(sep.join([f"SYN{i%1000}", f"L{i%20}", str(i), "2026-01-01", "21.45",
                                       f"NOTE{i if kind == 'unique' else i%50}"]) + "\n")
            if sql:
                stream.write("\\.\n")
        times = defaultdict(float)
        previous = "startup"

        def progress(stage, *_):
            nonlocal last, previous
            now = time.perf_counter()
            times[previous] += now - last
            last, previous = now, stage

        options = Options(path if sql else source, root / "out", root / "test.snpanon",
                          bypass_model=True, delimiter=";")
        if formats:
            options.formats = tuple(formats.split(","))
        start = last = time.perf_counter()
        if exe:
            env = dict(os.environ, PATH=str(Path(os.environ["SystemRoot"]) / "System32"))
            for key in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
                env.pop(key, None)
            cmd = [exe.resolve(), "--input", options.source, "--output", options.output,
                   "--project", options.project, "--bypass-model", "--delimiter", ";"]
            if formats:
                cmd.extend(["--formats", *options.formats])
            subprocess.run(cmd, check=True, timeout=600, cwd=root, env=env,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            last = time.perf_counter()
            report = json.loads((options.output / "report.json").read_text(encoding="utf8"))
        else:
            report = run(options, progress)
            progress("end")
        assert report["rows"] == rows and report["validation"]["preserved_fields_equal"]
        expected = formats.split(",") if formats else ["csv", "dump", "inserts"]
        assert {c["id"] for c in report["checks"] if c["kind"] == "export" and c["status"] == "PASS"} == {
            "export:" + f for f in expected}
        return report["output_values_sha256"], {"elapsed": last - start, **times}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=20000)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--formats")
    parser.add_argument("--exe", type=Path)
    parser.add_argument("--kind", choices=("csv", "sql", "unique"))
    args = parser.parse_args()
    for kind in ([args.kind] if args.kind else ("csv", "sql", "unique")):
        hashes, samples = zip(*(measure(args.rows, kind, args.formats, args.exe) for _ in range(args.runs)))
        assert len(set(hashes)) == 1
        print(json.dumps({"kind": kind, "rows": args.rows, "runs": args.runs, "digest": hashes[0],
                          "median": {k: round(statistics.median(s[k] for s in samples), 3)
                                     for k in samples[0]}}), flush=True)
