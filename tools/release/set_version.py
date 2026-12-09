#!/usr/bin/env python3
"""Write the release version into pixelcat/__init__.py of the checkout the workflow builds (never committed back).

  set_version.py 2.0.1 [--file pixelcat/__init__.py]
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LINE = re.compile(r'^(__version__\s*=\s*)"[^"]*"', re.M)


def set_version(path: Path, version: str) -> None:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError(f"not a version X.Y.Z: {version!r}")
    text = path.read_text(encoding="utf-8")
    new, count = LINE.subn(lambda m: f'{m.group(1)}"{version}"', text)
    if count != 1:
        raise ValueError(f"{path} has {count} __version__ lines, not 1")
    path.write_text(new, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("version")
    ap.add_argument("--file", type=Path, default=ROOT / "pixelcat" / "__init__.py")
    args = ap.parse_args(argv)
    try:
        set_version(args.file, args.version)
    except (ValueError, OSError) as exc:
        print(f"set_version: {exc}", file=sys.stderr)
        return 2
    print(f"{args.file}: __version__ = {args.version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
