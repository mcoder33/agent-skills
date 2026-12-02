"""Automatic release: version bump, release text, waiting for auto-merge and assets."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
import unittest.mock

# No resolve(): mutation tools overlay the scripts directory through symlinks.
SCRIPT = Path(__file__).parents[1] / "scripts/release.py"
SPEC = importlib.util.spec_from_file_location("release", SCRIPT)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


def pull(branch="fix/example", labels=(), number=7, title="Исправить пример", body="Описание"):
    return {"number": number, "title": title, "body": body, "branch": branch, "labels": list(labels)}


def api_pull(number, merge_commit, branch, labels=(), body="Тело"):
    return {"number": number, "merge_commit_sha": merge_commit, "title": f"PR {number}", "body": body,
            "head": {"ref": branch}, "labels": [{"name": name} for name in labels]}


class VersionTests(unittest.TestCase):
    def test_latest_tag_ignores_other_release_lines_and_sorts_numerically(self):
        tags = ["v0.9.0", "go-development-v0.7.2", "v0.10.0", "v0.2.11", "v1.0", "latest", "v0.10.0-rc1"]
        self.assertEqual(release.latest_tag(tags), "v0.10.0")

    def test_head_is_released_only_by_a_version_tag(self):
        self.assertTrue(release.is_released(["go-development-v0.7.2", "v0.9.0"]))
        self.assertFalse(release.is_released(["go-development-v0.7.2"]))
        self.assertFalse(release.is_released([]))

    def test_feature_branch_bumps_minor_and_other_branches_patch(self):
        self.assertEqual(release.next_version("v0.9.0", [pull("feat/new-skill")]), "v0.10.0")
        self.assertEqual(release.next_version("v0.9.3", [pull("fix/typo")]), "v0.9.4")
        self.assertEqual(release.next_version("v0.9.3", [pull("docs/readme")]), "v0.9.4")
        self.assertEqual(release.next_version("v0.9.3", [pull("codex/feat/nested")]), "v0.9.4")

    def test_release_label_replaces_branch_rule(self):
        self.assertEqual(release.next_version("v0.9.3", [pull("fix/x", ["release:major"])]), "v1.0.0")
        self.assertEqual(release.next_version("v0.9.3", [pull("docs/x", ["release:minor", "documentation"])]), "v0.10.0")
        self.assertEqual(release.next_version("v0.9.3", [pull("feat/x", ["release:patch"])]), "v0.9.4")
        self.assertEqual(release.next_version("v1.4.2", [pull("fix/x", ["release:patch", "release:major"])]), "v2.0.0")

    def test_largest_bump_among_included_pull_requests_wins(self):
        self.assertEqual(release.next_version("v0.9.3", [pull("fix/a"), pull("feat/b"), pull("docs/c")]), "v0.10.0")


class CommitTests(unittest.TestCase):
    def test_commit_is_described_by_the_pull_request_it_merged(self):
        pulls = [api_pull(3, "other", "feat/old"), api_pull(44, "abc123", "feat/plugin", ["release:patch"], body=None)]
        self.assertEqual(release.describe_commit("abc123", pulls, "PR 44 (#44)"),
                         {"number": 44, "title": "PR 44", "body": "", "branch": "feat/plugin",
                          "labels": ["release:patch"]})

    def test_commit_without_merged_pull_request_is_a_patch_named_by_subject(self):
        commit = release.describe_commit("abc123", [api_pull(3, "other", "feat/old")], "Прямой коммит")
        self.assertEqual(commit, {"number": None, "title": "Прямой коммит", "body": "", "branch": "", "labels": []})
        self.assertEqual(release.next_version("v0.9.3", [commit]), "v0.9.4")


class TextTests(unittest.TestCase):
    def test_title_lists_included_pull_requests(self):
        self.assertEqual(release.release_title("v0.9.1", [pull(title="Авторелиз")]), "v0.9.1 — Авторелиз")
        self.assertEqual(release.release_title("v0.9.1", [pull(title="А"), pull(title="Б")]), "v0.9.1 — А; Б")

    def test_notes_have_a_section_per_pull_request(self):
        pulls = [pull(number=7, title="А", body="  Текст А\n"), pull(number=8, title="Б", body=""),
                 release.describe_commit("abc", [], "Прямой")]
        self.assertEqual(release.release_notes(pulls), "### А (#7)\n\nТекст А\n\n### Б (#8)\n\n### Прямой\n")


OPEN_AUTO = {"state": "open", "auto_merge": {"merge_method": "squash"}}
OPEN_MANUAL = {"state": "open", "auto_merge": None}
MERGED = {"state": "closed", "auto_merge": None}


class WaitTests(unittest.TestCase):
    def sleeps(self, *states, attempts=5):
        """Return how many pauses wait_for_merge made; the last state repeats."""
        states, slept = list(states), []

        def fetch():
            return states.pop(0) if len(states) > 1 else states[0]

        release.wait_for_merge(fetch, lambda: slept.append(1), attempts)
        return len(slept)

    def test_waits_while_auto_merge_is_pending(self):
        self.assertEqual(self.sleeps(OPEN_AUTO, OPEN_AUTO, MERGED), 2)

    def test_stops_when_nothing_will_merge_automatically(self):
        self.assertEqual(self.sleeps(MERGED), 0)
        self.assertEqual(self.sleeps(OPEN_MANUAL), 0)
        self.assertEqual(self.sleeps({"state": "closed", "auto_merge": None}), 0)
        self.assertEqual(self.sleeps(None), 0)

    def test_gives_up_after_the_attempts(self):
        self.assertEqual(self.sleeps(OPEN_AUTO, attempts=3), 2)


class AssetTests(unittest.TestCase):
    def test_archive_of_the_commit_tree_and_its_checksum(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        repo, dist = Path(directory.name, "repo"), Path(directory.name, "dist")
        (repo / "skills").mkdir(parents=True)
        (repo / "skills/a.md").write_text("A\n")

        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout

        git("init", "-q")
        git("add", ".")
        git("-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init")
        (repo / "untracked.txt").write_text("not in the commit\n")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(repo)

        archive, sums = release.build_assets("v1.2.3", git("rev-parse", "HEAD").strip(), dist)

        self.assertEqual((archive.name, sums.name), ("codex-skills-1.2.3.tar.gz", "SHA256SUMS"))
        with tarfile.open(archive) as bundle:
            self.assertEqual(sorted(bundle.getnames()),
                             ["codex-skills-1.2.3", "codex-skills-1.2.3/skills", "codex-skills-1.2.3/skills/a.md"])
            self.assertEqual(bundle.extractfile("codex-skills-1.2.3/skills/a.md").read(), b"A\n")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual(sums.read_text(), f"{digest}  codex-skills-1.2.3.tar.gz\n")


FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if args[:2] == ["release", "create"] and os.environ.get("FAKE_GH_FAIL"):
    sys.exit(1)
if args[:3] == ["api", "-X", "GET"]:
    print(json.dumps([{"state": "closed", "auto_merge": None}]))
elif args[0] == "api":
    sha = args[1].split("/")[-2]
    print(json.dumps([{"number": 45, "merge_commit_sha": sha, "title": "Новый навык", "body": "Что изменилось",
                       "head": {"ref": "feat/new-skill"}, "labels": []}]))
"""


class PublishTests(unittest.TestCase):
    """Real git with a local origin; gh is replaced at the process boundary."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.origin, work, bin_dir, self.dist = root / "origin", root / "work", root / "bin", root / "dist"
        self.log = root / "gh.log"
        self.origin.mkdir()
        self.git(self.origin, "init", "-q", "-b", "main")
        self.commit("README.md", "v0.9.0\n", "Первый релиз (#44)")
        self.git(self.origin, "tag", "v0.9.0")
        self.head = self.commit("skills/new/SKILL.md", "new\n", "Новый навык (#45)")
        self.git(root, "clone", "-q", str(self.origin), str(work))
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(FAKE_GH)
        (bin_dir / "gh").chmod(0o755)
        environment = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "FAKE_GH_LOG": str(self.log)}
        patcher = unittest.mock.patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(work)

    @staticmethod
    def git(cwd, *args):
        command = ["git", "-C", str(cwd), "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout

    def commit(self, name, content, subject):
        path = self.origin / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        self.git(self.origin, "add", ".")
        self.git(self.origin, "commit", "-qm", subject)
        return self.git(self.origin, "rev-parse", "HEAD").strip()

    def gh_calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_publishes_the_merge_after_the_latest_release(self):
        result = release.publish("owner/repo", "feat/new-skill", self.dist)

        self.assertEqual(result, f"released v0.10.0 at {self.head}")
        lookup, commit_pulls, create = self.gh_calls()
        self.assertEqual(lookup, ["api", "-X", "GET", "repos/owner/repo/pulls", "-f", "head=owner:feat/new-skill",
                                  "-f", "state=all", "-f", "per_page=1"])
        self.assertEqual(commit_pulls, ["api", f"repos/owner/repo/commits/{self.head}/pulls"])
        notes, archive, sums = (str(self.dist / name) for name in
                                ("notes.md", "codex-skills-0.10.0.tar.gz", "SHA256SUMS"))
        self.assertEqual(create, ["release", "create", "v0.10.0", "--repo", "owner/repo", "--target", self.head,
                                  "--latest", "--title", "v0.10.0 — Новый навык", "--notes-file", notes,
                                  archive, sums])
        self.assertEqual(Path(notes).read_text(), "### Новый навык (#45)\n\nЧто изменилось\n")
        with tarfile.open(archive) as bundle:
            self.assertIn("codex-skills-0.10.0/skills/new/SKILL.md", bundle.getnames())

    def test_failed_release_fails_the_run(self):
        with unittest.mock.patch.dict(os.environ, {"FAKE_GH_FAIL": "1"}):
            with self.assertRaises(subprocess.CalledProcessError):
                release.publish("owner/repo", "", self.dist)

    def test_command_line_of_the_workflow(self):
        command = [sys.executable, str(SCRIPT), "--repo", "owner/repo", "--wait-branch", "", "--dist", str(self.dist)]
        result = subprocess.run(command, check=True, capture_output=True, text=True)

        self.assertEqual(result.stdout, f"released v0.10.0 at {self.head}\n")

    def test_released_head_publishes_nothing(self):
        self.git(self.origin, "tag", "v0.10.0")

        self.assertEqual(release.publish("owner/repo", "main", self.dist), f"{self.head} is already released")
        self.assertEqual(self.gh_calls(), [])


if __name__ == "__main__":
    unittest.main()
