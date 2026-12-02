if __name__ == "__main__":   # guard: multiprocessing (spawn) re-imports this module in workers
    import sys
    try:
        from nncq.cli import main
        code = main()
    except (ImportError, OSError) as e:
        # Smart App Control / an organization's App Control policy refuses an unsigned native module (a .pyd / .dll
        # of a package): say so, instead of a bare traceback
        if "Application Control" in str(e) or getattr(e, "winerror", 0) == 4551:
            print(f"!! Windows blocked part of nncq: {e}\n   Smart App Control (or your organization's app control) "
                  "runs only signed or widely known files, and some Python packages nncq needs ship unsigned ones. "
                  "Turn it off in Windows Security > App & browser control > Smart App Control (Windows may not let "
                  "you turn it back on without a reset), then run nncq again.", file=sys.stderr)
            raise SystemExit(1) from None
        raise
    raise SystemExit(code)
