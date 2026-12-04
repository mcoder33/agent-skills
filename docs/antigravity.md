# Установка и использование в Antigravity

[К обзору](../README.md) · [Установка для Codex](installation.md) · [Claude Code](claude-code.md)

Набор `agent-skills` устанавливается в Antigravity как нативный плагин в пользовательский каталог `~/.gemini/config/plugins/agent-skills`. При установке скрипт:

- переносит все 17 навыков без Codex UI-метаданных `agents/openai.yaml`, соблюдая лимит 24 000 байт на `SKILL.md`;
- конвертирует четыре резервных профиля `agents/routed-*.toml` в нативные субагенты Antigravity (`agents/routed-*.md` с YAML-списком `tools` и поддерживаемыми моделями `flash` / `inherit` / `pro`);
- создаёт единый файл правил `rules/AGENTS.md` с отображением инструментов Codex/Claude Code в Antigravity (`invoke_subagent`, `run_command`, `edit_file`, `read_file`, `write_file`, `ask_question`) и опциональным путём `DIALOGUE_VAULT`.

Для личных коллекций Notion используйте отдельный плагин [Collection Skills](https://github.com/mcoder33/collection-skills).

## Установка

Из корня клона `agent-skills`:

```sh
python3 scripts/install_antigravity.py
```

Чтобы сразу привязать карту обсуждений Obsidian, передайте абсолютный путь к хранилищу:

```sh
python3 scripts/install_antigravity.py --vault "$HOME/Documents/Obsidian/Codex"
```

Если часть навыков уже установлена другим плагином (например, `smstech-kit`), дубли можно пропустить флагом `--skip-skills`:

```sh
python3 scripts/install_antigravity.py --skip-skills go-development grafana-dashboards ub-mode
```

## Проверка и валидация

```sh
python3 scripts/install_antigravity.py --check
agy plugin validate --strict ~/.gemini/config/plugins/agent-skills
agy plugin list --json
agy agents
```

Ожидаемый результат — `ANTIGRAVITY DOCTOR: PASS`, успешная строгая валидация без пропущенных файлов, 4 субагента `routed-scout`, `routed-worker`, `routed-reviewer`, `routed-expert` и включённый плагин `agent-skills`.

## Обновление и предпросмотр

```sh
git pull --ff-only
python3 scripts/install_antigravity.py --update --dry-run
python3 scripts/install_antigravity.py --update
python3 scripts/install_antigravity.py --check
```

При `--update` сохраняются заданные ранее `--vault` и `--skip-skills` из маркера `.antigravity-agent-skills.json`, а устаревшие навыки удаляются атомарно.

## Отличия от Codex и Claude Code

- **Подагенты:** вызовы `spawn_agent` / `Agent` в инструкциях соответствуют `invoke_subagent` с профилями `routed-scout` (`flash`), `routed-worker` (`inherit`), `routed-reviewer` (`pro`) и `routed-expert` (`pro`).
- **Навык `antigravity`:** при работе внутри самой сессии Antigravity внутренние подзадачи запускаются через `invoke_subagent`, а внешний CLI `agy --print` используется только по явной просьбе запустить отдельную CLI-сессию Google/Antigravity.
- **Hooks / Runtime / Ретроспектива:** runtime-hooks из [руководства runtime](skill-runtime.md) и [`session-retrospective`](../skills/session-retrospective/SKILL.md) рассчитаны на журналы Codex; в Antigravity `dialogue-explore`, `dialogue-validate` и `nasa` работают по основному контракту карты в Obsidian или чате.
