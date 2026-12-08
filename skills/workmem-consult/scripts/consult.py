#!/usr/bin/env python3
"""Consult the other clients in the active WorkMem owner rule."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile


CLIENTS = ("codex", "antigravity", "kimi")
CLIENT_NAMES = {
    "codex": "codex",
    "google через antigravity": "antigravity",
    "antigravity": "antigravity",
    "kimi code": "kimi",
    "kimi": "kimi",
}
RULE = re.compile(r"посоветуйся с ребятами[»”\"]?\s*,?\s*имею в виду\s+(.+?),\s*исключая\b", re.I)
CHILD = "WORKMEM_CONSULTATION_CHILD"
REQUEST = (
    "Ответь как консультант по переданным данным. Дай самостоятельное мнение. "
    "Для ответа используй только этот текст. Оставь вызовы других клиентов и инструменты отправителю.\n\n"
)


def owner_participants():
    owner = Path.home() / ".local/bin/workmem-owner"
    report = subprocess.run([str(owner), "list"], capture_output=True, text=True, check=True, timeout=20)
    for preference in json.loads(report.stdout):
        match = RULE.search(preference["quote"])
        if match:
            names = re.split(r"\s*,\s*|\s+и\s+", match[1].strip().casefold())
            return tuple(dict.fromkeys(CLIENT_NAMES[name] for name in names))
    raise ValueError("В WorkMem нет действующего правила «посоветуйся с ребятами».")


def targets_for(source, requested, participants):
    targets = [client for client in participants if client != source]
    if requested and requested not in targets:
        raise ValueError("Адресат должен быть другим участником действующего правила WorkMem.")
    return [requested] if requested else targets


def launch(command, cwd, prompt=None):
    with subprocess.Popen(command, cwd=cwd, env={**os.environ, CHILD: "1"}, text=True,
                          stdin=subprocess.PIPE if prompt is not None else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True) as process:
        try:
            stdout, stderr = process.communicate(prompt, timeout=150)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command, stdout, stderr)
        return stdout


def ask_codex(cwd, prompt):
    output = launch(["codex", "exec", "--sandbox", "read-only", "--skip-git-repo-check",
                     "--json", "-"], cwd, prompt)
    events = [json.loads(line) for line in output.splitlines() if line.strip()]
    session = next(event["thread_id"] for event in events if event["type"] == "thread.started")
    answers = [event["item"]["text"] for event in events
               if event["type"] == "item.completed" and event["item"]["type"] == "agent_message"]
    return session, answers[-1]


def failure_reason(diagnostic, default):
    if re.search(r"quota|rate.limit|resource.exhausted|usage.limit", diagnostic, re.I):
        return "Клиент сообщил об ограничении квоты."
    if re.search(r"unauthenticated|sign.in required|not logged in|login required|authentication failed",
                 diagnostic, re.I):
        return "Клиент сообщил об ошибке входа."
    return default


def ask_antigravity(cwd, prompt):
    settings = {"useG1Credits": False, "permissions": {"deny": [
        "write_file(*)", "command(*)", "mcp(*)", "execute_url(*)", "download_url(*)",
    ]}}
    output = launch(["agy", "--sandbox", "--disable-slash-commands", "--settings", json.dumps(settings),
                     "--output-format", "json", "--print", prompt], cwd)
    reply = json.loads(output)
    if reply["status"] != "SUCCESS":
        raise ValueError(failure_reason(str(reply.get("error", "")), "Antigravity не завершил запрос."))
    return reply["conversation_id"], reply["response"]


def ask_kimi(cwd, prompt):
    script = Path(__file__).resolve().parents[2] / "kimi/scripts/ask_kimi.py"
    if not script.is_file():
        raise ValueError("Установите соседний навык kimi.")
    reply = json.loads(launch([sys.executable, str(script), "--cwd", cwd], cwd, prompt))
    return reply["session_id"], reply["answer"]


def ask(client, question):
    invoke = {"codex": ask_codex, "antigravity": ask_antigravity, "kimi": ask_kimi}
    try:
        with tempfile.TemporaryDirectory(prefix=f"workmem-{client}-") as cwd:
            session, answer = invoke[client](cwd, REQUEST + question)
        if not session.strip() or not answer.strip():
            raise ValueError("Клиент не вернул идентификатор сессии или текст ответа.")
        return {"client": client, "session_id": session, "answer": answer}
    except subprocess.CalledProcessError as error:
        reason = failure_reason(f"{error.stderr}\n{error.stdout}", f"CLI завершился с кодом {error.returncode}.")
    except subprocess.TimeoutExpired:
        reason = "Истекло время ожидания ответа."
    except FileNotFoundError as error:
        reason = f"CLI недоступен: {error.filename}."
    except (json.JSONDecodeError, TypeError, IndexError, KeyError, AttributeError, StopIteration):
        reason = "CLI не вернул полный ответ в ожидаемом формате."
    except (OSError, ValueError) as error:
        reason = str(error)
    return {"client": client, "error": reason}


def emit(report):
    print(json.dumps(report, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="source", choices=CLIENTS, required=True)
    parser.add_argument("--to", choices=CLIENTS)
    args = parser.parse_args()
    if os.environ.get(CHILD):
        emit({"error": "Получатель консультации не может запускать её рекурсивно."})
        return 1
    question = sys.stdin.read().strip()
    if not question:
        emit({"error": "Передайте вопрос через stdin."})
        return 1
    try:
        targets = targets_for(args.source, args.to, owner_participants())
    except KeyError:
        emit({"error": "Правило WorkMem содержит неизвестного участника."})
        return 1
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        emit({"error": str(error)})
        return 1
    if not targets:
        emit({"error": "В правиле WorkMem нет другого участника."})
        return 1
    with ThreadPoolExecutor(max_workers=len(targets)) as executor:
        replies = list(executor.map(lambda client: ask(client, question), targets))
    emit({"from": args.source, "replies": replies})
    return int(any("error" in reply for reply in replies))


if __name__ == "__main__":
    sys.exit(main())
