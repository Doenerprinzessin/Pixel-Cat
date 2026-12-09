#!/usr/bin/env python3
"""The version the release workflow publishes for the commit it runs on (a push to main).

  next_version.py [--head SHA] [--repo OWNER/NAME] [--github-output FILE] [--notes-out FILE]

* The base is the highest ``vX.Y.Z`` tag.  Every pull request merged since then (the commits ``<tag>..HEAD``,
  looked up with the GitHub API) votes with its labels: ``major`` > ``minor`` > a patch bump (the default).  All of
  them count, so a run that GitHub's concurrency skipped doesn't lose its label.
* If every pull request since the tag is labelled ``no-release``, nothing is released.  A push without any pull
  request (a direct push) is released as a patch.
* If ``pixelcat.__version__`` in the commit is higher than the result, that version is used (to jump on purpose).
* A commit that already carries a ``v*`` tag is not released again.

Writes ``release=true|false``, ``version``, ``tag`` and ``reason`` to ``$GITHUB_OUTPUT`` (or prints them), and the
release notes (the pull requests' titles) to ``--notes-out``.  Needs ``GH_TOKEN``/``GITHUB_TOKEN`` for the API.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
TAG = re.compile(r"v([0-9]+)\.([0-9]+)\.([0-9]+)")
BUMPS = ("patch", "minor", "major")
NO_RELEASE = "no-release"

Fetch = Callable[[str], Any]          # GitHub API path -> parsed JSON


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    labels: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class Decision:
    release: bool
    version: str
    reason: str
    notes: str = ""

    @property
    def tag(self) -> str:
        return f"v{self.version}" if self.version else ""


def parse(version: str) -> tuple[int, int, int]:
    match = TAG.fullmatch("v" + version.strip().removeprefix("v"))
    if match is None:
        raise ValueError(f"not a version X.Y.Z: {version!r}")
    major, minor, patch = (int(p) for p in match.groups())
    return major, minor, patch


def text(v: tuple[int, int, int]) -> str:
    return ".".join(str(p) for p in v)


def bump(v: tuple[int, int, int], kind: str) -> tuple[int, int, int]:
    if kind == "major":
        return v[0] + 1, 0, 0
    if kind == "minor":
        return v[0], v[1] + 1, 0
    return v[0], v[1], v[2] + 1


def bump_for(prs: list[PullRequest]) -> str:
    kinds = [k for k in ("major", "minor") if any(k in pr.labels for pr in prs)]
    return kinds[0] if kinds else "patch"


def latest_tag(tags: list[str]) -> str | None:
    found = [t for t in tags if TAG.fullmatch(t)]
    return max(found, key=lambda t: parse(t)) if found else None


def notes_for(version: str, prs: list[PullRequest]) -> str:
    lines = [f"Pixel Cat {version}", ""]
    lines += [f"- {pr.title} (#{pr.number})" for pr in prs if NO_RELEASE not in pr.labels]
    return "\n".join(lines).rstrip() + "\n"


def decide(tag: str | None, head_tags: list[str], prs: list[PullRequest], pinned: str) -> Decision:
    """The pure decision (see the module docstring)."""
    released = [t for t in head_tags if TAG.fullmatch(t)]
    if released:
        return Decision(False, "", f"this commit is already released as {latest_tag(released)}")
    if prs and all(NO_RELEASE in pr.labels for pr in prs):
        return Decision(False, "", f"every pull request since {tag or 'the start'} is labelled {NO_RELEASE}")
    base = parse(tag) if tag else (0, 0, 0)
    kind = bump_for(prs)
    version = bump(base, kind)
    reason = f"{kind} bump of {tag or 'v0.0.0'}"
    if pinned and parse(pinned) > version:
        version, reason = parse(pinned), f"pixelcat.__version__ {pinned} is higher than the {kind} bump of {tag}"
    if not prs:
        reason += " (no pull request: a direct push)"
    return Decision(True, text(version), reason, notes_for(text(version), prs))


# ---------------------------------------------------------------- the repository and the API
def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


def pinned_version() -> str:
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', (ROOT / "pixelcat" / "__init__.py").read_text(), re.M)
    return match.group(1) if match else ""


def api_fetch(repo: str, token: str) -> Fetch:
    def fetch(path: str) -> Any:
        req = urllib.request.Request(f"https://api.github.com/repos/{repo}/{path}", headers={
            "Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "pixelcat-release"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    return fetch


def merged_prs(commits: list[str], fetch: Fetch, branch: str = "main") -> list[PullRequest]:
    """The pull requests merged into ``branch`` that brought ``commits`` (oldest first, each once)."""
    seen: dict[int, PullRequest] = {}
    for sha in commits:
        for raw in fetch(f"commits/{sha}/pulls") or []:
            if not raw.get("merged_at") or (raw.get("base") or {}).get("ref") != branch:
                continue
            number = int(raw["number"])
            if number not in seen:
                labels = frozenset(str(lb.get("name", "")).lower() for lb in raw.get("labels") or [])
                seen[number] = PullRequest(number, str(raw.get("title", "")).strip(), labels)
    return sorted(seen.values(), key=lambda pr: pr.number)


def gather(head: str, fetch: Fetch, branch: str = "main") -> Decision:
    tags = git("tag", "--list", "v*").split()
    tag = latest_tag(tags)
    head_tags = git("tag", "--points-at", head).split()
    if tag is not None:
        if subprocess.run(["git", "merge-base", "--is-ancestor", tag, head], cwd=ROOT).returncode != 0:
            raise SystemExit(f"::error::{tag} is not an ancestor of {head}: tag the right commit or delete the tag")
        span = f"{tag}..{head}"
    else:
        span = head
    commits = git("rev-list", "--first-parent", span).split()
    return decide(tag, head_tags, merged_prs(commits, fetch, branch), pinned_version())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    ap.add_argument("--branch", default="main")
    ap.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    ap.add_argument("--notes-out", type=Path)
    args = ap.parse_args(argv)
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not args.repo or not token:
        print("next_version: needs --repo (or GITHUB_REPOSITORY) and GH_TOKEN", file=sys.stderr)
        return 2
    head = git("rev-parse", args.head).strip()
    decision = gather(head, api_fetch(args.repo, token), args.branch)
    out = {"release": str(decision.release).lower(), "version": decision.version, "tag": decision.tag,
           "reason": decision.reason}
    lines = "".join(f"{k}={v}\n" for k, v in out.items())
    print(lines, end="")
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as f:
            f.write(lines)
    if args.notes_out and decision.release:
        args.notes_out.write_text(decision.notes, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
