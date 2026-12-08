import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_kimi_direct import FAKE_KIMI


CLIENT = Path(__file__).absolute().parents[1] / "skills/workmem-consult/scripts/consult.py"
RULE = "Когда я прошу посоветуйся с ребятами, имею в виду Codex, Google через Antigravity и Kimi Code, исключая текущий клиент."
FAKE_CODEX = """#!/usr/bin/env python3
import json, os, sys
assert '--sandbox' in sys.argv and 'read-only' in sys.argv
assert 'literal $HOME' in sys.stdin.read()
if os.environ.get('FAIL_CODEX'):
    sys.exit('authentication failed')
print(json.dumps({'type': 'thread.started', 'thread_id': 'codex-session'}))
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Codex progress'}}))
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'More progress'}}))
print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message',
                                                   'text': '' if os.environ.get('EMPTY_CODEX') else 'Codex answer'}}))
"""
FAKE_GOOGLE = """#!/usr/bin/env python3
import json, os, sys
assert 'literal $HOME' in sys.argv[-1]
settings = json.loads(sys.argv[sys.argv.index('--settings') + 1])
assert settings['useG1Credits'] is False
assert 'command(*)' in settings['permissions']['deny']
ok = os.environ.get('FAIL_GOOGLE') is None
print(json.dumps({'status': 'SUCCESS' if ok else 'FAILED',
                  'error': '' if ok else 'quota exhausted',
                  'conversation_id': 'google-session', 'response': 'Google answer' if ok else ''}))
"""


class ConsultationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        self.env = dict(os.environ, HOME=str(self.home), RPC_LOG=str(self.home / "rpc.log"),
                        PATH=os.pathsep.join([str(self.bin), str(Path(sys.executable).parent), os.environ["PATH"]]))
        self.executable("codex", FAKE_CODEX)
        self.executable("agy", FAKE_GOOGLE)
        self.executable("kimi", FAKE_KIMI)
        self.policy(RULE)

    def executable(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def policy(self, quote):
        report = json.dumps([{"quote": quote, "source_id": "fixture"}], ensure_ascii=False)
        self.executable("workmem-owner", "#!/usr/bin/env python3\nprint(" + repr(report) + ")\n")

    def consult(self, client, *options, prompt="literal $HOME", check=True):
        result = subprocess.run([sys.executable, str(CLIENT), "--from", client, *options], input=prompt,
                                text=True, capture_output=True, env=self.env, timeout=12, check=check)
        return json.loads(result.stdout), result

    def test_three_clients_call_each_of_the_other_two(self):
        expected = {"codex": ("codex-session", "Codex answer"),
                    "antigravity": ("google-session", "Google answer"),
                    "kimi": ("synthetic-session", "one two")}
        for client in expected:
            with self.subTest(client=client):
                report, _ = self.consult(client)
                replies = {r["client"]: (r["session_id"], r["answer"]) for r in report["replies"]}
                self.assertEqual(report["from"], client)
                self.assertEqual(replies, {peer: value for peer, value in expected.items() if peer != client})

    def test_reads_active_rule_on_each_call(self):
        self.policy("Когда я прошу посоветуйся с ребятами, имею в виду Codex и Kimi, исключая текущий клиент.")
        report, _ = self.consult("codex")
        self.assertEqual([r["client"] for r in report["replies"]], ["kimi"])

    def test_owner_failure_rejects_even_a_well_formed_response(self):
        owner = self.bin / "workmem-owner"
        owner.write_text(owner.read_text() + "raise SystemExit(1)\n")
        report, process = self.consult("codex", check=False)
        self.assertEqual(process.returncode, 1)
        self.assertIn("error", report)
        self.assertFalse((self.home / "rpc.log").exists())

    def test_requires_source_before_starting_any_consultation(self):
        process = subprocess.run([sys.executable, str(CLIENT)], input="literal $HOME",
                                 text=True, capture_output=True, env=self.env, timeout=12)
        self.assertEqual(process.returncode, 2)
        self.assertIn("--from", process.stderr)
        self.assertFalse((self.home / "rpc.log").exists())

    def test_unavailable_or_unsafe_targets_do_not_trigger_calls(self):
        for quote in ("Заметка о консультации", RULE.replace("Kimi Code", "Claude")):
            self.policy(quote)
            report, process = self.consult("codex", check=False)
            self.assertNotEqual(process.returncode, 0)
            self.assertIn("error", report)
            self.assertFalse((self.home / "rpc.log").exists())

    def test_can_target_one_peer_and_reject_self(self):
        report, _ = self.consult("codex", "--to", "kimi")
        self.assertEqual([r["client"] for r in report["replies"]], ["kimi"])
        report, process = self.consult("codex", "--to", "codex", check=False)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("error", report)

    def test_partial_failure_preserves_answer(self):
        self.env["FAIL_GOOGLE"] = "1"
        report, process = self.consult("codex", check=False)
        self.assertNotEqual(process.returncode, 0)
        replies = {r["client"]: r for r in report["replies"]}
        self.assertIn("квоты", replies["antigravity"]["error"])
        self.assertIn("квоты", process.stdout)
        self.assertEqual(replies["kimi"]["answer"], "one two")

    def test_provider_exit_reports_authentication_failure(self):
        self.env["FAIL_CODEX"] = "1"
        report, process = self.consult("kimi", "--to", "codex", check=False)
        self.assertEqual(process.returncode, 1)
        self.assertIn("ошибке входа", report["replies"][0]["error"])

    def test_empty_provider_answer_is_a_failure(self):
        self.env["EMPTY_CODEX"] = "1"
        report, process = self.consult("kimi", "--to", "codex", check=False)
        self.assertEqual(process.returncode, 1)
        self.assertIn("текст ответа", report["replies"][0]["error"])

    def test_empty_question_or_owner_roster_has_no_calls(self):
        for prompt, quote in (("", RULE),
                              ("literal $HOME", "Когда я прошу посоветуйся с ребятами, имею в виду Codex, исключая текущий клиент.")):
            with self.subTest(quote=quote):
                self.policy(quote)
                report, process = self.consult("codex", prompt=prompt, check=False)
                self.assertEqual(process.returncode, 1)
                self.assertIn("error", report)
                self.assertFalse((self.home / "rpc.log").exists())

    def test_nested_consultation_is_rejected(self):
        self.env["WORKMEM_CONSULTATION_CHILD"] = "1"
        report, process = self.consult("kimi", check=False)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("error", report)
        self.assertFalse((self.home / "rpc.log").exists())

    def test_timeout_cleans_up_process_group(self):
        spec = importlib.util.spec_from_file_location("consult", CLIENT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with patch.object(module.subprocess, "Popen") as popen, patch.object(module.os, "killpg") as kill:
            process = popen.return_value.__enter__.return_value
            process.pid = 42
            process.communicate.side_effect = [subprocess.TimeoutExpired(["kimi"], 150), ("", "")]
            with self.assertRaises(subprocess.TimeoutExpired):
                module.launch(["kimi"], self.home, "question")
            self.assertTrue(popen.call_args.kwargs["start_new_session"])
            kill.assert_called_once_with(42, module.signal.SIGKILL)
            self.assertEqual(process.communicate.call_count, 2)


if __name__ == "__main__":
    unittest.main()
