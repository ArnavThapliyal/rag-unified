"""`./rag` / `python -m stockpipe`: the one entry point.

    ./rag steps                     list the steps
    ./rag step <name> [--date D] [--limit N]   run one step, print its JSON result
    ./rag status                    = ./rag step status
    ./rag report                    = ./rag step report
    ./rag loop [--once]             the 24/7 scheduler
    ./rag simulate [--help]         a year of collection against a fake DalalOS: credits per month
"""
from __future__ import annotations

import sys

from stockpipe import stepkit, steps


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "steps":
        print(steps.describe())
        return 0
    if cmd == "step":
        if not rest:
            print("usage: ./rag step <name> [args]; ./rag steps lists them", file=sys.stderr)
            return 2
        return stepkit.emit(steps.run(rest[0], rest[1:]))
    if cmd in ("status", "report", "probe", "snapshot", "screen"):
        return stepkit.emit(steps.run(cmd, rest))
    if cmd == "simulate":
        from stockpipe.simulate import main as sim_main
        return sim_main(rest)
    if cmd == "loop":
        from stockpipe.loop import main as loop_main
        return loop_main(rest)
    print(f"unknown command {cmd!r}\n{__doc__}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
