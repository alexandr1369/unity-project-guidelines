#!/usr/bin/env python3
# Хук Claude Code и Codex (PostToolUse): после любого git push и gh pr create называет открытые PR,
# в которых есть коммиты новее последней правки описания, и кладёт агенту правила описания из GIT_WORKFLOW.md.
# После успешного git commit напоминает самопроверку итогового diff, перечисляет новые типы, публичные поля и свойства
# коммита и просит назвать, откуда взято каждое слово (CODE_STYLE.md).
# Напоминает снова, пока описание не обновлено или сверка не отмечена: pr-description-reminder.py --checked <номер PR>...
# После gh pr merge напоминает синхронизацию из GIT_WORKFLOW.md, «После merge», а после fetch и pull — переключить
# checkout владельца на следующий PR, если он стоит на влитой ветке.
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import audit_due
from command_directory import GIT, START, command_directory
from guidelines_path import guidelines_path
from merge_reminders import next_review_reminder, tracker_reminder

QUERY = """query($owner:String!,$name:String!){repository(owner:$owner,name:$name){pullRequests(states:OPEN,first:30){nodes{
number title body createdAt lastEditedAt baseRefName headRefName}}}}"""


def run(args, cwd):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=6)


def state_path(cwd):
    git_dir = run(["git", "rev-parse", "--git-common-dir"], cwd).stdout.strip()
    return os.path.join(cwd, git_dir, "pr-description-checked.json")


def load_state(cwd):
    try:
        return json.load(open(state_path(cwd), encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def only_tasks_file(oid, cwd):
    return run(["git", "diff-tree", "--no-commit-id", "--name-only", "-r", oid], cwd).stdout.split() == ["TASKS.md"]


def stale_pull_requests(cwd):
    result = run(["gh", "api", "graphql", "-F", "owner={owner}", "-F", "name={repo}", "-f", "query=" + QUERY], cwd)
    if result.returncode != 0:
        return None
    checked = load_state(cwd)
    stale = []
    for pr in json.loads(result.stdout)["data"]["repository"]["pullRequests"]["nodes"]:
        since = pr["lastEditedAt"] or pr["createdAt"]
        since_ts = datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp()
        args = ["git", "log", "--no-merges", "--format=%H %ct %s", f"origin/{pr['baseRefName']}..origin/{pr['headRefName']}"]
        acked = checked.get(str(pr["number"]))
        if acked and run(["git", "cat-file", "-e", acked], cwd).returncode == 0:
            args.append("^" + acked)
        fresh = []
        for line in run(args, cwd).stdout.splitlines():
            oid, timestamp, headline = line.split(" ", 2)
            if int(timestamp) > since_ts and not only_tasks_file(oid, cwd):
                fresh.append((oid, headline))
        if fresh:
            stale.append((pr, since, fresh))
    return stale


def mark_checked(numbers, cwd):
    state = load_state(cwd)
    for number in numbers:
        branch = run(["gh", "pr", "view", number, "--json", "headRefName", "-q", ".headRefName"], cwd).stdout.strip()
        head = run(["git", "rev-parse", "--verify", "-q", f"origin/{branch}"], cwd).stdout.strip() if branch else ""
        if not head:
            sys.exit(f"PR #{number} не найден")
        state[number] = head
        print(f"Сверка описания PR #{number} отмечена на {head[:9]}")
    json.dump(state, open(state_path(cwd), "w", encoding="utf-8"), indent=1)


def new_type_names(cwd):
    if len(run(["git", "rev-list", "--parents", "-n", "1", "HEAD"], cwd).stdout.split()) > 2:
        return []
    names = []
    path = ""
    for line in run(["git", "show", "--format=", "-U0", "HEAD", "--", "*.cs"], cwd).stdout.splitlines():
        if line.startswith("+++ "):
            path = line[4:]
            continue
        match = (re.match(r"\+.*\b(?:class|struct|enum|interface)\s+(\w+)", line)
                 or re.match(r"\+\s*(?:\[[^\]]*\]\s*)*public\s+(?!class|struct|enum|interface|static|override)[\w<>\[\],. ?]+?\s+(\w+)\s*(?:[;={]|=>)", line))
        if match and "/Generated/" not in path and "/Tests/" not in path and match.group(1) not in names:
            names.append(match.group(1))
    return names


def new_components(cwd):
    if len(run(["git", "rev-list", "--parents", "-n", "1", "HEAD"], cwd).stdout.split()) > 2:
        return []
    components = []
    path = ""
    for line in run(["git", "show", "--format=", "-U0", "HEAD", "--", "*.cs"], cwd).stdout.splitlines():
        if line.startswith("+++ "):
            path = line[4:]
            continue
        match = re.match(r"\+.*\bclass\s+(\w+)\s*:\s*I(?:Saved)?Component\b", line)
        if match and "/Generated/" not in path and "/Tests/" not in path:
            components.append(match.group(1))
    return components


def new_simulation_systems(cwd):
    # STATE_FLOW_AND_ASYNC.md, «Возврат в игру после долгого отсутствия»: досчёт растёт со списком симуляции, его меряют заново.
    if len(run(["git", "rev-list", "--parents", "-n", "1", "HEAD"], cwd).stdout.split()) > 2:
        return []
    change = run(["git", "show", "--format=", "-U0", "HEAD", "--", "*/SimulationFeature.cs"], cwd).stdout
    added, removed = (re.findall(rf"^\{sign}.*\bCreate<(\w+System)>", change, re.M) for sign in "+-")
    return [system for system in added if system not in removed]


def merged_branches(cwd):
    # GIT_WORKFLOW.md, «После merge»: влитые task-ветки удаляются, а не копятся. Ветки чужих worktree не трогаем.
    # На сервере предлагаем только ветки origin: удаление идёт через него, а у другого remote main — основная
    # ветка чужого репозитория, хоть и влитая (офисный gitlab/main у сортера).
    main = run(["git", "rev-parse", "-q", "--verify", "origin/main"], cwd).stdout.strip()
    if not main:
        return [], []
    busy = {line.split("refs/heads/", 1)[1] for line in run(["git", "worktree", "list", "--porcelain"], cwd).stdout.splitlines()
            if line.startswith("branch refs/heads/")}
    local = []
    for line in run(["git", "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads"], cwd).stdout.splitlines():
        name, oid = line.split()
        if name == "main" or name in busy or oid == main:
            continue
        if subprocess.run(["git", "merge-base", "--is-ancestor", oid, main], cwd=cwd).returncode == 0:
            local.append(name)
    remote = [name.strip() for name in run(["git", "branch", "-r", "--merged", main], cwd).stdout.splitlines()
              if name.strip().startswith("origin/") and name.strip() != "origin/main" and "->" not in name]
    return local, remote


def merged_branches_note(cwd):
    local, remote = merged_branches(cwd)
    notes = []
    if local:
        notes.append("Влитые локальные ветки — удали `git branch -d`: " + ", ".join(local) + ".")
    if remote:
        notes.append("Влитые ветки на сервере — сначала `git fetch --prune`: ветки, которые автоудаление уже сняло, уйдут сами. "
                     "Оставшиеся на сервере удали сам `git push origin --delete`, без вопроса владельцу, если на ветку не смотрит "
                     "base открытого PR: " + ", ".join(remote) + ".")
    return " ".join(notes)


def owner_on_merged_branch_note(sync_cwd, session_cwd):
    # GIT_WORKFLOW.md, «После merge»: checkout владельца — основной worktree папки сессии. Влитость проверяем по свежим
    # ссылкам папки, где прошёл fetch: в checkout владельца origin/main мог ещё не обновиться.
    worktrees = run(["git", "worktree", "list", "--porcelain"], session_cwd).stdout.splitlines()
    owner = worktrees[0][len("worktree "):] if worktrees and worktrees[0].startswith("worktree ") else ""
    if not os.path.isdir(owner):
        return ""
    branch = run(["git", "symbolic-ref", "-q", "--short", "HEAD"], owner).stdout.strip()
    head = run(["git", "rev-parse", "-q", "--verify", "HEAD"], owner).stdout.strip()
    main = run(["git", "rev-parse", "-q", "--verify", "origin/main"], sync_cwd).stdout.strip()
    if branch in ("", "main") or not head or not main or head == main:
        return ""
    if run(["git", "merge-base", "--is-ancestor", head, main], sync_cwd).returncode != 0:
        return ""
    return f"Checkout владельца {owner} стоит на влитой ветке {branch}. " + next_review_reminder()


def workflow_rules():
    workflow = guidelines_path("GIT_WORKFLOW.md")
    rules = []
    for line in open(workflow, encoding="utf-8"):
        if not rules and not line.startswith("- Описание PR по умолчанию"):
            continue
        if not line.strip():
            break
        rules.append(line.rstrip())
    return "\n".join(rules)


def with_audit(cwd, text, session):
    extra = audit_due.context(cwd, session, refresh=True, repeat=True)
    if not extra:
        return text
    if not text:
        return extra
    return text + "\n\n" + extra


def command_succeeded(response):
    if isinstance(response, str):
        try:
            response = json.loads(response)
        except ValueError:
            status = re.search(r"^Process exited with code (\d+)\s*$", response, re.M)
            return status.group(1) == "0" if status else None
    if not isinstance(response, dict):
        return None
    if response.get("exit_code") is not None:
        return response["exit_code"] == 0
    if response.get("interrupted") is True:
        return False
    # Claude PostToolUse вызывается только после успеха; его Bash-ответ не содержит exit_code.
    if response.get("interrupted") is False and "stdout" in response and "stderr" in response:
        return True
    return None


if len(sys.argv) > 2 and sys.argv[1] == "--checked":
    mark_checked(sys.argv[2:], os.getcwd())
    sys.exit(0)

data = json.load(sys.stdin)
tool_input = data.get("tool_input") or {}
command = tool_input.get("command") or tool_input.get("cmd") or ""
if isinstance(command, list):
    command = " ".join(command)

is_push = re.search(START + GIT + r"\s+push\b", command, re.M)
is_pr_create = re.search(START + r"gh pr create\b", command, re.M)
is_commit = re.search(START + GIT + r"\s+commit\b(?!-)", command, re.M)
is_merge = re.search(START + r"gh pr merge\b", command, re.M)
is_sync = re.search(START + GIT + r"\s+(?:fetch|pull)\b", command, re.M)
cwd = tool_input.get("workdir") or data.get("cwd") or os.getcwd()
success = command_succeeded(data.get("tool_response"))
if (is_commit or is_push or is_pr_create or is_merge or is_sync) and success is not True and not (is_commit and success is None):
    sys.exit(0)
if is_merge and not is_push and not is_pr_create and not is_commit:
    merge_cwd = command_directory(command[:is_merge.end()], cwd)
    merge_text = with_audit(
        merge_cwd,
        "Команда merge завершилась успешно; проверь фактическое слияние PR. Если статус PR — MERGED, первым шагом переключи checkout "
        "владельца на следующий PR, затем до ответа владельцу синхронизируй (GIT_WORKFLOW.md, «После merge»): локальный main — "
        "`git fetch origin main:main`, а без следующего PR `git checkout main` и `git pull --ff-only`; `git fetch --prune`; влитую "
        "task-ветку удали, проверив `git log origin/main..<ветка>`; в дочерние PR влей origin/main и запушь; для ветки checkout "
        "пересобери csproj.\n\n"
        + next_review_reminder() + "\n\n" + tracker_reminder(),
        data.get("session_id") or data.get("sessionId") or "")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": merge_text}},
                     ensure_ascii=False))
    sys.exit(0)
if is_sync and not is_push and not is_pr_create and not is_commit:
    sync_cwd = command_directory(command[:is_sync.end()], cwd)
    notes = [owner_on_merged_branch_note(sync_cwd, data.get("cwd") or cwd), merged_branches_note(sync_cwd), tracker_reminder()]
    note = with_audit(sync_cwd, "\n\n".join(note for note in notes if note), data.get("session_id") or data.get("sessionId") or "")
    if note:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": note}}, ensure_ascii=False))
    sys.exit(0)
if not is_push and not is_pr_create and not is_commit:
    sys.exit(0)

operation = is_commit or is_push or is_pr_create
cwd = command_directory(command[:operation.end()], cwd)

if is_commit and not is_push and not is_pr_create:
    names = new_type_names(cwd) if success is True else []
    components = new_components(cwd) if success is True else []
    simulated = new_simulation_systems(cwd) if success is True else []
    guidelines = guidelines_path("AI_COLLABORATION_GUIDELINES.md")
    messages = ["После команды коммита: до push и отчёта о готовности пройди итоговый diff целиком по разделам "
                "«Самопроверка перед отчётом» и «Выводы из замечаний владельца» в " + guidelines + "."]
    if success is None:
        messages.insert(0, "Результат команды ещё не подтверждён: дождись завершения и проверь факт коммита, затем выполни самопроверку.")
    if names:
        messages.append(
            "Новые имена в коммите: " + ", ".join(names) + ". Для каждого до push назови, откуда слово: так понятие уже "
            "называется в модуле или соседних системах, в методах его MonoBehaviour, или так его видит игрок; имя ключа из конфига ГД не источник "
            "(CODE_STYLE.md, «Перед тем как назвать…»). Слово, придуманное с нуля, — переименовать, как Retiring → "
            "Leaving и Reserve → Next в обновлении доски.")
    if components:
        messages.append(
            "Новые компоненты: " + ", ".join(components) + ". Для каждого до push назови существующий факт, который уже говорит то же самое: "
            "компонент, группу, состояние действия. Карточка ГД, которая его просит, ответом не считается. "
            "Нашёлся — новый компонент не нужен: CoinsMoved дублировал Animating с FromSlotId/ToSlotId "
            "у принятого хода. Не нашёлся — назови владельца, кто ставит, кто читает и когда он умирает (OPTIONAL_ENTITAS.md, «Новые компоненты и генерация Jenny»).")
    if simulated:
        messages.append(
            "Новое в симуляции: " + ", ".join(simulated) + ". Пропущенное время теперь считается дольше: до передачи замерь на слабом "
            "устройстве досчёт ночи, суток и предела. Ночь подошла к секунде — пора закрывать возврат шторкой, порядок и подводные камни "
            "записаны в STATE_FLOW_AND_ASYNC.md, «Возврат в игру после долгого отсутствия».")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": " ".join(messages)}}, ensure_ascii=False))
    sys.exit(0)

try:
    stale = stale_pull_requests(cwd)
except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
    stale = None

if stale is None:
    context = ("Не удалось спросить GitHub об открытых PR. Сверь описание каждой PR, в которую сейчас ушли коммиты, "
               "с итоговым diff от base до head и перепиши его, если расходится.")
elif stale:
    blocks = []
    for pr, since, fresh in stale:
        commits = "\n".join(f"    {oid[:9]} {headline}" for oid, headline in reversed(fresh))
        body = "\n".join("    > " + line for line in (pr["body"] or "(пусто)").splitlines())
        blocks.append(f"- PR #{pr['number']} «{pr['title']}», описание от {since[:16].replace('T', ' ')} UTC. "
                      f"Коммиты после него:\n{commits}\n  Текущее описание:\n{body}")
    numbers = " ".join(str(pr["number"]) for pr, _, _ in stale)
    context = ("Описание PR старше коммитов. Сверь каждую PR ниже с итоговым diff от base до head: расходится — перепиши "
               "описание целиком, совпадает — отметь сверку из папки репозитория: "
               f"`python3 -B {shlex.quote(os.path.realpath(__file__))} --checked {numbers}` (только сверенные номера). "
               "Пока не сделано, напоминание повторяется после каждого push. В ответе владельцу по каждой PR одна строка: "
               "«Описание #N: сверено, без изменений» или «Описание #N: обновлено — что поменялось».\n\n"
               + "\n".join(blocks))
elif is_pr_create:
    context = "Проверь описание новой PR по правилам ниже."
else:
    sys.exit(0)

print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                         "additionalContext": context + "\n\nПравила GIT_WORKFLOW.md:\n" + workflow_rules()}},
                 ensure_ascii=False))
