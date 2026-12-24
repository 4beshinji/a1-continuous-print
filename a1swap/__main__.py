from __future__ import annotations

import sys
from pathlib import Path

if __package__:
    from .cli import main
else:  # ``uv run a1swap`` treats the same-named source directory as a script.
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from a1swap.cli import main


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
