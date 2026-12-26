if __name__ == "__main__":
    from multiprocessing import freeze_support
    freeze_support()

    from anonymizer.cli import main
    raise SystemExit(main())
