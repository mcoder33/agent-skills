"""Tests for scripts/install_antigravity.py native Antigravity plugin installer."""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
INSTALLER = REPO / "scripts" / "install_antigravity.py"


def run_installer(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, str(INSTALLER), *args],
        capture_output=True,
        text=True,
        env=merged_env,
        check=False,
    )


class AntigravityInstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_real_repo_install_and_doctor_check(self) -> None:
        target = self.root / "plugins" / "agent-skills"
        res = run_installer("--source", str(REPO), "--target", str(target))
        self.assertEqual(0, res.returncode, res.stderr + res.stdout)
        self.assertIn("agent-skills: installed", res.stdout)

        chk = run_installer("--target", str(target), "--check")
        self.assertEqual(0, chk.returncode, chk.stderr + chk.stdout)
        self.assertIn("ANTIGRAVITY DOCTOR: PASS", chk.stdout)

        # Every repo skill installed; no Codex-only agents/openai.yaml kept.
        expected_skills = sorted(p.name for p in (REPO / "skills").iterdir() if (p / "SKILL.md").is_file())
        installed_skills = sorted(p.name for p in (target / "skills").iterdir() if p.is_dir())
        self.assertEqual(expected_skills, installed_skills)
        self.assertEqual([], list((target / "skills").rglob("openai.yaml")))

        # Native manifest exists at .antigravity-plugin/plugin.json
        manifest = json.loads((target / ".antigravity-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual("agent-skills", manifest["name"])
        self.assertEqual("./skills/", manifest["skills"])

    def test_dry_run_makes_no_changes(self) -> None:
        target = self.root / "plugins" / "agent-skills"
        res = run_installer("--source", str(REPO), "--target", str(target), "--dry-run")
        self.assertEqual(0, res.returncode, res.stderr + res.stdout)
        self.assertIn("dry-run: would install agent-skills", res.stdout)
        self.assertFalse(target.exists())

    def test_vault_injected_into_rules_and_preserved_on_update(self) -> None:
        target = self.root / "plugins" / "agent-skills"
        vault = "/tmp/fake-obsidian-vault"
        res = run_installer("--source", str(REPO), "--target", str(target), "--vault", vault)
        self.assertEqual(0, res.returncode, res.stderr + res.stdout)
        rules_text = (target / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(f"DIALOGUE_VAULT: {vault}", rules_text)

        upd = run_installer("--source", str(REPO), "--target", str(target), "--update")
        self.assertEqual(0, upd.returncode, upd.stderr + upd.stdout)
        self.assertIn(f"DIALOGUE_VAULT: {vault}", (target / "rules" / "AGENTS.md").read_text(encoding="utf-8"))

    def test_update_removes_stale_skills(self) -> None:
        target = self.root / "plugins" / "agent-skills"
        res = run_installer("--source", str(REPO), "--target", str(target))
        self.assertEqual(0, res.returncode, res.stderr + res.stdout)

        stale = target / "skills" / "stale-skill"
        stale.mkdir(parents=True)
        (stale / "SKILL.md").write_text("---\nname: stale-skill\ndescription: old\n---\nbody\n", encoding="utf-8")

        upd = run_installer("--source", str(REPO), "--target", str(target), "--update")
        self.assertEqual(0, upd.returncode, upd.stderr + upd.stdout)
        self.assertFalse(stale.exists())

    def test_toml_agents_converted_with_valid_yaml_frontmatter(self) -> None:
        target = self.root / "plugins" / "agent-skills"
        res = run_installer("--source", str(REPO), "--target", str(target))
        self.assertEqual(0, res.returncode, res.stderr + res.stdout)

        expected_models = {
            "routed-scout": "flash",
            "routed-worker": "inherit",
            "routed-reviewer": "pro",
            "routed-expert": "pro",
        }
        for name, expected_model in expected_models.items():
            agent_file = target / "agents" / f"{name}.md"
            self.assertTrue(agent_file.is_file(), f"missing {agent_file}")
            raw = agent_file.read_text(encoding="utf-8")
            self.assertTrue(raw.startswith("---\n"))
            fm_raw, body = raw[4:].split("\n---\n", 1)
            meta = yaml.safe_load(fm_raw)
            self.assertEqual(name, meta["name"])
            self.assertEqual(expected_model, meta["model"])
            self.assertIsInstance(meta["tools"], list)
            self.assertTrue(meta["tools"])
            if name == "routed-worker":
                self.assertIn("edit_file", meta["tools"])
            else:
                self.assertNotIn("edit_file", meta["tools"])
                self.assertNotIn("write_file", meta["tools"])
            self.assertTrue(body.strip())

    def test_symlink_target_rejected(self) -> None:
        real_dir = self.root / "real-plugin"
        real_dir.mkdir()
        link = self.root / "symlink-plugin"
        link.symlink_to(real_dir)

        res = run_installer("--source", str(REPO), "--target", str(link))
        self.assertNotEqual(0, res.returncode)
        self.assertIn("symbolic links are not accepted", res.stderr)

    def test_path_rewrite_and_antigravity_note(self) -> None:
        target = self.root / "plugins" / "agent-skills"
        res = run_installer("--source", str(REPO), "--target", str(target))
        self.assertEqual(0, res.returncode, res.stderr + res.stdout)

        stats_md = (target / "skills" / "delegation-stats" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn(str(target / "skills" / "delegation-stats" / "scripts" / "collect.py"), stats_md)
        self.assertNotIn("${CODEX_HOME:-$HOME/.codex}/skills/delegation-stats", stats_md)
        self.assertIn("--codex-home", stats_md)

        agy_md = (target / "skills" / "antigravity" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("invoke_subagent", agy_md)


if __name__ == "__main__":
    unittest.main()
