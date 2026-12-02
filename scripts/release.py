#!/usr/bin/env python3
"""Publish a GitHub release for merges on main that have no release yet.

Run by .github/workflows/release.yml from trusted main code. Uses the standard
library, git and the gh CLI authenticated through GH_TOKEN.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time

VERSION = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
BUMPS = ("patch", "minor", "major")
ARCHIVE = "codex-skills"  # asset name kept from the repository's former name
WAIT_ATTEMPTS = 30
WAIT_SECONDS = 10


def version_of(tag):
    match = VERSION.match(tag)
    return tuple(map(int, match.groups())) if match else None


def latest_tag(tags):
    return max((tag for tag in tags if version_of(tag)), key=version_of)


def is_released(head_tags):
    return any(version_of(tag) for tag in head_tags)


def bump_of(pull):
    for bump in reversed(BUMPS):
        if f"release:{bump}" in pull["labels"]:
            return bump
    return "minor" if pull["branch"].startswith("feat/") else "patch"


def next_version(tag, pulls):
    major, minor, patch = version_of(tag)
    bump = max((bump_of(pull) for pull in pulls), key=BUMPS.index)
    if bump == "major":
        return f"v{major + 1}.0.0"
    if bump == "minor":
        return f"v{major}.{minor + 1}.0"
    return f"v{major}.{minor}.{patch + 1}"


def describe_commit(sha, pulls, subject):
    """Describe a main commit by the pull request whose merge produced it."""
    for pull in pulls:
        if pull["merge_commit_sha"] == sha:
            return {"number": pull["number"], "title": pull["title"], "body": pull["body"] or "",
                    "branch": pull["head"]["ref"], "labels": [label["name"] for label in pull["labels"]]}
    return {"number": None, "title": subject, "body": "", "branch": "", "labels": []}


def release_title(version, pulls):
    return f"{version} — " + "; ".join(pull["title"] for pull in pulls)


def release_notes(pulls):
    sections = []
    for pull in pulls:
        heading = f"### {pull['title']}" + (f" (#{pull['number']})" if pull["number"] else "")
        sections.append("\n\n".join(part for part in (heading, pull["body"].strip()) if part))
    return "\n\n".join(sections) + "\n"


def wait_for_merge(fetch_pull, sleep, attempts):
    """Poll while the pull request is open with auto-merge enabled."""
    for attempt in range(attempts):
        if attempt:
            sleep()
        pull = fetch_pull()
        if not pull or pull["state"] != "open" or pull["auto_merge"] is None:
            return


def run(*command):
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def find_pull(repo, branch):
    owner = repo.split("/")[0]
    pulls = json.loads(run("gh", "api", "-X", "GET", f"repos/{repo}/pulls",
                           "-f", f"head={owner}:{branch}", "-f", "state=all", "-f", "per_page=1"))
    return pulls[0] if pulls else None


def unreleased_pulls(repo, tag, head):
    commits = run("git", "rev-list", "--first-parent", "--reverse", f"{tag}..{head}").split()
    return [describe_commit(sha, json.loads(run("gh", "api", f"repos/{repo}/commits/{sha}/pulls")),
                            run("git", "log", "-1", "--format=%s", sha).strip())
            for sha in commits]


def build_assets(version, head, dist):
    name = f"{ARCHIVE}-{version[1:]}"
    dist.mkdir()
    archive = dist / f"{name}.tar.gz"
    run("git", "archive", "--format=tar.gz", f"--prefix={name}/", "-o", str(archive), head)
    sums = dist / "SHA256SUMS"
    sums.write_text(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n")
    return archive, sums


def publish(repo, wait_branch, dist):
    if wait_branch and wait_branch != "main":
        wait_for_merge(lambda: find_pull(repo, wait_branch), lambda: time.sleep(WAIT_SECONDS), WAIT_ATTEMPTS)
    run("git", "fetch", "--quiet", "--tags", "origin", "main")
    head = run("git", "rev-parse", "FETCH_HEAD").strip()
    if is_released(run("git", "tag", "--points-at", head).split()):
        return f"{head} is already released"
    tag = latest_tag(run("git", "tag", "--list", "v*").split())
    pulls = unreleased_pulls(repo, tag, head)
    if not pulls:
        return f"nothing to release after {tag}"
    version = next_version(tag, pulls)
    assets = build_assets(version, head, dist)
    notes = dist / "notes.md"
    notes.write_text(release_notes(pulls))
    run("gh", "release", "create", version, "--repo", repo, "--target", head, "--latest",
        "--title", release_title(version, pulls), "--notes-file", str(notes), *map(str, assets))
    return f"released {version} at {head}"


def main():
    parser = argparse.ArgumentParser(description="Publish unreleased merges on main as a GitHub release.")
    parser.add_argument("--repo", required=True, help="owner/name of the GitHub repository")
    parser.add_argument("--wait-branch", default="",
                        help="head branch of a pull request whose auto-merge may still be pending")
    parser.add_argument("--dist", type=Path, required=True, help="directory for release assets")
    args = parser.parse_args()
    print(publish(args.repo, args.wait_branch, args.dist))


if __name__ == "__main__":
    main()
