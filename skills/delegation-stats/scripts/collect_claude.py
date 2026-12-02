#!/usr/bin/env python3
"""Local Claude Code delegation metadata collector. Python 3.11+, standard library only.

Reads Claude Code session transcripts without modifying them and keeps only allowlisted
metadata: identifiers, model and agent-type names, effort levels, timestamps and token counts.
"""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from collect import atomic  # private 0600 atomic writer shared with the Codex collector

UTC = dt.timezone.utc
ZONE = ZoneInfo("Europe/Samara")
MARKER = "<!-- claude-delegation-stats:v1 -->"
TOKENS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens", "thinking_tokens")
INPUT_PARTS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
AGENT_TOOLS = {"Agent", "Task"}
# Claude Code writes client-side placeholders (API errors, interruptions) under this model name.
SYNTHETIC = "<synthetic>"
TABLE = "| Ответы | Input без кэша | Запись кэша | Чтение кэша | Output | Thinking ⊂ output | Всего |"
ALIGN = "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
SAFE = re.compile(r"^[A-Za-z0-9_.:/-]{1,180}$")
ID = re.compile(r"^[a-zA-Z0-9_-]{1,100}$")


def safe(value):
    return value if isinstance(value, str) and SAFE.fullmatch(value) else None


def identifier(value):
    return value if isinstance(value, str) and ID.fullmatch(value) else None


def number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def stamp(value):
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, AttributeError):
        return None


def usage_of(message):
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    details = usage.get("output_tokens_details")
    thinking = details.get("thinking_tokens") if isinstance(details, dict) else None
    return {**{key: number(usage.get(key)) for key in TOKENS[:-1]}, "thinking_tokens": number(thinking)}


def valid(usage):
    if usage["input_tokens"] is None or usage["output_tokens"] is None:
        return False
    return usage["thinking_tokens"] is None or usage["thinking_tokens"] <= usage["output_tokens"]


class Transcripts:
    """Allowlisted observations from one pass over the transcript files."""

    def __init__(self, cutoff, now):
        self.cutoff, self.now = cutoff, now
        self.responses, self.calls, self.turns, self.agents, self.synthetic = {}, {}, {}, {}, set()
        self.scan = {"files": 0, "files_skipped_by_mtime": 0, "unreadable_files": 0,
                     "malformed_lines": 0, "partial_lines": 0}

    def inside(self, moment):
        return moment is not None and self.cutoff <= moment <= self.now

    def read(self, path, owner, session, meta_path=None):
        self.scan["files"] += 1
        try:
            if path.stat().st_mtime < self.cutoff:
                self.scan["files_skipped_by_mtime"] += 1
                return
            self.agents[owner] = {"session": session, "subagent": meta_path is not None,
                                  "meta": subagent_meta(meta_path) if meta_path else None}
            with path.open("rb") as source:
                for record in self.records(source):
                    self.observe(owner, record)
        except OSError:
            self.scan["unreadable_files"] += 1

    def records(self, source):
        """Complete JSON object lines; a line still being written ends the file for this pass."""
        for line in source:
            if not line.endswith(b"\n"):
                self.scan["partial_lines"] += 1
                return
            try:
                record = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                self.scan["malformed_lines"] += 1
                continue
            if isinstance(record, dict):
                yield record

    def observe(self, owner, record):
        moment, message = stamp(record.get("timestamp")), record.get("message")
        if record.get("type") == "system" and record.get("subtype") == "turn_duration":
            self.observe_turn(owner, record, moment)
        elif record.get("type") == "assistant" and isinstance(message, dict):
            self.observe_calls(owner, message)
            self.observe_response(owner, record, message, moment)

    def observe_turn(self, owner, record, moment):
        duration = number(record.get("durationMs"))
        if duration is not None and self.inside(moment):
            self.turns.setdefault(owner, []).append(duration)

    def observe_calls(self, owner, message):
        # Calls are kept regardless of the window: a subagent inside it may come from an older call.
        for block in message.get("content") or []:
            call = agent_call(block)
            if call and call["id"]:
                self.calls[call["id"]] = {**call, "owner": owner}

    def observe_response(self, owner, record, message, moment):
        if not self.inside(moment):
            return
        response, usage = identifier(message.get("id")), usage_of(message)
        if message.get("model") == SYNTHETIC:
            self.synthetic.add(response)
        elif response and usage:
            self.responses.setdefault(response, []).append(
                {"owner": owner, "usage": usage, "model": safe(message.get("model")),
                 "effort": safe(record.get("effort")), "at": moment})


def agent_call(block):
    """Allowlisted arguments of an Agent tool call; None for any other content block."""
    if not isinstance(block, dict) or block.get("type") != "tool_use" or block.get("name") not in AGENT_TOOLS:
        return None
    arguments = block.get("input") if isinstance(block.get("input"), dict) else {}
    return {"id": identifier(block.get("id")), "subagent_type": safe(arguments.get("subagent_type")),
            "model": safe(arguments.get("model")), "effort": safe(arguments.get("effort"))}


def subagent_meta(path):
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    return {"agent_type": safe(meta.get("agentType")), "call": identifier(meta.get("toolUseId")),
            "definition_model": safe(meta.get("model"))}


def scan(home, cutoff, now):
    found = Transcripts(cutoff, now)
    projects = home / "projects"
    for path in sorted(projects.glob("*/*.jsonl")):
        session = identifier(path.stem)
        if session:
            found.read(path, session, session)
    for path in sorted(projects.glob("*/*/subagents/*.jsonl")):
        agent, session = identifier(path.stem), identifier(path.parent.parent.name)
        if agent and session:
            found.read(path, agent, session, path.with_suffix(".meta.json"))
    return found


def aggregate(records):
    result = {"responses": len(records)}
    for key in TOKENS:
        values = [record["usage"][key] for record in records]
        known = [value for value in values if value is not None]
        result[key] = sum(known) if known else None
        result[key + "_unknown_responses"] = len(values) - len(known)
    parts = INPUT_PARTS + ("output_tokens",)
    result["total_tokens"] = sum(result[key] or 0 for key in parts) if records else None
    return result


def accepted_responses(found):
    accepted, conflicts, invalid = [], 0, 0
    for copies in found.responses.values():
        if len({json.dumps([copy["owner"], copy["usage"]]) for copy in copies}) > 1:
            conflicts += 1
        elif not valid(copies[0]["usage"]):
            invalid += 1
        else:
            accepted.append(copies[0])
    return accepted, conflicts, invalid


def agent_row(found, owner, records):
    info = found.agents[owner]
    meta = info["meta"] or {}
    call = found.calls.get(meta.get("call"), {})
    moments = [record["at"] for record in records]
    turns = found.turns.get(owner)
    subagent = info["subagent"]
    return {"agent": owner, "kind": "subagent" if subagent else "main", "session": info["session"],
            "parent": call.get("owner"), "agent_type": meta.get("agent_type"),
            "requested_type": call.get("subagent_type"), "requested_model": call.get("model"),
            "requested_effort": call.get("effort"), "definition_model": meta.get("definition_model"),
            "runtime_models": sorted({record["model"] or "unknown" for record in records}),
            "runtime_efforts": sorted({record["effort"] or "unknown" for record in records}),
            "usage": aggregate(records), "turn_time_ms": sum(turns) if turns else None,
            "span_ms": round((max(moments) - min(moments)) * 1000) if subagent and moments else None,
            "last_observed_at": max(moments) if moments else None}


def report(found, now):
    accepted, conflicts, invalid = accepted_responses(found)
    by_owner, by_model = {}, {}
    for record in accepted:
        by_owner.setdefault(record["owner"], []).append(record)
        by_model.setdefault(record["model"] or "unknown", []).append(record)
    active = sorted(set(by_owner) | set(found.turns))
    agents = [agent_row(found, owner, by_owner.get(owner, [])) for owner in active]
    subagents = [row for row in agents if row["kind"] == "subagent"]
    delegated = [record for record in accepted if found.agents[record["owner"]]["subagent"]]
    main = [record for record in accepted if not found.agents[record["owner"]]["subagent"]]
    return {"schema_version": 1, "generated_at": now.isoformat(), "timezone": "Europe/Samara",
            "window_start": dt.datetime.fromtimestamp(found.cutoff, UTC).isoformat(),
            "totals": aggregate(accepted), "main": aggregate(main), "delegated": aggregate(delegated),
            "models": {model: aggregate(records) for model, records in sorted(by_model.items())},
            "agents": agents, "scan": found.scan,
            "coverage": {"unique_responses_seen": len(found.responses), "accepted_responses": len(accepted),
                         "conflicting_responses_excluded": conflicts, "invalid_responses_excluded": invalid,
                         "synthetic_messages_skipped": len(found.synthetic),
                         "unknown_model_responses": sum(record["model"] is None for record in accepted),
                         "subagents_without_meta": sum(found.agents[row["agent"]]["meta"] is None for row in subagents),
                         "subagents_without_parent_call": sum(row["parent"] is None for row in subagents)}}


def fmt(value):
    return "неизвестно" if value is None else f"{value:,}".replace(",", " ")


def seconds(milliseconds):
    return fmt(None if milliseconds is None else round(milliseconds / 1000))


def usage_cells(row):
    return " | ".join(fmt(row[key]) for key in (*TOKENS, "total_tokens"))


def summary_lines(data):
    generated = dt.datetime.fromisoformat(data["generated_at"]).astimezone(ZONE)
    start = dt.datetime.fromisoformat(data["window_start"]).astimezone(ZONE)
    lines = ["# Делегирование Claude Code", "", f"Обновлено: {generated:%Y-%m-%d %H:%M:%S} Europe/Samara.",
             f"Окно событий: {start:%Y-%m-%d %H:%M} — {generated:%Y-%m-%d %H:%M}.", "",
             "Считается каждый уникальный ответ API (`message.id`) один раз. Input без кэша, запись и чтение кэша —",
             "отдельные непересекающиеся части входа. Thinking входит в output. Фактические списания недоступны.", "",
             "| Группа " + TABLE, ALIGN]
    for label, key in (("Главные сессии", "main"), ("Подагенты", "delegated"), ("Всего", "totals")):
        lines.append(f"| {label} | {data[key]['responses']} | {usage_cells(data[key])} |")
    return lines


def model_lines(data):
    lines = ["", "## По моделям", "", "Модель взята из ответа API, а не из запроса.", "", "| Модель " + TABLE, ALIGN]
    return lines + [f"| {model} | {row['responses']} | {usage_cells(row)} |" for model, row in data["models"].items()]


def subagent_line(row):
    requested = f"{row['requested_model'] or '—'} / {row['requested_effort'] or '—'}"
    return (f"| {row['agent_type'] or 'тип неизвестен'} `{row['agent'][-8:]}` | `{row['session'][:8]}` | {requested} | "
            f"{', '.join(row['runtime_models'])} | {', '.join(row['runtime_efforts'])} | "
            f"{fmt(row['usage']['total_tokens'])} | {seconds(row['span_ms'])} |")


def subagent_lines(data):
    subagents = sorted((row for row in data["agents"] if row["kind"] == "subagent"),
                       key=lambda row: (row["last_observed_at"] or 0, row["agent"]), reverse=True)
    lines = ["", "## Последние подагенты", "",
             "Запрошено — параметры вызова Agent; пусто, если модель или effort не задавались явно.", "",
             "| Подагент | Сессия | Запрошено: модель / effort | Модель ответа | Effort ответа | Токены | Первый → последний ответ, с |",
             "| --- | --- | --- | --- | --- | ---: | ---: |"]
    return lines + [subagent_line(row) for row in subagents[:20]]


def session_line(session, rows):
    own = [row for row in rows if row["kind"] == "main"]
    children = [row for row in rows if row["kind"] == "subagent"]
    turn_times = [row["turn_time_ms"] for row in own if row["turn_time_ms"] is not None]
    return (f"| `{session[:8]}` | {len(children)} | {fmt(sum(row['usage']['total_tokens'] or 0 for row in own))} | "
            f"{fmt(sum(row['usage']['total_tokens'] or 0 for row in children))} | "
            f"{seconds(sum(turn_times) if turn_times else None)} |")


def session_lines(data):
    sessions = {}
    for row in data["agents"]:
        sessions.setdefault(row["session"], []).append(row)
    latest = sorted(sessions, key=lambda key: max(row["last_observed_at"] or 0 for row in sessions[key]), reverse=True)
    lines = ["", "## Последние сессии", "", f"Показано {min(len(latest), 50)} из {len(latest)}; агрегаты выше включают все сессии окна.", "",
             "| Сессия | Подагентов | Токены сессии | Токены подагентов | Сумма ходов, с |", "| --- | ---: | ---: | ---: | ---: |"]
    return lines + [session_line(session, sessions[session]) for session in latest[:50]]


def coverage_lines(data):
    coverage, scan_info = data["coverage"], data["scan"]
    lines = ["", "## Покрытие", "",
             f"Файлов: {scan_info['files']}, пропущено по времени изменения: {scan_info['files_skipped_by_mtime']}, "
             f"недоступно: {scan_info['unreadable_files']}; неверных строк: {scan_info['malformed_lines']}, незавершённых: {scan_info['partial_lines']}.",
             f"Ответов принято: {coverage['accepted_responses']} из {coverage['unique_responses_seen']}; "
             f"исключено с конфликтующими копиями: {coverage['conflicting_responses_excluded']}, с неверным usage: {coverage['invalid_responses_excluded']}; "
             f"служебных сообщений клиента не учтено: {coverage['synthetic_messages_skipped']}.",
             f"Модель ответа неизвестна: {coverage['unknown_model_responses']}; подагентов без meta: {coverage['subagents_without_meta']}, "
             f"без найденного вызова родителя: {coverage['subagents_without_parent_call']}.",
             "Сумма ходов — длительности ходов главной сессии из журнала; время подагентов — от первого до последнего ответа."]
    unknown = [(key, data["totals"][key + "_unknown_responses"]) for key in TOKENS]
    return lines + [f"- {key}: неизвестно в {count} ответах." for key, count in unknown if count]


def dashboard(data):
    sections = (summary_lines, model_lines, subagent_lines, session_lines, coverage_lines)
    return "\n".join(line for section in sections for line in section(data)) + "\n"


def write_dashboard(vault, data):
    path = vault / "Телеметрия" / "Делегирование Claude" / "Дашборд.md"
    if path.exists() and not path.read_text(encoding="utf-8").startswith(MARKER):
        raise ValueError("Refusing to replace an unmanaged telemetry note")
    atomic(path, MARKER + "\n" + dashboard(data))
    return path


def collect(home, days=7, vault=None, now=None):
    now = now or dt.datetime.now(UTC)
    found = scan(home, now.timestamp() - days * 86400, now.timestamp())
    data = report(found, now)
    if vault:
        data["dashboard"] = str(write_dashboard(vault, data))
    return data


def default_claude_home():
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude-home", type=Path, default=default_claude_home())
    parser.add_argument("--vault", type=Path, help="Existing Obsidian vault; only Телеметрия/Делегирование Claude/Дашборд.md is managed")
    parser.add_argument("--days", type=float, default=7)
    args = parser.parse_args()
    if args.days <= 0:
        parser.error("--days must be positive")
    data = collect(args.claude_home.expanduser().resolve(), args.days,
                   args.vault.expanduser().resolve() if args.vault else None)
    print(json.dumps({"responses": data["totals"]["responses"], "tokens": data["totals"]["total_tokens"],
                      "agents": len(data["agents"]), "coverage": data["coverage"], "scan": data["scan"],
                      "dashboard": data.get("dashboard")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
