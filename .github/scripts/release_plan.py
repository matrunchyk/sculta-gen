#!/usr/bin/env python3
"""Plan a Conventional Commits auto-release for sculta-gen.

Subcommands:
  plan   Decide whether to release and which bump (writes GitHub Actions outputs).
  apply  Bump versions, prepend release notes to RELEASE_NOTES.md, write release_body.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import subprocess
import sys

SKIP_MARKERS = ("[skip release]", "[no-release]", "[norelease]")
HEADER_RE = re.compile(r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?:\s*(?P<subject>.+)$")
BREAKING_RE = re.compile(r"^BREAKING[ -]CHANGE:", re.MULTILINE)
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def latest_tag() -> str | None:
    tags = [t for t in git("tag", "--list", "v*.*.*", "--sort=-v:refname").split() if TAG_RE.match(t)]
    return tags[0] if tags else None


def current_version() -> str:
    text = open("pyproject.toml", encoding="utf-8").read()
    m = re.search(r'^version\s*=\s*"(\d+\.\d+\.\d+)"', text, re.MULTILINE)
    if not m:
        sys.exit("could not read version from pyproject.toml")
    return m.group(1)


def commits_since(tag: str | None) -> list[dict]:
    rng = f"{tag}..HEAD" if tag else "HEAD"
    raw = git("log", rng, "--no-merges", "--format=%H%x1f%s%x1f%b%x1e")
    out = []
    for rec in raw.split("\x1e"):
        rec = rec.strip("\n")
        if not rec.strip():
            continue
        sha, subject, body = (rec.split("\x1f") + ["", ""])[:3]
        out.append({"sha": sha.strip(), "subject": subject.strip(), "body": body})
    return out


def head_skips() -> str | None:
    msg = git("log", "-1", "--format=%B")
    low = msg.lower()
    for marker in SKIP_MARKERS:
        if marker in low:
            return f"HEAD commit contains {marker}"
    if low.lstrip().startswith("chore(release):"):
        return "HEAD commit is a release commit (chore(release):)"
    return None


def classify(c: dict) -> str:
    m = HEADER_RE.match(c["subject"])
    if (m and m.group("bang")) or BREAKING_RE.search(c["body"] or ""):
        return "major"
    if not m:
        return "none"
    t = m.group("type").lower()
    if t == "feat":
        return "minor"
    if t in ("fix", "perf", "refactor"):
        return "patch"
    return "none"


def bump_version(version: str, bump: str) -> str:
    major, minor, patch = (int(x) for x in version.split("."))
    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def set_output(**kv: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    lines = [f"{k}={v}" for k, v in kv.items()]
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    print("\n".join(lines))


def plan(args: argparse.Namespace) -> None:
    tag = latest_tag()
    base = tag[1:] if tag else current_version()
    commits = commits_since(tag)
    override = (args.bump or "auto").strip().lower()
    if override not in ("auto", "patch", "minor", "major"):
        sys.exit(f"invalid bump override: {override}")

    skip = head_skips()
    if skip:
        print(f"Skipping release: {skip}")
        set_output(should_release="false", bump="none", reason=skip.replace("\n", " "))
        return

    if override != "auto":
        bump = override
        reason = f"manual bump override: {override}"
    else:
        levels = [classify(c) for c in commits]
        bump = "major" if "major" in levels else "minor" if "minor" in levels else "patch" if "patch" in levels else "none"
        reason = f"{len(commits)} commit(s) since {tag or 'start'}"

    if bump == "none":
        print(f"No release: {reason}; no feat/fix/perf/refactor/breaking commits")
        set_output(should_release="false", bump="none", reason="no releasable commits")
        return

    new = bump_version(base, bump)
    print(f"Release planned: {base} -> {new} ({bump}); {reason}")
    set_output(should_release="true", bump=bump, version=new, tag=f"v{new}", previous_tag=tag or "")


def category(c: dict) -> str:
    m = HEADER_RE.match(c["subject"])
    t = m.group("type").lower() if m else ""
    if t == "feat":
        return "Features"
    if t == "fix":
        return "Fixes"
    if t in ("perf", "refactor"):
        return "Performance & Refactoring"
    return "Other"


def bullet(c: dict) -> str:
    m = HEADER_RE.match(c["subject"])
    if m:
        scope = m.group("scope")
        text = (f"**{scope}:** " if scope else "") + m.group("subject").strip()
    else:
        text = c["subject"]
    return f"- {text} ({c['sha'][:7]})"


def render_notes(tag: str, date: str, commits: list[dict]) -> str:
    lines = [f"## {tag} ({date})", ""]
    groups = {"Features": [], "Fixes": [], "Performance & Refactoring": [], "Other": []}
    for c in commits:
        if c["subject"].lower().startswith("chore(release):"):
            continue
        groups[category(c)].append(bullet(c))
    wrote = False
    for name, items in groups.items():
        if items:
            wrote = True
            lines += [f"### {name}", "", *items, ""]
    if not wrote:
        lines += ["- Maintenance release.", ""]
    return "\n".join(lines).rstrip() + "\n"


def apply(args: argparse.Namespace) -> None:
    version, tag = args.version, f"v{args.version}"
    prev = args.previous_tag or None
    commits = commits_since(prev)
    date = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    notes = render_notes(tag, date, commits)

    py = open("pyproject.toml", encoding="utf-8").read()
    py2, n1 = re.subn(r'^version\s*=\s*"\d+\.\d+\.\d+"', f'version = "{version}"', py, count=1, flags=re.MULTILINE)
    init = open("sculta_gen/__init__.py", encoding="utf-8").read()
    init2, n2 = re.subn(r'^__version__\s*=\s*"\d+\.\d+\.\d+"', f'__version__ = "{version}"', init, count=1, flags=re.MULTILINE)
    if n1 != 1 or n2 != 1:
        sys.exit("version string not found in pyproject.toml or sculta_gen/__init__.py")
    open("pyproject.toml", "w", encoding="utf-8").write(py2)
    open("sculta_gen/__init__.py", "w", encoding="utf-8").write(init2)

    path = "RELEASE_NOTES.md"
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else "# Release Notes\n"
    if not old.startswith("# "):
        old = "# Release Notes\n\n" + old
    head, _, rest = old.partition("\n")
    new = head + "\n\n" + notes + ("\n" + rest.lstrip("\n") if rest.strip() else "")
    open(path, "w", encoding="utf-8").write(new)
    open("release_body.md", "w", encoding="utf-8").write(notes)
    print(notes)


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("plan")
    a.add_argument("--bump", default="auto")
    b = sub.add_parser("apply")
    b.add_argument("--version", required=True)
    b.add_argument("--previous-tag", default="")
    args = p.parse_args()
    {"plan": plan, "apply": apply}[args.cmd](args)


if __name__ == "__main__":
    main()
