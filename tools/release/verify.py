#!/usr/bin/env python3
"""Verify a release: feed.json.sig and every asset's .sig against a public key, and the feed's sha256/size/urls.

  verify.py --public-key B64 --feed dist/feed.json --asset dist/PixelCat-1.2.0-arm64.dmg --asset dist/PixelCat-Setup.exe
(expects feed.json.sig and <asset>.sig next to the files; every feed asset must be given and every given file must be
in the feed; exit 0 only if everything checks out)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _keys import public_key_from_b64, verify_bytes  # noqa: E402


def _signed(public, path: Path, data: bytes, name: str, problems: list[str]) -> None:  # type: ignore[no-untyped-def]
    sig = path.with_name(path.name + ".sig")
    if not sig.exists():
        problems.append(f"{sig.name} is missing")
    elif not verify_bytes(public, data, sig.read_text()):
        problems.append(f"{name} signature does not verify")


def verify_release(public_b64: str, feed_path: Path, assets: list[Path]) -> list[str]:
    """Return the list of problems (empty = all good)."""
    problems: list[str] = []
    public = public_key_from_b64(public_b64)
    feed_bytes = feed_path.read_bytes()
    _signed(public, feed_path, feed_bytes, "feed", problems)
    try:
        doc = json.loads(feed_bytes)
        if doc["schema"] != 2:
            problems.append(f"feed schema is {doc['schema']!r}, not 2")
        entries = {e["url"].rsplit("/", 1)[-1]: e for e in doc["assets"]}
        if len(entries) != len(doc["assets"]):
            problems.append("two feed assets share a file name")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return problems + [f"feed.json is malformed: {exc!r}"]
    for path in assets:
        data = path.read_bytes()
        _signed(public, path, data, path.name, problems)
        entry = entries.pop(path.name, None)
        if entry is None:
            problems.append(f"{path.name} is not in the feed")
            continue
        if entry.get("sha256") != hashlib.sha256(data).hexdigest():
            problems.append(f"feed sha256 does not match {path.name}")
        if entry.get("size") != len(data):
            problems.append(f"feed size does not match {path.name}")
        if entry.get("sig_url") != entry["url"] + ".sig":
            problems.append(f"feed sig_url of {path.name} does not point at its .sig")
    for name in entries:
        problems.append(f"the feed lists {name}, which wasn't given")
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--public-key", required=True, help="base64 raw Ed25519 public key")
    ap.add_argument("--feed", required=True, type=Path)
    ap.add_argument("--asset", required=True, action="append", type=Path, help="a released file (repeat)")
    args = ap.parse_args(argv)
    try:
        problems = verify_release(args.public_key, args.feed, args.asset)
    except (ValueError, OSError) as exc:
        problems = [str(exc)]
    for p in problems:
        print(f"verify: {p}", file=sys.stderr)
    if not problems:
        print("verify: ok")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
