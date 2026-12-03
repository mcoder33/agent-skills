#!/usr/bin/env python3
"""Install, update, or check agent-skills as a native Antigravity plugin."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import tomllib
from datetime import datetime, timezone
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_NAME = "agent-skills"
MARKER_NAME = ".antigravity-agent-skills.json"
SKILL_BODY_SOFT_LIMIT = 22_500
SKILL_BODY_HARD_LIMIT = 24_000
CHUNK_MAX_BYTES = 35_000
CHUNK_MAX_LINES = 600
MAX_RULE_BYTES = 24_000

ALLOWED_AGENT_MODELS = {"inherit", "flash", "flash_lite", "pro"}
AGENT_MAPPINGS = {
    "routed-scout": {
        "model": "flash",
        "tools": ["read_file", "run_command"],
    },
    "routed-worker": {
        "model": "inherit",
        "tools": ["read_file", "edit_file", "write_file", "run_command"],
    },
    "routed-reviewer": {
        "model": "pro",
        "tools": ["read_file", "run_command"],
    },
    "routed-expert": {
        "model": "pro",
        "tools": ["read_file", "run_command"],
    },
}

HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class InstallError(Exception):
    pass


def default_target() -> Path:
    base = (
        os.environ.get("ANTIGRAVITY_CONFIG_DIR")
        or os.environ.get("GEMINI_CONFIG_DIR")
        or str(Path.home() / ".gemini" / "config")
    )
    return Path(base).expanduser().resolve(strict=False) / "plugins" / PLUGIN_NAME


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def reject_symlink(path: Path, label: str = "managed path") -> None:
    if path.is_symlink():
        raise InstallError(f"symbolic links are not accepted at {label}: {path}")


def read_json(path: Path) -> dict:
    if not path.is_file():
        raise InstallError(f"missing JSON file: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InstallError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise InstallError(f"JSON object required in {path}")
    return data


def validate_source(source: Path) -> dict:
    if not source.is_dir():
        raise InstallError(f"source directory does not exist: {source}")
    for rel in (".antigravity-plugin/plugin.json", "skills", "agents", "scripts/install_antigravity.py"):
        if not (source / rel).exists():
            raise InstallError(f"source repository incomplete; missing {rel}: {source}")
    for item in source.rglob("*"):
        if item.is_symlink():
            raise InstallError(f"source contains symbolic link: {item}")
    manifest = read_json(source / ".antigravity-plugin" / "plugin.json")
    if manifest.get("name") != PLUGIN_NAME:
        raise InstallError(f"manifest name must be {PLUGIN_NAME!r}")
    if manifest.get("skills") != "./skills/":
        raise InstallError("manifest must declare \"skills\": \"./skills/\"")
    if not isinstance(manifest.get("version"), str) or not manifest["version"].strip():
        raise InstallError("manifest must declare a non-empty version")
    return manifest


def split_frontmatter(text: str) -> tuple[str | None, str]:
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return None, normalized
    end = normalized.find("\n---\n", 4)
    if end < 0:
        if normalized.endswith("\n---"):
            return normalized[4:-4], ""
        return None, normalized
    return normalized[4:end], normalized[end + 5:]


def parse_simple_frontmatter(frontmatter: str) -> dict:
    """Parse flat + 1-level nested / list YAML frontmatter using stdlib only."""
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(frontmatter)
        return loaded if isinstance(loaded, dict) else {}
    except ImportError:
        pass

    result: dict = {}
    lines = frontmatter.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if not line.strip() or line.lstrip().startswith("#"):
            idx += 1
            continue
        if ":" not in line or line.startswith((" ", "\t", "-")):
            idx += 1
            continue
        key, rest = line.split(":", 1)
        key = key.strip()
        val = rest.strip()
        if val in (">", "|-", "|", ">-"):
            block: list[str] = []
            idx += 1
            while idx < len(lines) and (lines[idx].startswith((" ", "\t")) or not lines[idx].strip()):
                block.append(lines[idx].strip())
                idx += 1
            result[key] = " ".join(part for part in block if part)
            continue
        if not val:
            items: list[str] = []
            nested: dict[str, str] = {}
            idx += 1
            while idx < len(lines) and lines[idx].startswith((" ", "\t")):
                stripped = lines[idx].strip()
                if stripped.startswith("- "):
                    items.append(stripped[2:].strip().strip('"\''))
                elif ":" in stripped:
                    nk, nv = stripped.split(":", 1)
                    nested[nk.strip()] = nv.strip().strip('"\'')
                idx += 1
            result[key] = items if items else nested
            continue
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            result[key] = [p.strip().strip('"\'') for p in inner.split(",") if p.strip()] if inner else []
        else:
            result[key] = val.strip('"\'')
        idx += 1
    return result


def yaml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _update_fence_state(line: str, active: str | None) -> str | None:
    match = FENCE_RE.match(line)
    if not match:
        return active
    marker = match.group(1)
    if active is None:
        return marker[0]
    if marker[0] == active and line.strip() == marker:
        return None
    return active


def split_chunks(body: str, *, first_limit: int, next_limit: int, max_lines: int) -> list[str]:
    """Split Markdown body without bisecting fenced code blocks."""
    lines = body.splitlines(keepends=True)
    chunks: list[str] = []
    current: list[str] = []
    current_bytes = 0
    fence_char: str | None = None
    safe_idx = 0
    limit = first_limit

    for line in lines:
        line_bytes = len(line.encode("utf-8"))
        if current and (current_bytes + line_bytes > limit or len(current) >= max_lines):
            if fence_char is not None and safe_idx > 0:
                chunks.append("".join(current[:safe_idx]))
                carried = current[safe_idx:] + [line]
                current = carried
                current_bytes = sum(len(item.encode("utf-8")) for item in current)
                fence_char = None
                safe_idx = 0
                for idx, item in enumerate(current):
                    if fence_char is None and HEADING_RE.match(item) and idx > 0:
                        safe_idx = idx
                    fence_char = _update_fence_state(item, fence_char)
                    if fence_char is None and not item.strip():
                        safe_idx = idx + 1
                limit = next_limit
                continue
            chunks.append("".join(current))
            current = [line]
            current_bytes = line_bytes
            fence_char = _update_fence_state(line, None)
            safe_idx = 1 if (fence_char is None and not line.strip()) else 0
            limit = next_limit
            continue

        if fence_char is None and HEADING_RE.match(line) and current:
            safe_idx = len(current)
        current.append(line)
        current_bytes += line_bytes
        fence_char = _update_fence_state(line, fence_char)
        if fence_char is None and not line.strip():
            safe_idx = len(current)

    if current:
        chunks.append("".join(current))
    return chunks


def chunk_oversized_skill(skill_md: Path, staging: Path, target_root: Path) -> None:
    text = skill_md.read_text(encoding="utf-8")
    frontmatter, body = split_frontmatter(text)
    if frontmatter is None:
        return
    if len(body.encode("utf-8")) <= SKILL_BODY_SOFT_LIMIT:
        return

    references_dir = skill_md.parent / "references"
    references_dir.mkdir(parents=True, exist_ok=True)
    raw_chunks = split_chunks(body, first_limit=19_000, next_limit=CHUNK_MAX_BYTES, max_lines=CHUNK_MAX_LINES)
    if len(raw_chunks) <= 1:
        return

    part_paths: list[Path] = []
    for index in range(2, len(raw_chunks) + 1):
        candidate = references_dir / f"antigravity-part-{index:02d}.md"
        suffix = 0
        while candidate.exists():
            suffix += 1
            candidate = references_dir / f"antigravity-part-{index:02d}-{suffix}.md"
        part_paths.append(candidate)

    installed_paths = [target_root / p.relative_to(staging) for p in part_paths]
    for idx, part_path in enumerate(part_paths):
        chunk = raw_chunks[idx + 1]
        header = f"<!-- Antigravity split part {idx + 2}/{len(raw_chunks)} of {skill_md.parent.name}/SKILL.md -->\n\n"
        if idx + 1 < len(part_paths):
            footer = f"\n\n---\n**Continue reading:** `{installed_paths[idx + 1]}`\n"
        else:
            footer = "\n\n---\n*(End of split skill instructions)*\n"
        part_path.write_text(header + chunk + footer, encoding="utf-8", newline="\n")

    links_list = "\n".join(f"- Part {i + 2}: `{p}`" for i, p in enumerate(installed_paths))
    notice = (
        "> [!IMPORTANT]\n"
        "> Antigravity loads only the first 24,000 bytes of `SKILL.md`. This skill was split at install time.\n"
        "> **Before executing later steps**, read the remaining parts via `read_file`:\n"
        f"{links_list}\n\n"
    )
    footer = f"\n\n---\n**Continue immediately with Part 2 via `read_file`:** `{installed_paths[0]}`\n"
    new_body = notice + raw_chunks[0] + footer
    if len(new_body.encode("utf-8")) >= SKILL_BODY_HARD_LIMIT:
        raise InstallError(f"split SKILL.md still exceeds {SKILL_BODY_HARD_LIMIT} bytes: {skill_md}")
    skill_md.write_text(f"---\n{frontmatter}\n---\n{new_body}", encoding="utf-8", newline="\n")


def rewrite_skill_paths(skill_name: str, text: str, target_root: Path) -> str:
    """Rewrite bundled script/reference paths from ~/.codex/skills to installed Antigravity paths."""
    installed_skill = str(target_root / "skills" / skill_name)
    text = re.sub(
        r"\$\{CODEX_HOME:-\$HOME/\.codex\}/skills/" + re.escape(skill_name),
        installed_skill,
        text,
    )
    text = re.sub(
        r"~/\.codex/skills/" + re.escape(skill_name),
        installed_skill,
        text,
    )
    if skill_name == "antigravity":
        fm, body = split_frontmatter(text)
        note = (
            "> [!NOTE]\n"
            "> **Antigravity runtime:** Если ты уже запущен внутри Antigravity, для обычных внутренних "
            "субагентов используй `invoke_subagent` (`routed-scout`, `routed-worker`, `routed-reviewer`, "
            "`routed-expert`), а внешний CLI `agy --print` вызывай только когда пользователь явно просит "
            "отдельную внешнюю CLI-сессию Google/Antigravity.\n\n"
        )
        if fm is not None and "**Antigravity runtime:**" not in body:
            text = f"---\n{fm}\n---\n\n{note}{body.lstrip()}"
    return text


def copy_skill_dir(src_dir: Path, dst_dir: Path, target_root: Path) -> None:
    skill_name = src_dir.name
    dst_dir.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(src_dir):
        rel_root = Path(root).relative_to(src_dir)
        # Omit Codex UI metadata directory so `agy plugin validate --strict` sees zero skipped files.
        dirs[:] = [
            d for d in sorted(dirs)
            if d != "__pycache__" and not (rel_root == Path(".") and d == "agents")
        ]
        target_sub = dst_dir / rel_root
        target_sub.mkdir(parents=True, exist_ok=True)
        for fname in sorted(files):
            if fname in {".DS_Store"} or fname.endswith(".pyc"):
                continue
            src_file = Path(root) / fname
            dst_file = target_sub / fname
            if fname == "SKILL.md" and rel_root == Path("."):
                adapted = rewrite_skill_paths(skill_name, src_file.read_text(encoding="utf-8"), target_root)
                dst_file.write_text(adapted, encoding="utf-8", newline="\n")
            else:
                shutil.copy2(src_file, dst_file)


def convert_agents(source: Path, staging: Path) -> list[str]:
    agents_src = source / "agents"
    agents_dst = staging / "agents"
    agents_dst.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []
    for toml_path in sorted(agents_src.glob("*.toml")):
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        name = data.get("name") or toml_path.stem
        mapping = AGENT_MAPPINGS.get(name)
        if mapping is None:
            raise InstallError(f"unsupported agent profile without Antigravity mapping: {toml_path.name}")
        description = str(data.get("description") or "").strip()
        if not description:
            raise InstallError(f"agent profile missing description: {toml_path.name}")
        instructions = str(data.get("developer_instructions") or "").strip()
        if not instructions:
            raise InstallError(f"agent profile missing developer_instructions: {toml_path.name}")
        tools_yaml = "\n".join(f"  - {tool}" for tool in mapping["tools"])
        content = (
            f"---\n"
            f"name: {yaml_quote(name)}\n"
            f"description: {yaml_quote(description)}\n"
            f"model: {mapping['model']}\n"
            f"tools:\n{tools_yaml}\n"
            f"---\n\n"
            f"{instructions}\n"
        )
        (agents_dst / f"{name}.md").write_text(content, encoding="utf-8", newline="\n")
        installed.append(name)
    return installed


def write_rules(staging: Path, target_root: Path, vault_path: str | None) -> None:
    rules_dir = staging / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    vault_block = (
        f"DIALOGUE_VAULT: {vault_path}\n"
        "Веди карту обсуждений только в указанном vault; если путь недоступен, продолжай в чате и честно сообщи, что карта не обновлена.\n"
        if vault_path
        else "DIALOGUE_VAULT не настроен при установке: веди карту обсуждений в чате либо используй явно указанный пользователем каталог.\n"
    )
    content = f"""# agent-skills — Antigravity Runtime Compatibility

Установленный корень плагина `agent-skills`: `{target_root}`

## Соответствие инструментов и вызовов
- Вызов навыков из примеров (`$имя-навыка` или `/плагин:имя-навыка`) соответствует навыкам плагина `agent-skills` (например, `clear-communication`, `adaptive-dialogue`, `dialogue-explore`, `dialogue-validate`, `nasa`, `effort`, `checks`, `model-router`, `orchestrate`, `go-development`, `ub-mode`, `grafana-dashboards`).
- Замена инструментов Codex/Claude Code в Antigravity:
  - `spawn_agent` / `Agent` → `invoke_subagent(TypeName="routed-scout"|"routed-worker"|"routed-reviewer"|"routed-expert", Role=..., Prompt=...)`
  - `exec_command` / `Bash` / `Grep` / `Glob` → `run_command`
  - `apply_patch` / `Edit` → `edit_file`
  - `Read` → `read_file`, `Write` → `write_file`
  - `AskUserQuestion` → `ask_question` (или прямой вопрос в тексте)
- При работе уже внутри Antigravity не вызывай `agy --print` рекурсивно для обычных внутренних подзадач — используй `invoke_subagent`. Внешний CLI `agy` запускай только при явной просьбе открыть отдельную CLI-сессию.
- Скрипты навыков в примерах с префиксом `scripts/...` запускай от каталога соответствующего навыка в `{target_root}/skills/<навык>/scripts/...`.

## Постоянные правила набора
- Для содержательных объяснений, исследований, планов и отчётов применяй `clear-communication` (ориентир 80%: точность фактов, числа с контекстом и ограничения; HTML/презентации только по запросу).
- Постепенно подстраивай тон, подробность и темп по `adaptive-dialogue` (прямые текущие поправки важнее догадок; не сохраняй секреты или личные переписки).
- Для совместного разбора сложной или неясной проблемы используй `dialogue-explore`, для совместной валидации плана — `dialogue-validate` (без принудительного интервью для простых вопросов, конкретных поручений и явного автономного режима).
- При явном включении делегации или оркестрации (`orchestrate` / `model-router`) распределяй подзадачи через `routed-scout` (flash, read-only), `routed-worker` (inherit, правки в выделенной области), `routed-reviewer` (pro, read-only ревью), `routed-expert` (pro, сложные противоречия). Исполнители не делегируют рекурсивно; до 3 параллельных субагентов на независимые задачи.
- Codex runtime hooks и `session-retrospective` не переносятся в Antigravity: dialogue-навыки работают напрямую по контракту карты.

## Карта обсуждений (Obsidian)
{vault_block}"""
    raw = content.encode("utf-8")
    if len(raw) >= MAX_RULE_BYTES:
        raise InstallError(f"generated rules/AGENTS.md exceeds {MAX_RULE_BYTES} bytes")
    (rules_dir / "AGENTS.md").write_text(content, encoding="utf-8", newline="\n")


def compute_tree_digest(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and p.name != MARKER_NAME):
        rel = path.relative_to(root).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(path.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def build_stage(
    source: Path,
    staging: Path,
    target_root: Path,
    *,
    vault: str | None,
    skip_skills: set[str],
    manifest: dict,
) -> tuple[list[str], list[str]]:
    plugin_dir = staging / ".antigravity-plugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    skills_src = source / "skills"
    skills_dst = staging / "skills"
    skills_dst.mkdir(parents=True, exist_ok=True)
    installed_skills: list[str] = []
    for item in sorted(skills_src.iterdir()):
        if not item.is_dir() or not (item / "SKILL.md").is_file():
            continue
        if item.name in skip_skills:
            continue
        dst = skills_dst / item.name
        copy_skill_dir(item, dst, target_root)
        chunk_oversized_skill(dst / "SKILL.md", staging, target_root)
        installed_skills.append(item.name)

    if not installed_skills:
        raise InstallError("no skills selected for installation")

    installed_agents = convert_agents(source, staging)
    write_rules(staging, target_root, vault)
    marker = {
        "plugin": PLUGIN_NAME,
        "version": manifest["version"],
        "source": str(source.resolve()),
        "vault": vault,
        "skip_skills": sorted(skip_skills),
        "installed_at": utc_now(),
        "digest": compute_tree_digest(staging),
    }
    marker_path = staging / MARKER_NAME
    marker_path.write_text(json.dumps(marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    if os.name == "posix":
        os.chmod(marker_path, 0o600)
    return installed_skills, installed_agents


def check_installation(target_root: Path) -> tuple[bool, list[str]]:
    errors: list[str] = []
    if not target_root.exists():
        return False, [f"plugin directory missing: {target_root}"]
    if target_root.is_symlink():
        return False, [f"plugin directory must not be a symbolic link: {target_root}"]
    for p in target_root.rglob("*"):
        if p.is_symlink():
            errors.append(f"symbolic link found inside installed plugin: {p}")

    manifest_path = target_root / ".antigravity-plugin" / "plugin.json"
    try:
        manifest = read_json(manifest_path)
        if manifest.get("name") != PLUGIN_NAME:
            errors.append(f"manifest name mismatch: {manifest.get('name')!r}")
        if manifest.get("skills") != "./skills/":
            errors.append(f"manifest skills must be './skills/', got {manifest.get('skills')!r}")
    except InstallError as exc:
        errors.append(str(exc))

    skills_dir = target_root / "skills"
    skill_count = 0
    if not skills_dir.is_dir():
        errors.append(f"missing skills directory: {skills_dir}")
    else:
        for skill_dir in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.is_file():
                errors.append(f"missing SKILL.md in {skill_dir}")
                continue
            skill_count += 1
            if (skill_dir / "agents" / "openai.yaml").exists():
                errors.append(f"unexpected Codex agents/openai.yaml in {skill_dir}")
            text = skill_md.read_text(encoding="utf-8")
            fm_text, body = split_frontmatter(text)
            if fm_text is None:
                errors.append(f"missing YAML frontmatter: {skill_md}")
                continue
            fm = parse_simple_frontmatter(fm_text)
            if fm.get("name") != skill_dir.name or not SKILL_NAME_RE.fullmatch(skill_dir.name):
                errors.append(f"invalid skill frontmatter name in {skill_md}")
            if not isinstance(fm.get("description"), str) or not fm["description"].strip():
                errors.append(f"empty skill description in {skill_md}")
            if len(body.encode("utf-8")) >= SKILL_BODY_HARD_LIMIT:
                errors.append(f"skill body exceeds {SKILL_BODY_HARD_LIMIT} bytes: {skill_md}")

    agents_dir = target_root / "agents"
    agent_count = 0
    if not agents_dir.is_dir():
        errors.append(f"missing agents directory: {agents_dir}")
    else:
        for agent_md in sorted(agents_dir.glob("*.md")):
            agent_count += 1
            text = agent_md.read_text(encoding="utf-8")
            fm_text, body = split_frontmatter(text)
            if fm_text is None or not body.strip():
                errors.append(f"invalid agent markdown structure: {agent_md}")
                continue
            fm = parse_simple_frontmatter(fm_text)
            if fm.get("name") != agent_md.stem:
                errors.append(f"agent name mismatch in {agent_md}")
            if fm.get("model") not in ALLOWED_AGENT_MODELS:
                errors.append(f"unsupported Antigravity model {fm.get('model')!r} in {agent_md}")
            tools = fm.get("tools")
            if not isinstance(tools, list) or not tools:
                errors.append(f"agent tools must be a non-empty YAML list in {agent_md}")

    rules_file = target_root / "rules" / "AGENTS.md"
    if not rules_file.is_file():
        errors.append(f"missing rules/AGENTS.md: {rules_file}")
    elif len(rules_file.read_bytes()) >= MAX_RULE_BYTES:
        errors.append(f"rules/AGENTS.md exceeds {MAX_RULE_BYTES} bytes")

    if errors:
        return False, errors
    print(f"installed: {target_root}")
    print(f"version: {manifest.get('version')}")
    print(f"skills: {skill_count}")
    print(f"agents: {agent_count}")
    print("ANTIGRAVITY DOCTOR: PASS")
    return True, []


def atomic_replace_dir(staging: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if target.exists():
        backup = Path(tempfile.mkdtemp(dir=target.parent, prefix=f".{PLUGIN_NAME}-backup-"))
        shutil.rmtree(backup)
        os.replace(target, backup)
    try:
        os.replace(staging, target)
    except Exception:
        if backup is not None and backup.exists() and not target.exists():
            os.replace(backup, target)
        raise
    if backup is not None and backup.exists():
        shutil.rmtree(backup, ignore_errors=True)


def resolve_no_follow(path: Path, label: str) -> Path:
    expanded = Path(os.path.abspath(str(path.expanduser())))
    reject_symlink(expanded, label)
    reject_symlink(expanded.parent, f"{label} parent")
    return expanded


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=SOURCE_ROOT, help="Path to agent-skills repository root")
    parser.add_argument("--target", type=Path, default=default_target(), help="Target Antigravity plugin directory")
    parser.add_argument("--vault", default=None, help="Absolute path to Obsidian vault for DIALOGUE_VAULT")
    parser.add_argument("--skip-skills", nargs="*", default=[], help="Skill names to skip during install")
    parser.add_argument("--update", action="store_true", help="Update existing installation cleanly")
    parser.add_argument("--check", action="store_true", help="Validate installed plugin without modifying files")
    parser.add_argument("--dry-run", action="store_true", help="Preview installation without writing target")
    args = parser.parse_args()

    try:
        target = resolve_no_follow(args.target, "target plugin")
        if args.check:
            ok, errors = check_installation(target)
            for err in errors:
                print(f"error: {err}", file=sys.stderr)
            return 0 if ok else 2

        existing_marker: dict | None = None
        if target.exists():
            marker_path = target / MARKER_NAME
            if marker_path.is_file():
                existing_marker = read_json(marker_path)
            elif args.update:
                raise InstallError(f"cannot --update unmanaged directory without {MARKER_NAME}: {target}")
        elif args.update:
            raise InstallError(f"cannot --update because plugin is not installed at {target}")

        source = args.source.expanduser().resolve()
        manifest = validate_source(source)
        vault = args.vault
        if vault is None and existing_marker is not None:
            vault = existing_marker.get("vault")
        skip_skills = set(args.skip_skills)
        if not skip_skills and not args.skip_skills and existing_marker is not None and args.update:
            skip_skills = set(existing_marker.get("skip_skills") or [])

        target.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=target.parent, prefix=f".{PLUGIN_NAME}-stage-"))
        if os.name == "posix":
            os.chmod(staging, 0o755)
        try:
            skills, agents = build_stage(
                source,
                staging,
                target,
                vault=vault,
                skip_skills=skip_skills,
                manifest=manifest,
            )
            action_verb = "update" if target.exists() else "install"
            action = "updated" if target.exists() else "installed"
            if args.dry_run:
                print(f"dry-run: would {action_verb} {PLUGIN_NAME} ({manifest['version']}) -> {target}")
                print(f"skills ({len(skills)}): {', '.join(skills)}")
                print(f"agents ({len(agents)}): {', '.join(agents)}")
                return 0
            atomic_replace_dir(staging, target)
            print(f"{PLUGIN_NAME}: {action} ({manifest['version']}) -> {target}")
            print(f"skills: {len(skills)}, agents: {len(agents)}")
            return 0
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
    except InstallError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
