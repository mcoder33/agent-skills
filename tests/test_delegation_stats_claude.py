from contextlib import redirect_stderr, redirect_stdout
import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

# No resolve(): mutation tools overlay the tree with symlinks and must load their own copy.
MODULE = Path(__file__).parents[1] / "skills/delegation-stats/scripts/collect_claude.py"
sys.path.insert(0, str(MODULE.parent))  # the collector imports its sibling, as when run as a script
spec = importlib.util.spec_from_file_location("delegation_stats_claude", MODULE)
stats = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stats)
NOW = dt.datetime(2026, 10, 15, 12, tzinfo=dt.timezone.utc)
TIME = "2026-10-15T11:00:00Z"
SESSION = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-2222-3333-4444-555555555555"
PRIVATE = "PRIVATE-PROMPT-TEXT"


def assistant(message_id, *, model="claude-opus-5-5", effort="high", timestamp=TIME, usage=None, content=None):
    values = {"input_tokens": 10, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 1000,
              "output_tokens": 50, "output_tokens_details": {"thinking_tokens": 20}}
    values.update(usage or {})
    return {"type": "assistant", "timestamp": timestamp, "effort": effort, "sessionId": SESSION,
            "message": {"id": message_id, "model": model, "usage": values,
                        "content": content or [{"type": "text", "text": PRIVATE}]}}


def agent_call(call_id, **arguments):
    return {"type": "tool_use", "id": call_id, "name": "Agent",
            "input": {"description": PRIVATE, "prompt": PRIVATE, **arguments}}


def turn(duration_ms, timestamp=TIME, subtype="turn_duration"):
    return {"type": "system", "subtype": subtype, "durationMs": duration_ms, "timestamp": timestamp}


class ClaudeCollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        self.home, self.vault = base / "claude", base / "vault"
        self.project = self.home / "projects" / "-work-repo"
        self.project.mkdir(parents=True)
        self.vault.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def write(self, path, records, tail="", modified=NOW):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(record) + "\n" for record in records) + tail)
        moment = modified.timestamp() - 60
        os.utime(path, (moment, moment))
        return path

    def session(self, records, tail="", session=SESSION):
        return self.write(self.project / f"{session}.jsonl", records, tail)

    def subagent(self, agent, records, meta, session=SESSION):
        folder = self.project / session / "subagents"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{agent}.meta.json").write_text(json.dumps(meta))
        return self.write(folder / f"{agent}.jsonl", records)

    def collect(self, vault=None):
        return stats.collect(self.home, days=7, vault=vault, now=NOW)

    def agents(self, data):
        return {row["agent"]: row for row in data["agents"]}

    def run_command(self, *arguments):
        output = io.StringIO()
        argv = ["collect_claude.py", "--claude-home", str(self.home), *arguments]
        with mock.patch("sys.argv", argv), redirect_stdout(output), redirect_stderr(io.StringIO()):
            stats.main()
        return json.loads(output.getvalue())

    def test_counts_one_api_response_once_and_keeps_cache_parts_apart(self):
        self.session([assistant("msg_a"), assistant("msg_a"), assistant("msg_a")])
        totals = self.collect()["totals"]
        self.assertEqual(totals["responses"], 1)
        self.assertEqual([totals[key] for key in (*stats.TOKENS, "total_tokens")], [10, 100, 1000, 50, 20, 1160])
        self.assertEqual([totals[key + "_unknown_responses"] for key in stats.TOKENS], [0] * 5)

    def test_missing_usage_parts_stay_unknown_instead_of_being_invented(self):
        usage = {"input_tokens": 10, "output_tokens": 50}
        record = assistant("msg_a")
        record["message"]["usage"] = usage
        self.session([record])
        totals = self.collect()["totals"]
        self.assertEqual([totals[key] for key in (*stats.TOKENS, "total_tokens")], [10, None, None, 50, None, 60])
        self.assertEqual([totals[key + "_unknown_responses"] for key in stats.TOKENS], [0, 1, 1, 0, 1])

    def test_conflicting_copies_of_one_response_are_excluded(self):
        self.session([assistant("msg_a"), assistant("msg_a", usage={"output_tokens": 70}), assistant("msg_b")])
        data = self.collect()
        self.assertEqual(data["totals"]["responses"], 1)
        self.assertEqual(data["coverage"]["conflicting_responses_excluded"], 1)

    def test_synthetic_client_messages_are_not_api_responses(self):
        zero = {key: 0 for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")}
        zero["output_tokens_details"] = {"thinking_tokens": 0}
        self.session([assistant("msg_err", model="<synthetic>", usage=zero), assistant("msg_a")])
        data = self.collect()
        self.assertEqual((data["totals"]["responses"], list(data["models"])), (1, ["claude-opus-5-5"]))
        self.assertEqual(data["coverage"]["synthetic_messages_skipped"], 1)

    def test_invalid_usage_is_excluded(self):
        self.session([assistant("msg_a", usage={"output_tokens_details": {"thinking_tokens": 80}}),
                      assistant("msg_b", usage={"output_tokens": None}),
                      assistant("msg_c", usage={"output_tokens_details": {"thinking_tokens": 50}})])
        data = self.collect()
        self.assertEqual(data["totals"]["responses"], 1)
        self.assertEqual(data["coverage"]["invalid_responses_excluded"], 2)

    def test_subagent_is_linked_to_the_call_that_requested_it(self):
        call = agent_call("toolu_1", subagent_type="Explore", model="haiku", effort="low")
        self.session([assistant("msg_main", content=[call])])
        self.subagent("agent-a1", [assistant("msg_sub", model="claude-haiku-5-5", effort="low",
                                             usage={"output_tokens": 30, "output_tokens_details": {"thinking_tokens": 0}})],
                      {"agentType": "Explore", "toolUseId": "toolu_1", "spawnDepth": 1, "description": PRIVATE})
        data = self.collect()
        agent = self.agents(data)["agent-a1"]
        self.assertEqual((agent["parent"], agent["session"], agent["agent_type"]), (SESSION, SESSION, "Explore"))
        self.assertEqual((agent["requested_model"], agent["requested_effort"]), ("haiku", "low"))
        self.assertEqual((agent["runtime_models"], agent["runtime_efforts"]), (["claude-haiku-5-5"], ["low"]))
        self.assertEqual((data["delegated"]["output_tokens"], data["delegated"]["thinking_tokens"]), (30, 0))
        self.assertEqual(data["main"]["output_tokens"], 50)
        self.assertEqual((data["coverage"]["subagents_without_meta"], data["coverage"]["subagents_without_parent_call"]), (0, 0))

    def test_subagent_time_runs_from_its_first_to_its_last_response(self):
        self.session([assistant("msg_main")])
        self.subagent("agent-a1", [assistant("msg_1", timestamp="2026-10-15T11:00:00Z"),
                                   assistant("msg_2", timestamp="2026-10-15T11:00:30Z")], {"agentType": "Explore"})
        agents = self.agents(self.collect())
        self.assertEqual((agents["agent-a1"]["span_ms"], agents[SESSION]["span_ms"]), (30000, None))

    def test_nested_subagent_parent_is_the_calling_subagent(self):
        self.session([assistant("msg_main", content=[agent_call("toolu_1")])])
        self.subagent("agent-a1", [assistant("msg_a1", content=[agent_call("toolu_2")])],
                      {"agentType": "general-purpose", "toolUseId": "toolu_1"})
        self.subagent("agent-a2", [assistant("msg_a2")], {"agentType": "Explore", "toolUseId": "toolu_2"})
        agent = self.agents(self.collect())["agent-a2"]
        self.assertEqual((agent["parent"], agent["session"]), ("agent-a1", SESSION))

    def test_subagent_without_known_call_keeps_session_and_reports_missing_link(self):
        self.session([assistant("msg_main")])
        self.subagent("agent-a1", [assistant("msg_a1")], {"agentType": "Explore", "toolUseId": "toolu_missing"})
        data = self.collect()
        agent = self.agents(data)["agent-a1"]
        self.assertEqual((agent["parent"], agent["session"]), (None, SESSION))
        self.assertEqual(data["coverage"]["subagents_without_parent_call"], 1)

    def test_subagent_without_meta_is_still_delegated(self):
        self.session([assistant("msg_main")])
        self.write(self.project / SESSION / "subagents" / "agent-a1.jsonl", [assistant("msg_a1")])
        data = self.collect()
        self.assertEqual(self.agents(data)["agent-a1"]["kind"], "subagent")
        self.assertEqual((data["delegated"]["responses"], data["coverage"]["subagents_without_meta"]), (1, 1))

    def test_unexpected_records_and_files_are_ignored_without_failing(self):
        no_usage = assistant("msg_no_usage")
        no_usage["message"]["usage"] = "n/a"
        self.session([["not", "an", "object"], {"type": "user", "timestamp": TIME},
                      assistant("msg_bad_time", timestamp="yesterday"), no_usage, assistant("msg_a")])
        self.write(self.project / "not.an.identifier.jsonl", [assistant("msg_foreign")])
        (self.project / f"{OTHER}.jsonl").mkdir()
        folder = self.project / SESSION / "subagents"
        self.write(folder / "agent-a1.jsonl", [assistant("msg_a1")])
        self.write(folder / "not.an.agent.jsonl", [assistant("msg_foreign_agent")])
        (folder / "agent-a1.meta.json").write_text("[]")
        data = self.collect()
        self.assertEqual((data["totals"]["responses"], data["delegated"]["responses"]), (2, 1))
        self.assertEqual(data["coverage"]["subagents_without_meta"], 1)
        self.assertEqual((data["scan"]["files"], data["scan"]["unreadable_files"]), (3, 1))

    def test_events_before_the_window_are_not_counted(self):
        self.session([assistant("msg_old", timestamp="2026-10-01T00:00:00Z"), assistant("msg_new")])
        self.assertEqual(self.collect()["totals"]["responses"], 1)

    def test_files_untouched_since_the_window_start_are_skipped(self):
        self.write(self.project / f"{SESSION}.jsonl", [assistant("msg_a")], modified=NOW - dt.timedelta(days=30))
        data = self.collect()
        self.assertEqual((data["totals"]["responses"], data["scan"]["files"], data["scan"]["files_skipped_by_mtime"]), (0, 1, 1))

    def test_partial_and_malformed_lines_are_reported(self):
        self.session([assistant("msg_a")], tail='{"broken": \n{"type": "assistant"')
        data = self.collect()
        self.assertEqual(data["totals"]["responses"], 1)
        self.assertEqual((data["scan"]["malformed_lines"], data["scan"]["partial_lines"]), (1, 1))

    def test_only_turn_durations_inside_the_window_are_summed(self):
        self.session([assistant("msg_a"), turn(1500), turn(2500), turn(9000, timestamp="2026-10-01T00:00:00Z"),
                      turn(7000, subtype="api_error")])
        self.assertEqual(self.agents(self.collect())[SESSION]["turn_time_ms"], 4000)

    def test_dashboard_is_a_marked_private_note_with_session_and_subagent_rows(self):
        self.session([assistant("msg_main", content=[agent_call("toolu_1", model="haiku")]), turn(1500), turn(2500)])
        self.subagent("agent-a1", [assistant("msg_sub", model="claude-haiku-5-5", usage={"output_tokens": 30})],
                      {"agentType": "Explore", "toolUseId": "toolu_1", "description": PRIVATE})
        path = Path(self.collect(self.vault)["dashboard"])
        text = path.read_text(encoding="utf-8")
        self.assertEqual(path, self.vault / "Телеметрия" / "Делегирование Claude" / "Дашборд.md")
        self.assertTrue(text.startswith(stats.MARKER))
        self.assertIn("| Explore `agent-a1` | `11111111` | haiku / — | claude-haiku-5-5 | high | 1 140 | 0 |", text)
        self.assertIn("| `11111111` | 1 | 1 160 | 1 140 | 4 |", text)
        self.assertNotIn(PRIVATE, text)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_dashboard_lists_the_newest_sessions_and_subagents_first(self):
        self.session([assistant("msg_old", timestamp="2026-10-14T10:00:00Z")])
        self.subagent("agent-old", [assistant("msg_old_sub", timestamp="2026-10-14T10:00:00Z")], {"agentType": "Old"})
        self.session([assistant("msg_new")], session=OTHER)
        self.subagent("agent-new", [assistant("msg_new_sub")], {"agentType": "New"}, session=OTHER)
        text = Path(self.collect(self.vault)["dashboard"]).read_text(encoding="utf-8")
        self.assertLess(text.index("| New `"), text.index("| Old `"))
        self.assertLess(text.index(f"| `{OTHER[:8]}` | 1 |"), text.index(f"| `{SESSION[:8]}` | 1 |"))

    def test_repeated_runs_replace_their_own_dashboard(self):
        self.session([assistant("msg_a")])
        first = Path(self.collect(self.vault)["dashboard"])
        self.session([assistant("msg_a"), assistant("msg_b")])
        second = Path(self.collect(self.vault)["dashboard"])
        self.assertEqual(first, second)
        self.assertIn("| Всего | 2 |", second.read_text(encoding="utf-8"))

    def test_unmanaged_note_is_never_replaced(self):
        target = self.vault / "Телеметрия" / "Делегирование Claude" / "Дашборд.md"
        target.parent.mkdir(parents=True)
        target.write_text("my own note")
        self.session([assistant("msg_a")])
        with self.assertRaises(ValueError):
            self.collect(self.vault)
        self.assertEqual(target.read_text(), "my own note")

    def test_summary_keeps_only_allowlisted_metadata(self):
        self.session([assistant("msg_main", content=[agent_call("toolu_1", model="haiku")])])
        self.subagent("agent-a1", [assistant("msg_sub")], {"agentType": "Explore", "toolUseId": "toolu_1", "description": PRIVATE})
        self.assertNotIn(PRIVATE, json.dumps(self.collect(), ensure_ascii=False))

    def test_command_line_prints_a_compact_summary(self):
        recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).isoformat()
        self.write(self.project / f"{SESSION}.jsonl", [assistant("msg_a", timestamp=recent)],
                   modified=dt.datetime.now(dt.timezone.utc))
        printed = self.run_command("--vault", str(self.vault), "--days", "1")
        self.assertEqual(printed["responses"], 1)
        self.assertTrue(printed["dashboard"].endswith("Дашборд.md"))

    def test_command_line_rejects_an_empty_window(self):
        with self.assertRaises(SystemExit):
            self.run_command("--days", "0")


if __name__ == "__main__":
    unittest.main()
