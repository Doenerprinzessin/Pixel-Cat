#!/usr/bin/env python3
"""Write feed.json (schema 2) for a release: the update feed of every platform, signed separately with sign.py.

  make_feed.py --version 1.2.0 --out dist/feed.json [--notes TEXT] \
      --asset macos:arm64:14.0:dist/PixelCat-1.2.0-arm64.dmg --asset windows:x86_64:10.0:dist/PixelCat-Setup.exe

Each --asset is OS:ARCH:MIN_OS:FILE; the file is expected on the GitHub release v<version> under its own name.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

DEFAULT_REPO = "Doenerprinzessin/Pixel-Cat"
_NAME = re.compile(r"[a-z0-9_]{1,16}")
_VERSION = re.compile(r"[0-9]{1,9}(\.[0-9]{1,9}){0,5}")


@dataclass(frozen=True)
class AssetSpec:
    os: str
    arch: str
    min_os: str
    path: Path


def parse_asset(text: str) -> AssetSpec:
    """"macos:arm64:14.0:dist/x.dmg" (the path may itself contain ':', e.g. C:\\...)."""
    parts = text.split(":", 3)
    if len(parts) != 4 or not _NAME.fullmatch(parts[0]) or not _NAME.fullmatch(parts[1]) \
            or not _VERSION.fullmatch(parts[2]) or not parts[3]:
        raise argparse.ArgumentTypeError(f"--asset must be OS:ARCH:MIN_OS:FILE (e.g. macos:arm64:14.0:x.dmg), "
                                         f"not {text!r}")
    return AssetSpec(parts[0], parts[1], parts[2], Path(parts[3]))


def build_feed(version: str, assets: list[AssetSpec], notes: str, repo: str = DEFAULT_REPO,
               published: str | None = None) -> bytes:
    """The exact feed bytes: sorted keys, 2-space indent, UTF-8, trailing newline (deterministic)."""
    if not assets:
        raise ValueError("a feed needs at least one asset")
    if len({(a.os, a.arch) for a in assets}) != len(assets):
        raise ValueError("two assets for one os and arch")
    entries = []
    for a in assets:
        data = a.path.read_bytes()
        url = f"https://github.com/{repo}/releases/download/v{quote(version)}/{quote(a.path.name)}"
        entries.append({"os": a.os, "arch": a.arch, "min_os": a.min_os, "url": url, "sig_url": url + ".sig",
                        "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
    feed = {
        "schema": 2,
        "version": version,
        "notes": notes,
        "published": published or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "assets": entries,
    }
    return (json.dumps(feed, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", required=True)
    ap.add_argument("--asset", required=True, action="append", type=parse_asset, help="OS:ARCH:MIN_OS:FILE")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--notes", default="", help="release notes (default: 'Pixel Cat <version>')")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--published", help="UTC ISO timestamp (default: now)")
    args = ap.parse_args(argv)
    try:
        data = build_feed(args.version, args.asset, args.notes.strip() or f"Pixel Cat {args.version}", args.repo,
                          args.published)
    except (ValueError, OSError) as exc:
        print(f"make_feed: {exc}", file=sys.stderr)
        return 2
    args.out.write_bytes(data)
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
