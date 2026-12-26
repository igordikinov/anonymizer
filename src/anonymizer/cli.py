import argparse
import os
from .pg_reader import PgSource
import getpass
import json
import sys
from pathlib import Path

from .errors import AnonymizerError
from .mapping import INDUSTRIES
from .exporters import FORMATS
from .pipeline import Options, PgOptions, run
from .runlog import RunLog


def main(argv=None):
    parser = argparse.ArgumentParser(description="SNP Anonymizer — автономное обезличивание данных")
    parser.add_argument("--formats", nargs="+", choices=FORMATS, default=FORMATS,
                        help="Форматы выдачи через пробел. По умолчанию csv dump inserts. Для PostgreSQL нужен dump.")
    parser.add_argument("--input", type=Path, help="SQL/XLSX-файл, ZIP-архив или папка CSV/XLSX")
    parser.add_argument("--source-pg-host", help="Хост источника PostgreSQL вместо --input")
    parser.add_argument("--source-pg-port", type=int)
    parser.add_argument("--source-pg-db")
    parser.add_argument("--source-pg-user")
    parser.add_argument("--source-pg-schema", help="Схема версии public_<ID>")
    parser.add_argument("--source-pg-table", action="append", help="Таблица версии, можно повторять")
    parser.add_argument("--confirm-pg-replace", action="store_true", help="Подтвердить очистку таблиц получателя при переносе из PostgreSQL")
    parser.add_argument("--output", type=Path, help="Новая папка результата")
    parser.add_argument("--project", type=Path, help="Локальный файл соответствий .snpanon")
    parser.add_argument("--industry", choices=INDUSTRIES, default="food")
    parser.add_argument("--encoding", choices=["utf-8-sig", "cp1251"], default="utf-8-sig")
    parser.add_argument("--delimiter", choices=[",", ";", "tab", "|"], default=None)
    parser.add_argument("--schema", action="append", default=[], help="Обрабатывать только указанную схему SQL; можно повторить")
    parser.add_argument("--csv-schema", default="public", help="Исходная схема для CSV/XLSX без manifest (по умолчанию public)")
    parser.add_argument("--pg-host", help="Загрузить результат в PostgreSQL: хост")
    parser.add_argument("--pg-port", type=int, default=5432)
    parser.add_argument("--pg-db", dest="pg_db", help="Целевая база данных")
    parser.add_argument("--pg-user", help="Пользователь")
    parser.add_argument("--pg-password", default=None, help="Пароль; без флага запрашивается скрыто")
    parser.add_argument("--pg-schema", default="public", help="Целевая схема (создаётся при отсутствии)")
    parser.add_argument("--mapping-xlsx", type=Path, default=None, help="Записать карту замен (что на что изменено) в отдельный Excel-файл; путь вне папки результата")
    parser.add_argument("--mapping-xlsx-overwrite", action="store_true", help="Разрешить перезапись существующего файла карты")
    parser.add_argument("--log-csv", type=Path, default=None, help="Записать журнал проверок и ошибок в CSV в конце прогона")
    parser.add_argument("--skip-error-tables", action="store_true", help="Пропускать таблицы с ошибками вместо остановки обработки")
    parser.add_argument("--bypass-model", action="store_true", help="Обходить эталон. Общие словари loc/locfr/locto/loc_from/loc_to/location/supplier, item/comp/product, dmdstream/client, prodsource/bomnum, prodver, res/resource, mot/transport_type, uom/baseuom/unit, календарей, типов спроса и групп ресурсов работают и без профиля")
    parser.add_argument("--connectivity-profile", default=None, metavar="builtin:snp-v1|builtin:optimizer-v2|PATH", help="Встроенный SNP v1, Optimizer v2 или путь к JSON-профилю связности")
    parser.add_argument("--require-integrity", action="store_true", help="Требовать проверку доступных связей: отсутствие таблиц/колонок не блокирует выдачу, кроме явной политики профиля block; неподдерживаемые обязательные проверки блокируют")
    parser.add_argument("--smoke-gui", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--smoke-gui-report", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.smoke_gui_report and not args.smoke_gui:
        parser.error("--smoke-gui-report требует --smoke-gui")
    incoming = None
    if any(v is not None for k, v in vars(args).items() if k.startswith("source_pg_")):
        if args.input or args.schema or not all((args.source_pg_host, args.source_pg_user,
                                                args.source_pg_schema, args.source_pg_table)):
            parser.error("Укажите --source-pg-host, --source-pg-user, --source-pg-schema и --source-pg-table без --input и --schema")
        if args.pg_host and not args.confirm_pg_replace:
            parser.error("Для очистки выбранных таблиц получателя укажите --confirm-pg-replace")
        secret = os.environ.get("SNP_SOURCE_PG_PASSWORD")
        if secret is None:
            if not sys.stdin or not sys.stdin.isatty():
                parser.error("Задайте SNP_SOURCE_PG_PASSWORD для запуска без терминала")
            secret = getpass.getpass("Пароль PostgreSQL источника: ")
        incoming = PgSource(args.source_pg_host, args.source_pg_port if args.source_pg_port is not None else 5432,
                            args.source_pg_db or "Data", args.source_pg_user, secret,
                            args.source_pg_schema, tuple(args.source_pg_table))
    if args.smoke_gui or (not args.input and not incoming):
        from .gui import launch
        try:
            launch(smoke=args.smoke_gui, smoke_report=args.smoke_gui_report)
        except Exception:
            if not args.smoke_gui:
                raise
            # A windowed PyInstaller executable must fail smoke with an exit
            # code rather than leave its unhandled-exception dialog open.
            if sys.stderr is not None:
                print("Smoke GUI: оформление или встроенные шрифты не прошли проверку.", file=sys.stderr)
            return 1
        return 0
    if not args.output or not args.project:
        parser.error("Укажите источник, --output и --project")
    pg = None
    if args.pg_host:
        if "dump" not in args.formats:
            parser.error("Для PostgreSQL укажите dump в --formats")
        if not args.pg_db or not args.pg_user:
            parser.error("Для загрузки в PostgreSQL обязательны --pg-db и --pg-user")
        password = args.pg_password if args.pg_password is not None else getpass.getpass(f"Пароль PostgreSQL для {args.pg_user}@{args.pg_host}: ")
        pg = PgOptions(args.pg_host, args.pg_port, args.pg_db, args.pg_user, password, args.pg_schema)
    elif any([args.pg_db, args.pg_user, args.pg_password is not None, args.pg_schema != "public"]):
        parser.error("Флаги --pg-* требуют --pg-host; без него загрузка в PostgreSQL не выполняется")
    runlog = RunLog()
    try:
        report = run(Options(args.input, args.output, args.project, args.industry, args.encoding,
                             "\t" if args.delimiter == "tab" else args.delimiter, tuple(args.schema), args.csv_schema, pg,
                             args.mapping_xlsx, args.mapping_xlsx_overwrite, runlog,
                             args.skip_error_tables, args.bypass_model,
                             connectivity_profile=args.connectivity_profile, require_integrity=args.require_integrity, formats=tuple(args.formats), source_pg=incoming))
        if args.log_csv:
            _write_log(runlog, args.log_csv)
        summary = {"tables": report["tables"], "rows": report["rows"], "output": str(args.output)}
        for key in ("integrity_status", "source_integrity_status", "publication_mode"):
            if key in report:
                summary[key] = report[key]
        if "pg_load" in report:
            summary["pg_load"] = report["pg_load"]
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except AnonymizerError as error:
        if args.log_csv:
            _write_log(runlog, args.log_csv)
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        if args.log_csv:
            _write_log(runlog, args.log_csv)
        print("Внутренняя ошибка обработки; клиентские значения не записаны в журнал.", file=sys.stderr)
        return 2


def _write_log(runlog, path):
    try:
        written = runlog.write_csv(path)
        print(f"Журнал записан: {path} ({written} записей)", file=sys.stderr)
    except OSError as io_error:
        print(f"Не удалось записать журнал ({type(io_error).__name__}).", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
