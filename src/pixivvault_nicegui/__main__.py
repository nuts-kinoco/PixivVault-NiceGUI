"""python -m pixivvault_nicegui の入口。"""

# The Windows URI command uses this absolute file and has no package on PYTHONPATH.
if __package__ in (None, ""):
    import sys
    from pathlib import Path

    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pixivvault_nicegui.crash_entry import main


if __name__ == "__main__":
    raise SystemExit(main())
