#!/usr/bin/env python3
"""Регрессии командных хуков: только временные Git-репозитории и поддельная сборка."""
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "runtime"
SCRIPTS = RUNTIME / "scripts" / "agent-hooks"
FILE = "Assets/Code/Tests/EditMode/VictoryDialogue.cs"
PRODUCTION_FILE = "Assets/Code/Gameplay/VictoryDialogue.cs"
VALID = "public class VictoryDialogue : DialogueBase\n{\n    protected override void Initialize() { }\n}\n"
INVALID = VALID.replace("protected override void Initialize()", "private void OnEnable()")


class HookTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="hook-tests-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo with spaces"
        self.other = self.root / "other"
        for repo in (self.repo, self.other):
            repo.mkdir()
            self.git("init", "-q", repo=repo)
            file = repo / FILE
            file.parent.mkdir(parents=True)
            file.write_text(VALID)
            self.git("add", "--", FILE, repo=repo)
            # Фикстура не зависит от пользовательских Git-хуков и подписи коммитов.
            self.git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                     "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
                     "commit", "-qm", "Добавил фикстуру", repo=repo)

    def git(self, *args, repo=None):
        return subprocess.run(["git", *args], cwd=repo or self.repo, check=True,
                              capture_output=True, text=True, timeout=10).stdout

    def stage(self, source, path=FILE):
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source)
        self.git("add", "--", path)

    def stage_ecs(self, body):
        source = ("public class VictoryDialogue\n{\n"
                  "    private readonly IGroup<GameEntity> _requests;\n"
                  "    private readonly IGroup<MetaEntity> _boards;\n"
                  "    private readonly Entitas.IGroup<Code.InputEntity> _inputs;\n"
                  "    private readonly List<GameEntity> _entities;\n"
                  "    private readonly List<int> _numbers;\n"
                  "    private readonly Dictionary<int, GameEntity> _byId;\n"
                  "    private readonly List<(GameEntity Entity, int Index)> _pairs;\n\n" + body + "\n}\n")
        self.stage(source)
        return source

    def hook(self, command, *, script="commit-guard.py", key="cmd", cwd=None, workdir=None, env=None, prompt=None, tool_response=None):
        tool_input = {key: command}
        if workdir is not None:
            tool_input["workdir"] = str(workdir)
        event = {"cwd": str(cwd or self.repo), "tool_name": "Bash", "tool_input": tool_input}
        if prompt is not None:
            event["prompt"] = prompt
        if tool_response is not None:
            event["tool_response"] = tool_response
        runner = ["bash"] if script.endswith(".sh") else [sys.executable, "-B"]
        result = subprocess.run([*runner, str(SCRIPTS / script)], input=json.dumps(event),
                                cwd=self.root, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def denied(self, output, reason):
        decision = json.loads(output)["hookSpecificOutput"]
        self.assertEqual(decision["hookEventName"], "PreToolUse")
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn(reason, decision["permissionDecisionReason"])

    def commit_allowed(self, output):
        context = json.loads(output)["hookSpecificOutput"]
        self.assertEqual(context["hookEventName"], "PreToolUse")
        self.assertNotIn("permissionDecision", context)
        self.assertIn("Самопроверка перед отчётом", context["additionalContext"])

    def test_existing_code_check_regressions(self):
        result = subprocess.run([sys.executable, "-B", str(SCRIPTS / "code-checks.py"), "--self-test"],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("expression-layout self-test ok", result.stdout)
        self.assertIn("dialogue-lifecycle self-test ok", result.stdout)
        self.assertIn("mono-lifecycle-order self-test ok", result.stdout)
        self.assertIn("duplicate-save-stage self-test ok", result.stdout)
        self.assertIn("unread-internal self-test ok", result.stdout)
        self.assertIn("enum-owner-folder self-test ok", result.stdout)
        self.assertIn("type-head-word self-test ok", result.stdout)
        self.assertIn("component-context self-test ok", result.stdout)
        self.assertIn("purchase-word self-test ok", result.stdout)
        self.assertIn("ui-hierarchy self-test ok", result.stdout)
        self.assertIn("vendor-package-files self-test ok", result.stdout)
        self.assertIn("destructed-filter self-test ok", result.stdout)

    def test_periodic_reminder_self_tests(self):
        for script, marker in (("audit_due.py", "self-test ok"), ("unused-sprites.py", "unused-sprites self-test ok")):
            result = subprocess.run([sys.executable, "-B", str(SCRIPTS / script), "--self-test"],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(marker, result.stdout)

    def test_unused_sprites_check_is_reminded_two_weeks_after_last_run(self):
        def context():
            output = self.hook("", script="prompt-reminders.py", prompt="Покажи текущий баланс гемов")
            return json.loads(output)["hookSpecificOutput"]["additionalContext"] if output.strip() else ""

        self.assertNotIn("графику игры с Figma", context())
        result = subprocess.run([sys.executable, "-B", str(SCRIPTS / "unused-sprites.py")], cwd=self.repo,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Спрайтов без ссылок старше 14 дн. нет.", result.stdout)
        self.assertNotIn("графику игры с Figma", context())
        checked = self.repo / ".git" / "unused-sprites-checked.json"
        checked.write_text(json.dumps({"at": time.time() - 15 * 86400}), encoding="utf-8")
        self.assertIn("Пора сверить графику игры с Figma: прошлая сверка — 15 дн. назад", context())

    def test_new_production_comments_block_commit(self):
        comments = ("// Board уменьшит общий счётчик позже; после collapse останутся только анимации результата.", "/* Read this first. */",
                    "/// <summary>Updates the board.</summary>", "private int _count; // Cache.")
        for comment in comments:
            with self.subTest(comment=comment):
                self.stage(VALID.replace("    protected override", f"    {comment}\n    protected override"), PRODUCTION_FILE)
                self.denied(self.hook('git commit -m "Поправил окно"'), f"{PRODUCTION_FILE}:3: добавлен комментарий C#")

    def test_csharp_comment_tokens_inside_strings_are_allowed(self):
        self.stage(VALID, PRODUCTION_FILE)
        self.git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
                 "commit", "-qm", "Добавил фикстуру")
        source = '''public class VictoryDialogue
{
    protected string _regular = "https://example.invalid/ /* text */";
    protected string _escaped = "quote: \\" // text";
    protected string _verbatim = @"C:\\data
/* text */ ""quoted""";
    protected string _raw = """
// text
/* more text */
""";
    protected string _interpolated = $"{Format("https://example.invalid/")} /* text */";
    protected string _verbatimInterpolated = $@"{Format(@"https://example.invalid/")} // text";
    protected string _rawInterpolated = $$"""
{{Format("https://example.invalid/")}}
// text
""";
    protected string _format = $"{3:http://example.invalid/}";
    protected char _quote = '"';
}
'''
        self.stage(source, PRODUCTION_FILE)
        self.commit_allowed(self.hook('git commit -m "Поправил окно"'))
        self.stage(source.replace('Format("https://example.invalid/")', 'Format(/* comment */ "https://example.invalid/")', 1),
                   PRODUCTION_FILE)
        self.denied(self.hook('git commit -m "Поправил окно"'), "добавлен комментарий C#")

    def test_unchanged_production_comments_remain_allowed_after_edit_or_rename(self):
        source = VALID.replace("    protected override", "    private int _counter = 0; // Legacy comment.\n"
                               "    /* Legacy block\n       detail */\n    protected override")
        self.stage(source, PRODUCTION_FILE)
        self.git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
                 "commit", "-qm", "Добавил старый код")

        self.stage(source.replace("= 0", "= 1"), PRODUCTION_FILE)
        self.commit_allowed(self.hook('git commit -m "Поправил окно"'))
        self.stage(source.replace("detail */", "added detail */"), PRODUCTION_FILE)
        self.denied(self.hook('git commit -m "Поправил окно"'), "добавлен комментарий C#")

        renamed = PRODUCTION_FILE.replace("VictoryDialogue.cs", "MovedVictoryDialogue.cs")
        self.stage(source, PRODUCTION_FILE)
        self.git("mv", "--", PRODUCTION_FILE, renamed)
        self.commit_allowed(self.hook('git commit -m "Поправил окно"'))
        self.stage(source.replace("    protected override", "    // Legacy comment.\n    protected override"), renamed)
        self.denied(self.hook('git commit -m "Поправил окно"'), "добавлен комментарий C#")

    def test_only_exact_production_comment_exceptions_are_allowed(self):
        menu = 'public class VictoryDialogue\n{\n    [MenuItem("Tools/Toggle Active State %g")] // Command + G\n}\n'
        self.stage(menu, "Assets/Code/Editor/VictoryDialogue.cs")
        self.commit_allowed(self.hook('git commit -m "Поправил окно"'))
        self.stage(menu.replace("Command + G", "Command + G, explained"), "Assets/Code/Editor/VictoryDialogue.cs")
        self.denied(self.hook('git commit -m "Поправил окно"'), "добавлен комментарий C#")
        self.stage(menu, "Assets/Code/Editor/VictoryDialogue.cs")

        loading_path = "Assets/Code/Infrastructure/Loading/SwitchToEntrySceneInEditor.cs"
        loading = "public class SwitchToEntrySceneInEditor : MonoBehaviour\n{\n}\n"
        self.stage(loading, loading_path)
        self.git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
                 "commit", "-qm", "Добавил фикстуру")
        execution_order = "// Has execution order to start before every other script\n"
        self.stage(execution_order + loading, loading_path)
        self.commit_allowed(self.hook('git commit -m "Поправил окно"'))
        self.stage(loading.replace("\n}\n", f"\n    {execution_order}}}\n"), loading_path)
        self.denied(self.hook('git commit -m "Поправил окно"'), "добавлен комментарий C#")

    def test_arrange_act_assert_comments_in_tests_are_allowed(self):
        self.stage(VALID.replace("    protected override", "    // Arrange\n    // Act\n    // Assert\n    protected override"))
        self.commit_allowed(self.hook('git commit -m "Поправил тест"'))

    def test_unsafe_git_commands_are_denied(self):
        commands = ["git add -A", "git add --all --dry-run", 'git commit -am "Исправил окно"',
                    'git commit --all -m "Исправил окно"',
                    'git add -- file.cs && git commit -m "Исправил окно"',
                    'git add -- file.cs\ngit commit -m "Исправил окно"',
                    'git commit -m "Закоммитил исправление"']
        for command in commands:
            with self.subTest(command=command):
                self.denied(self.hook(command), "правил")

    def test_review_feedback_injects_rule_update_instructions(self):
        prompts = ["Два момента оставил в 171 проверь в мр", "Опять ошибка, порядок методов нарушен",
                   "Дополни правила по замечаниям, сам себя обучай", "Left two comments on PR 171"]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                output = json.loads(self.hook("", script="prompt-reminders.py", prompt=prompt))["hookSpecificOutput"]
                self.assertEqual(output["hookEventName"], "UserPromptSubmit")
                self.assertIn("## Выводы из замечаний владельца", output["additionalContext"])
                self.assertIn("без отдельной просьбы", output["additionalContext"])
                self.assertIn("Проверка нового правила", output["additionalContext"])

    def test_unrelated_prompt_does_not_inject_rule_update_instructions(self):
        self.assertEqual(self.hook("", script="prompt-reminders.py", prompt="Покажи текущий баланс гемов"), "")

    def test_request_for_message_to_someone_injects_questions_rules(self):
        prompts = ["Скинь мне инфу, какую мне там спросить, если что-то не так",
                   "Сделай мне сообщение для человека, который этим занимается",
                   "Что ему написать про доступы?", "Надо спросить у админа про Play"]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                context = json.loads(self.hook("", script="prompt-reminders.py", prompt=prompt))["hookSpecificOutput"]["additionalContext"]
                self.assertIn("## Вопросы геймдизайну и владельцу", context)
                self.assertIn("готовом сообщении для пересылки", context)

    def test_request_for_build_summary_injects_summary_rules(self):
        prompts = ["И краткую сводку в нашем стиле ток по самому главному плиз",
                   "Ты мне сообщение для команды не отдал вроде же?",
                   "Го додумаем все сообщение, в конце пометку для тестера",
                   "Напиши тестерам, что нового в билдике"]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                context = json.loads(self.hook("", script="prompt-reminders.py", prompt=prompt))["hookSpecificOutput"]["additionalContext"]
                self.assertIn("## Сводка билда для команды", context)
                self.assertIn("«Билдик N в сторе для тестеров!»", context)
                self.assertIn("Билд теперь в новом приложении", context)
                self.assertNotIn("готовом сообщении для пересылки", context)

    def test_other_requests_do_not_inject_build_summary_rules(self):
        prompts = ["Собери билд и поставь на планшет", "Сделай мне сообщение для человека, который этим занимается",
                   "Покажи сообщение в консоли после запуска"]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                self.assertNotIn("Сводка билда", self.hook("", script="prompt-reminders.py", prompt=prompt))

    def test_build_summary_with_document_signs_is_returned(self):
        def stop(text, active=False):
            event = {"hook_event_name": "Stop", "stop_hook_active": active, "last_assistant_message": text}
            return subprocess.run([sys.executable, "-B", str(SCRIPTS / "summary-guard.py")], input=json.dumps(event),
                                  capture_output=True, text=True, timeout=10, check=True).stdout

        summary = "Сводка для команды:\n\n```text\nБилдик 26 в сторе для тестеров!\n\n%s\n```\nВ МР 349: камера."
        for line in ("Обновили смолу: закрывает трей", "Добавили кнопку «Сдаться»", "Исправили жизни — время идет"):
            with self.subTest(line=line):
                self.assertEqual(json.loads(stop(summary % line))["decision"], "block")
                self.assertEqual(stop(summary % line, active=True), "")
        self.assertEqual(stop(summary % 'Добавили кнопку "Сдаться" (ссылка https://play.google.com)'), "")
        self.assertEqual(stop("```text\nВопросы к ГД: «Мы за а)»\n```"), "")
        guidelines = (ROOT / "skills" / "unity-project-guidelines" / "UNITY_BUILD_GUIDELINES.md").read_text(encoding="utf-8")
        self.assertIn("  Билдик 20 в сторе для тестеров!", guidelines)
        self.assertEqual(stop(guidelines), "")

    def test_owner_asking_himself_does_not_inject_questions_rules(self):
        prompts = ["Хотел спросить, почему упал билд", "Спросить хочу, всё ли собралось",
                   "Покажи сообщение в консоли после запуска"]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                self.assertNotIn("Вопросы геймдизайну", self.hook("", script="prompt-reminders.py", prompt=prompt))

    def test_every_prompt_lists_deferred_game_design_entries(self):
        (self.repo / "TASKS.md").write_text("# Задачи\n\n## Отложено из ГД\n\n### Тех-ошибки: восемь видов без проверок, 23.11.2026\n\n"
                                            "- Что хотел ГД: ...\n\n## Ответы геймдизайна\n\n### Аналитика, 23 ноября 2026\n", encoding="utf-8")
        context = json.loads(self.hook("", script="prompt-reminders.py", prompt="Покажи текущий баланс гемов"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Тех-ошибки: восемь видов без проверок, 23.11.2026", context)
        self.assertNotIn("Аналитика, 23 ноября 2026", context)
        self.assertNotIn("## Что брать из материалов геймдизайна", context)

    def test_every_prompt_lists_work_deferred_by_pull_requests(self):
        (self.repo / "TASKS.md").write_text("# Задачи\n\n## Отложено из ГД\n\n### Тех-ошибки: восемь видов без проверок, 23.11.2026\n\n"
                                            "## Отложено из МР\n\n### Аналитика: ключи кабинетов в игре, 24.11.2026\n\n"
                                            "- Что осталось: ...\n\n## Мелкий долг\n\n### Логотип загрузки\n", encoding="utf-8")
        context = json.loads(self.hook("", script="prompt-reminders.py", prompt="Покажи текущий баланс гемов"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Отложено из ГД в TASKS.md: Тех-ошибки: восемь видов без проверок, 23.11.2026", context)
        self.assertIn("Отложено из МР в TASKS.md: Аналитика: ключи кабинетов в игре, 24.11.2026", context)
        self.assertIn("«Список задач»", context)
        self.assertNotIn("Логотип загрузки", context)

    def test_game_design_materials_inject_selection_filter(self):
        for prompt in ("ГД прислал таблицу аналитики", "Возьми карточку из трелло", "По ТЗ нужен новый конфиг"):
            with self.subTest(prompt=prompt):
                context = json.loads(self.hook("", script="prompt-reminders.py", prompt=prompt))["hookSpecificOutput"]["additionalContext"]
                self.assertIn("## Что брать из материалов геймдизайна", context)
                self.assertIn("Отложено из ГД", context)

    def test_tracker_card_or_taken_task_injects_tracker_status_rules(self):
        prompts = ['ЗАйдимись плиз таской "Заменить дизайн HUD в сцене геймплея" в трелло',
                   "https://trello.com/c/4OSVNrFN/143 Возьми плиз таску в работу, и принеси МР по ней",
                   "Сделай оба таска плиз", "В карточке написано про три бустера", "Можем таску в трелке в готово перетянуть?", "Влил 172, бери следующую карточку"]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                context = json.loads(self.hook("", script="prompt-reminders.py", prompt=prompt))["hookSpecificOutput"]["additionalContext"]
                self.assertEqual(context.count("## Карточки трекера"), 1)
                self.assertIn("постоянным поручением", context)

    def test_tasks_without_tracker_or_taking_do_not_inject_status_rules(self):
        for prompt in ("Сколько тасков осталось в TASKS.md?", "Сделай кнопку зелёной", "Подтяни main плиз", "Стрелка на кнопке кривая"):
            with self.subTest(prompt=prompt):
                self.assertNotIn("Карточки трекера", self.hook("", script="prompt-reminders.py", prompt=prompt))

    def test_successful_commit_without_new_names_injects_self_check(self):
        self.stage(VALID.replace("Initialize() { }", "Initialize() { base.Initialize(); }"))
        self.git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
                 "commit", "-qm", "Уточнил фикстуру")
        responses = [{"exit_code": 0, "output": "commit created"},
                     json.dumps({"exit_code": 0, "output": "commit created"}),
                     "Wall time: 0.1 seconds\nProcess exited with code 0\nFinal output:\ncommit created",
                     {"stdout": "commit created", "stderr": "", "interrupted": False, "isImage": False}]
        for response in responses:
            with self.subTest(response=response):
                output = json.loads(self.hook('git commit -m "Исправил окно"', script="pr-description-reminder.py",
                                             cwd=self.other, workdir=self.repo, tool_response=response))["hookSpecificOutput"]
                self.assertEqual(output["hookEventName"], "PostToolUse")
                self.assertIn("Самопроверка перед отчётом", output["additionalContext"])
                self.assertIn("Выводы из замечаний владельца", output["additionalContext"])
                self.assertNotIn("Новые имена", output["additionalContext"])

    def test_failed_commit_result_does_not_claim_success(self):
        responses = [{"exit_code": 1, "output": "nothing to commit"},
                     "Process exited with code 1\nFinal output:\nnothing to commit",
                     {"stdout": "", "stderr": "interrupted", "interrupted": True, "isImage": False}]
        for response in responses:
            with self.subTest(response=response):
                self.assertEqual(self.hook('git commit -m "Исправил окно"', script="pr-description-reminder.py",
                                           tool_response=response), "")

    def test_unknown_commit_result_requests_confirmation_and_self_check(self):
        for response in (None, {}, {"exit_code": None, "session_id": 1}, {"unknown_wrapper": "result"}):
            with self.subTest(response=response):
                output = json.loads(self.hook('git commit -m "Исправил окно"', script="pr-description-reminder.py",
                                             tool_response=response))["hookSpecificOutput"]["additionalContext"]
                self.assertIn("После команды коммита:", output)
                self.assertIn("дождись завершения", output)
                self.assertIn("Самопроверка перед отчётом", output)
                self.assertNotIn("успешного коммита", output)
                self.assertNotIn("Новые имена", output)
                self.assertNotIn("Новые компоненты", output)

    def test_commit_self_check_keeps_existing_name_and_component_reminders(self):
        file = self.repo / "Assets/Code/FlightComponent.cs"
        file.write_text("public class FlightComponent : IComponent { }\n")
        self.git("add", "--", str(file))
        self.git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
                 "commit", "-qm", "Добавил фикстуру компонента")
        command = f'git -C {shlex.quote(str(self.repo))} commit -m "Исправил окно"'
        output = json.loads(self.hook(command, script="pr-description-reminder.py", cwd=self.other,
                                     tool_response={"exit_code": 0}))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Самопроверка перед отчётом", output)
        self.assertIn("Новые имена в коммите: FlightComponent", output)
        self.assertIn("Новые компоненты: FlightComponent", output)

    def test_commit_with_new_simulation_system_asks_to_measure_return(self):
        file = self.repo / "Assets/Code/SimulationFeature.cs"
        list_of = lambda *systems: "\n".join(f"Add(systems.Create<{system}>());" for system in systems) + "\n"
        for systems, expected in ((("HeartsSystem",), "HeartsSystem"), (("IncomeSystem", "HeartsSystem"), "IncomeSystem"),
                                  (("HeartsSystem", "IncomeSystem"), None)):
            file.write_text(list_of(*systems))
            self.git("add", "--", str(file))
            self.git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                     "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid", "commit", "-qm", "Изменил симуляцию")
            output = json.loads(self.hook('git commit -m "Изменил симуляцию"', script="pr-description-reminder.py",
                                         tool_response={"exit_code": 0}))["hookSpecificOutput"]["additionalContext"]
            with self.subTest(systems=systems):
                if expected:
                    self.assertIn(f"Новое в симуляции: {expected}. ", output)
                else:
                    self.assertNotIn("Новое в симуляции", output)

    def test_unrelated_post_tool_command_does_not_inject_commit_self_check(self):
        self.assertEqual(self.hook("git status --short", script="pr-description-reminder.py",
                                  tool_response={"exit_code": 0}), "")

    def test_failed_publish_or_merge_does_not_claim_success(self):
        for command in ("git push origin main", "gh pr create", "gh pr merge 171"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command, script="pr-description-reminder.py",
                                           tool_response={"exit_code": 1}), "")

    def test_merge_and_sync_inject_card_acceptance_check_without_extra_network(self):
        binaries = self.root / "bin"
        binaries.mkdir()
        marker = self.root / "gh-called"
        gh = binaries / "gh"
        gh.write_text("#!/bin/sh\ntouch " + shlex.quote(str(marker)) + "\nexit 1\n")
        gh.chmod(0o755)
        env = os.environ | {"PATH": str(binaries) + os.pathsep + os.environ["PATH"]}
        commands = ["gh pr merge 171", "git fetch --prune", "git pull --ff-only",
                    f"git -C {shlex.quote(str(self.repo))} pull --ff-only"]
        for command in commands:
            with self.subTest(command=command):
                output = json.loads(self.hook(command, script="pr-description-reminder.py", env=env,
                                             cwd=self.other, workdir=self.repo,
                                             tool_response={"exit_code": 0}))["hookSpecificOutput"]
                context = output["additionalContext"]
                self.assertEqual(output["hookEventName"], "PostToolUse")
                self.assertIn("## Карточки трекера", context)
                self.assertIn("ревью владельца", context)
                self.assertIn("все относящиеся к ней МР", context)
                self.assertIn("CLOSED без MERGED", context)
                self.assertIn("Если карточек к переводу нет", context)
                self.assertIn("владелец сделал сам в GitHub", context)
        self.assertFalse(marker.exists())

    def test_new_type_words_are_checked_only_against_existing_history(self):
        first = self.root / "first"
        first.mkdir()
        self.git("init", "-q", repo=first)
        file = first / PRODUCTION_FILE
        file.parent.mkdir(parents=True)
        file.write_text("public class VictoryDialogue\n{\n}\n")
        self.git("add", "--", PRODUCTION_FILE, repo=first)
        self.commit_allowed(self.hook('git commit -m "Добавил окно победы"', cwd=first))
        self.stage("public class VictoryQuux\n{\n}\n", "Assets/Code/Gameplay/VictoryQuux.cs")
        self.denied(self.hook('git commit -m "Добавил окно победы"'), "новое слово Victory, Quux в имени VictoryQuux")

    def test_merge_guard_finds_pull_request_after_flags(self):
        binaries = self.root / "bin"
        binaries.mkdir()
        calls = self.root / "gh-calls"
        gh = binaries / "gh"
        gh.write_text(f"#!/bin/sh\necho \"$@\" >> {shlex.quote(str(calls))}\n"
                      "case \"$2\" in view) echo parent ;; list) echo 301 ;; esac\n")
        gh.chmod(0o755)
        env = os.environ | {"PATH": str(binaries) + os.pathsep + os.environ["PATH"]}
        for command in ("gh pr merge 171 --merge", "gh pr merge --merge --delete-branch 171", "gh pr merge -t 'Тема 5' 171"):
            with self.subTest(command=command):
                self.denied(self.hook(command, env=env), "на ветке PR #171 стоят открытые PR #301")
        self.assertNotIn("view 5", calls.read_text())

    def test_failed_or_pending_merge_and_sync_do_not_claim_completion(self):
        for command in ("gh pr merge 171", "git fetch --prune", "git pull --ff-only"):
            for response in ({"exit_code": 1}, {"exit_code": None, "session_id": 1}, None):
                with self.subTest(command=command, response=response):
                    self.assertEqual(self.hook(command, script="pr-description-reminder.py",
                                               tool_response=response), "")

    def test_scheduling_auto_merge_does_not_claim_the_pr_is_merged(self):
        context = json.loads(self.hook("gh pr merge 171 --auto", script="pr-description-reminder.py",
                                      tool_response={"exit_code": 0}))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("проверь фактическое слияние PR", context)
        self.assertIn("Если статус PR — MERGED", context)
        self.assertNotIn("PR влит на сервере", context)

    def test_owner_reported_pr_completion_injects_card_acceptance_check(self):
        prompts = ["Смержил 174, подтяни плиз", "Влил MR #172", "171 закрыл, синхронизируй",
                   "PR 173 merged", "Закрыл PR 171 без merge"]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                context = json.loads(self.hook("", script="prompt-reminders.py", prompt=prompt))["hookSpecificOutput"]["additionalContext"]
                self.assertIn("## Карточки трекера", context)
                self.assertIn("CLOSED без MERGED", context)
                self.assertIn("все относящиеся к ней МР", context)
                self.assertNotIn("PR влит на сервере", context)

    def test_future_or_negated_merge_reports_do_not_trigger_card_check(self):
        prompts = ["Пока не смержил 171", "PR 171 is not yet merged", "Смержить 171 после ревью",
                   "PR 171 готов к ревью", "Все проверки PR 171 зелёные", "Закрыл приложение"]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                output = self.hook("", script="prompt-reminders.py", prompt=prompt)
                self.assertNotIn("Карточки трекера", output)

    def test_commit_and_push_require_separate_calls(self):
        for prefix in ("git ", f"git -C {shlex.quote(str(self.repo))} "):
            with self.subTest(prefix=prefix):
                self.denied(self.hook(prefix + 'commit -m "Исправил окно" && git push origin main'), "самопроверку")
        self.commit_allowed(self.hook('git commit -m "Уточнил текст git push"'))

    def test_read_commands_and_explicit_staging_are_allowed(self):
        for command in ["git status --short", "git add -- file.cs", 'printf "git add -A"']:
            with self.subTest(command=command):
                self.assertEqual(self.hook(command), "")

    def test_unsafe_git_commands_with_quoted_directory_are_denied(self):
        prefix = f"git -C {shlex.quote(str(self.repo))} "
        commands = [("add --all", "индексирует"),
                    ('commit -am "Исправил окно"', "правки владельца"),
                    ('commit -m "Закоммитил исправление"', "git-действия")]
        for command, reason in commands:
            with self.subTest(command=command):
                self.denied(self.hook(prefix + command, cwd=self.other), reason)

    def test_clean_lifecycle_is_allowed_in_both_payload_formats(self):
        self.stage(VALID.replace("Initialize", "CleanUp"))
        for key in ("cmd", "command"):
            with self.subTest(key=key):
                self.commit_allowed(self.hook('git commit -m "Исправил окно"', key=key))

    def test_dialogue_public_method_stays_between_initialize_and_cleanup(self):
        public_method = "    public void DisplayCompletedLevel(int level) { }\n"
        cleanup = "    protected override void CleanUp() { }\n"
        initialized = VALID.replace("\n}\n", "\n" + cleanup + "}\n")
        self.stage(initialized.replace("    protected override", public_method + "    protected override", 1))
        self.denied(self.hook('git commit -m "Исправил окно"'), "порядок диалога")
        self.stage(initialized.replace(cleanup, cleanup + public_method))
        self.denied(self.hook('git commit -m "Исправил окно"'), "порядок диалога")
        self.stage(initialized.replace(cleanup, public_method + cleanup))
        self.commit_allowed(self.hook('git commit -m "Исправил окно"'))

    def test_dialogue_contract_and_api_precede_cleanup(self):
        header = "public class RerollDialogue : DialogueBase, IDisposable, IPointerDownHandler\n{\n"
        initialize = "    public void Initialize() { }\n"
        cleanup = "    public void CleanUp() { }\n    void IDisposable.Dispose() { }\n"
        contract = "    void IPointerDownHandler.OnPointerDown(PointerEventData eventData) { }\n"
        play = "    public void Play(Action onComplete) { }\n"
        self.stage(header + initialize + cleanup + contract + play + "}\n")
        self.denied(self.hook('git commit -m "Исправил окно"'), "порядок диалога")
        self.stage(header + initialize + contract + play + cleanup + "}\n")
        self.commit_allowed(self.hook('git commit -m "Исправил окно"'))
        self.stage(header + initialize + play + contract + cleanup + "}\n")
        self.denied(self.hook('git commit -m "Исправил окно"'), "порядок диалога")

    def test_monobehaviour_unity_callbacks_precede_initialize(self):
        header = "public class VictoryDialogue : MonoBehaviour\n{\n"
        construct = "    private void Construct() { }\n"
        initialize = "    public void Initialize() { }\n"
        callbacks = "    private void Start() { Initialize(); }\n    private void OnDestroy() { CleanUp(); }\n"
        cleanup = "    public void CleanUp() { }\n"
        self.stage(header + construct + initialize + callbacks + cleanup + "}\n")
        self.denied(self.hook('git commit -m "Исправил окно"'), "порядок MonoBehaviour")
        self.stage(header + callbacks + construct + initialize + cleanup + "}\n")
        self.denied(self.hook('git commit -m "Исправил окно"'), "порядок MonoBehaviour")
        setter = "    public void SetHUDRoot(Transform root) { }\n"
        self.stage(header + construct + setter + callbacks + initialize + cleanup + "}\n")
        self.commit_allowed(self.hook('git commit -m "Исправил окно"'))
        self.stage(header + construct + callbacks + setter + initialize + cleanup + "}\n")
        self.denied(self.hook('git commit -m "Исправил окно"'), "порядок MonoBehaviour")
        self.stage(header + construct + callbacks + initialize + setter + cleanup + "}\n")
        self.commit_allowed(self.hook('git commit -m "Исправил окно"'))

    def test_monobehaviour_cleanup_follows_public_methods(self):
        header = "public class BalloonHint : MonoBehaviour\n{\n"
        initialize = "    public void Initialize() { }\n"
        show = "    public void Show(string text) { }\n"
        cleanup = "    public void CleanUp() { }\n"
        helper = "    private void UpdateText() { }\n"
        self.stage(header + initialize + cleanup + show + helper + "}\n")
        self.denied(self.hook('git commit -m "Исправил окно"'), "порядок MonoBehaviour")
        self.stage(header + initialize + show + helper + cleanup + "}\n")
        self.denied(self.hook('git commit -m "Исправил окно"'), "порядок MonoBehaviour")
        self.stage(header + initialize + show + cleanup + helper + "}\n")
        self.commit_allowed(self.hook('git commit -m "Исправил окно"'))

    def test_service_method_names_do_not_make_them_unity_callbacks(self):
        source = ("public class VictoryDialogue\n{\n"
                  "    public void Initialize() { }\n"
                  "    public void Start() { }\n"
                  "    public void CleanUp() { }\n}\n")
        self.stage(source)
        self.commit_allowed(self.hook('git commit -m "Исправил окно"'))

    def test_unknown_unity_on_messages_do_not_cause_order_denial(self):
        source = ("public class VictoryDialogue : MonoBehaviour\n{\n"
                  "    private void Construct() { }\n"
                  "    private void OnCollisionEnter(Collision collision) { }\n"
                  "    private void OnDrawGizmos() { }\n"
                  "    private void Start() { Initialize(); }\n"
                  "    private void OnDestroy() { CleanUp(); }\n"
                  "    public void Initialize() { }\n"
                  "    public void CleanUp() { }\n}\n")
        self.stage(source)
        self.commit_allowed(self.hook('git commit -m "Исправил окно"'))

    def test_staged_violation_is_denied_in_both_payload_formats(self):
        self.stage(INVALID)
        for key in ("cmd", "command"):
            for prefix in ("", "pwd\n"):
                with self.subTest(key=key, prefix=prefix):
                    self.denied(self.hook(prefix + 'git commit -m "Исправил окно"', key=key), "OnEnable")

    def test_workdir_selects_the_actual_repository(self):
        self.stage(INVALID)
        self.denied(self.hook('git commit -m "Исправил окно"', cwd=self.other, workdir=self.repo), "OnEnable")
        self.commit_allowed(self.hook('git commit -m "Исправил окно"', cwd=self.repo, workdir=self.other))

    def test_quoted_git_directory_and_cd_select_the_actual_repository(self):
        self.stage(INVALID)
        for prefix in (f"git -C {shlex.quote(str(self.repo))} ", f"cd {shlex.quote(str(self.repo))} && git "):
            with self.subTest(prefix=prefix):
                self.denied(self.hook(prefix + 'commit -m "Исправил окно"', cwd=self.other), "OnEnable")

    def test_variable_with_quoted_directory_selects_the_actual_repository(self):
        self.stage(INVALID)
        assignment = f"TASK_REPO={shlex.quote(str(self.repo))}\n"
        for prefix in ('git -C "$TASK_REPO" ', 'cd "${TASK_REPO}" && git '):
            with self.subTest(prefix=prefix):
                command = assignment + prefix + 'commit -m "Исправил окно"'
                self.denied(self.hook(command, cwd=self.other), "OnEnable")

    def test_check_reads_index_not_fixed_working_copy(self):
        self.stage(INVALID)
        (self.repo / FILE).write_text(VALID)
        self.denied(self.hook('git commit -m "Исправил окно"'), "OnEnable")
        self.stage(VALID)
        self.commit_allowed(self.hook('git commit -m "Исправил окно"'))

    def test_missing_guidelines_does_not_disable_mechanical_denial(self):
        isolated = self.root / "isolated" / "runtime"
        shutil.copytree(RUNTIME, isolated)
        self.stage(INVALID)
        with patch.object(sys.modules[__name__], "SCRIPTS", isolated / "scripts" / "agent-hooks"):
            self.denied(self.hook('git commit -m "Исправил окно"'), "OnEnable")

    def test_non_lifecycle_style_violation_is_also_denied(self):
        self.stage(VALID.replace("    protected override void Initialize() { }",
                                "    private int Count()\n    {\n        int count = 1;\n\n        return count;\n    }"))
        self.denied(self.hook('git commit -m "Исправил окно"'), "return")

    def test_broken_layouts_of_conditions_calls_and_expressions_are_denied(self):
        cases = [("if (first &&\n            second) return;", "фигурных скобках"),
                 ("if (first\n            || second) { }", "не по связкам"),
                 ("for (int index = 0;\n            index < Count(); index++) { }", "for, foreach"),
                 ("foreach (Entity entity in\n            Entities()) { }", "for, foreach"),
                 ("bool prepared =\n            TryPrepare(first, second);", "между операндами"),
                 ("bool sameRequest = request.isEnabled &&\n            request.creationIndex == creationIndex;", "между операндами"),
                 ("Apply(\n            first,\n            second);", "начинаются с новой строки"),
                 ("Apply(first,\n            second,\n            third);", "по одному на строку"),
                 ('Apply(\n            $"{Format(")")}", second);', "начинаются с новой строки"),
                 ("service.Do<Foo<Bar>>(\n            first,\n            second);", "начинаются с новой строки"),
                 ("var group = game.GetGroup(GameMatcher\n            .AllOf(GameMatcher.Slot, GetMatcher<Foo<Bar>>(\n"
                  "                first,\n                second)));", "начинаются с новой строки"),
                 ("bool ready = request.IsEnabled &&\n            request.HasCoins()\n                .Equals(true);", "между операндами"),
                 ("var values = source\n            .Where(IsReady)\n            .ToList();", "между операндами")]
        for body, message in cases:
            with self.subTest(body=body):
                self.stage("public class Example\n{\n    public void Execute()\n    {\n        " + body + "\n    }\n}\n")
                self.denied(self.hook('git commit -m "Уточнил выражения"'), message)

    def test_partially_wrapped_implementation_signature_is_denied(self):
        source = ("public class Example\n{\n"
                  "    private bool TryPrepare(GameEntity entity, MetaEntity storage,\n"
                  "        out int boardId)\n    {\n        boardId = 0;\n        return true;\n    }\n}\n")
        self.stage(source)
        self.denied(self.hook('git commit -m "Уточнил выражения"'), "сигнатура перенесена частично")

    def test_owner_layouts_of_conditions_calls_and_signatures_are_allowed(self):
        source = ("public interface ISender\n{\n"
                  "    void SendLevelComplete(int attempt, int seconds, int deals,\n        int moves, int boostersUsed);\n}\n"
                  "public class Example\n{\n"
                  "    private bool TryPrepare(\n        GameEntity entity,\n        MetaEntity storage,\n        out int boardId)\n"
                  "    {\n        boardId = 0;\n        return true;\n    }\n"
                  "    public void Execute()\n    {\n"
                  "        if (fromSlot.ParentBoardId != boardId ||\n            !fromSlot.isSlotUnlocked ||\n"
                  "            (fromSlot.isSlotFilled && fromSlot.isSlotSingleCoinNumber))\n        {\n            return;\n        }\n\n"
                  "        ApplyBoardChange(currentBoard, incomingBoard, boardChangeAnimation, boardChangeProgress, boardChangeReward,\n            nextLevel);\n"
                  "        GiveUpLevelSystem system = new(Resolve<GameContext>(), Resolve<MetaContext>(),\n"
                  "            Resolve<IStaticDataService>(), stateMachine);\n"
                  "    }\n\n"
                  "    private SaveBoardChangeProgressSystem CreateSystem() =>\n"
                  "        new SaveBoardChangeProgressSystem(game, meta, staticData, randomProvider, progressProvider,\n"
                  "            dialogueService, curtainService, introLoadingService);\n}\n")
        self.stage(source)
        self.commit_allowed(self.hook('git commit -m "Сохранил раскладку выражений"'))

    def test_long_single_line_call_and_named_facts_are_allowed(self):
        source = ("public class Example\n{\n    public void Execute()\n    {\n"
                  "        bool boosterPrepared = TryPrepareBoosterUse(storage, booster, needsTarget, ref requestWaitsForBoard, out int boardId, out List<BroomMove> moves);\n"
                  "        if (!boosterPrepared)\n            return;\n"
                  "        bool sameRequest = request.isEnabled && request.creationIndex == creationIndex;\n"
                  "        bool rerollPending = sameRequest && request.isRerollPlaying;\n"
                  "        while (TryRead(out value) && IsReady(value)) { Apply(value); }\n"
                  "    }\n}\n")
        self.stage(source)
        self.commit_allowed(self.hook('git commit -m "Уточнил выражения"'))

    def test_complete_predicates_callback_bodies_and_ternary_branches_are_allowed(self):
        source = ("public class Example\n{\n"
                  "    private bool IsBoardBusy =>\n"
                  "        First ||\n        Second ||\n        Third;\n"
                  "    private bool CanMatch()\n    {\n"
                  "        return First &&\n            Second &&\n            Third;\n    }\n"
                  "    public void Subscribe()\n    {\n"
                  "        dialogue.Closed += () =>\n            OnDialogueClosed(dialogue);\n"
                  "        ownedTrays.Sort((left, right) => left.Denomination != right.Denomination\n"
                  "            ? right.Denomination.CompareTo(left.Denomination)\n"
                  "            : left.Tray.CompareTo(right.Tray));\n"
                  "    }\n}\n")
        self.stage(source)
        self.commit_allowed(self.hook('git commit -m "Сохранил структуру выражений"'))

    def test_structural_expression_boundaries_do_not_hide_vertical_call_arguments(self):
        bodies = ["service.Do(\n            first,\n            () => Finish());",
                  "dialogue.Play(() =>\n            Apply(\n                first,\n                second));",
                  "ownedTrays.Sort((left, right) => left.Ready\n"
                  "            ? Compare(\n                first,\n                second)\n            : Other());"]
        for body in bodies:
            with self.subTest(body=body):
                self.stage("public class Example\n{\n    public void Execute()\n    {\n        " + body + "\n    }\n}\n")
                self.denied(self.hook('git commit -m "Сохранил структуру выражений"'), "начинаются с новой строки")

    def test_wrapping_check_preserves_delegate_declarations_and_interpolated_strings(self):
        source = ('public class Example\n{\n'
                  '    delegate void Callback(\n        int first,\n        int second);\n'
                  '    public void Execute()\n    {\n'
                  '        string text = $"{Format("(")}";\n'
                  '        Apply(first, second);\n    }\n}\n')
        self.stage(source)
        self.commit_allowed(self.hook('git commit -m "Уточнил выражения"'))

    def test_root_progress_read_and_migration_extensions_are_allowed(self):
        declarations = ["public static ProgressData ReadFrom(this ProgressData progress, string json)",
                        "public static ProgressData PopulateFromSave(this ProgressData progress, string json)",
                        "public static void Validate(this ProgressData progress)"]
        for declaration in declarations:
            with self.subTest(declaration=declaration):
                self.stage("public static class VictoryDialogue\n{\n    " + declaration + " { }\n}\n")
                self.commit_allowed(self.hook('git commit -m "Исправил окно"'))

    def test_progress_migration_exception_does_not_allow_other_data_extensions(self):
        declarations = ["public static int Count(this ProgressData progress)",
                        "public static ProgressData ReadFrom(this ProgressData progress, int value)",
                        "public static ProgressData ReadFrom(this ProgressData progress, string json, int value)",
                        "public static BoosterConfig ReadFrom(this BoosterConfig boostersConfig, string json)",
                        "public static BoosterData ReadFrom(this BoosterData data, string json)",
                        "public static BoosterData PopulateFromSave(this BoosterData data, string json)",
                        "public static ProgressData PopulateFromSave(this ProgressData progress, int value)",
                        "public static void Validate(this BoosterDefinition definition)",
                        "public static int Count(this BoosterConfig boostersConfig)",
                        "public static int Count(this BoosterData data)",
                        "public static int Count(this BoosterDefinition definition)",
                        "public static int Count<T>(this BoosterData data)"]
        for declaration in declarations:
            with self.subTest(declaration=declaration):
                self.stage("public static class VictoryDialogue\n{\n    " + declaration + " { }\n}\n")
                self.denied(self.hook('git commit -m "Исправил окно"'), "extension на конфиг или данные")

    def test_ecs_group_domain_iterators_are_allowed_even_when_unused(self):
        body = ("    public void Execute()\n    {\n"
                "        foreach (GameEntity request in _requests)\n        {\n"
                "            foreach (MetaEntity board in _boards)\n            {\n"
                "                Apply();\n            }\n        }\n"
                "        foreach (var input in _inputs)\n        {\n"
                "            Handle(input);\n        }\n    }")
        self.stage_ecs(body)
        self.commit_allowed(self.hook('git commit -m "Исправил обход"'))

    def test_ecs_group_placeholder_iterators_are_denied(self):
        for entity_type, group in (("GameEntity", "_requests"), ("MetaEntity", "_boards"),
                                   ("Code.InputEntity", "_inputs"), ("var", "this._requests")):
            for placeholder in ("_", "__", "___"):
                with self.subTest(entity_type=entity_type, placeholder=placeholder):
                    self.stage_ecs("    public void Execute()\n    {\n"
                                   f"        foreach ({entity_type} {placeholder} in {group})\n"
                                   "        {\n            Apply();\n        }\n    }")
                    self.denied(self.hook('git commit -m "Исправил обход"'), "итератор Entity")

    def test_buffered_ecs_group_placeholder_iterators_are_denied(self):
        for entity_type in ("GameEntity", "var"):
            for source in ("_requests.GetEntities(_entities)", "this._requests.GetEntities(_entities)",
                           "_requests.AsEnumerable()", "this._requests.AsEnumerable()"):
                with self.subTest(entity_type=entity_type, source=source):
                    self.stage_ecs("    public void Execute()\n    {\n"
                                   f"        foreach ({entity_type} _ in {source})\n"
                                   "        {\n            Apply();\n        }\n    }")
                    self.denied(self.hook('git commit -m "Исправил обход"'), "итератор Entity")

    def test_typed_entity_list_placeholders_are_denied_without_group_declarations(self):
        self.stage("public class VictoryDialogue\n{\n"
                   "    private readonly List<GameEntity> _entities;\n"
                   "    public void Execute()\n    {\n"
                   "        foreach (GameEntity _ in _entities)\n        {\n"
                   "            Apply();\n        }\n    }\n}\n")
        self.denied(self.hook('git commit -m "Исправил обход"'), "итератор Entity")

    def test_nested_ecs_group_placeholders_are_denied(self):
        self.stage_ecs("    public void Execute()\n    {\n"
                       "        foreach (GameEntity request in _requests)\n        {\n"
                       "            foreach (MetaEntity __ in _boards)\n            {\n"
                       "                Apply();\n            }\n        }\n    }")
        self.denied(self.hook('git commit -m "Исправил обход"'), "итератор Entity")

    def test_ecs_group_zero_presence_comparisons_are_allowed(self):
        for member in ("count", "Count"):
            for operator in (">", "==", "!=", "<=", "<", ">="):
                for comparison in (f"this._requests.{member} {operator} 0",
                                   f"0 {operator} _requests.{member}"):
                    with self.subTest(comparison=comparison):
                        self.stage_ecs("    private bool CanExecute =>\n        " + comparison + ";")
                        self.commit_allowed(self.hook('git commit -m "Исправил обход"'))

    def test_multiline_ecs_group_presence_and_placeholder_headers_are_denied(self):
        bodies = (("    private bool CanExecute =>\n        _requests.count >\n        0;", "между операндами"),
                  ("    public void Execute()\n    {\n        foreach (GameEntity\n"
                   "            _ in _requests)\n        {\n            Apply();\n        }\n    }", "итератор Entity"))
        for body, reason in bodies:
            with self.subTest(body=body):
                self.stage_ecs(body)
                self.denied(self.hook('git commit -m "Исправил обход"'), reason)

    def test_collection_counts_and_nonzero_group_comparisons_are_allowed(self):
        comparisons = ("_entities.Count > 0", "0 == _byId.Count", "_entities.count != 0",
                       "_requests.count > 1", "2 == _requests.Count", "_requests.count < 10",
                       "_requests.count > 0.5", "0.5 < _requests.Count")
        for comparison in comparisons:
            with self.subTest(comparison=comparison):
                self.stage_ecs("    private bool CanExecute =>\n        " + comparison + ";")
                self.commit_allowed(self.hook('git commit -m "Исправил обход"'))

    def test_numeric_placeholders_lambdas_and_tuple_discards_are_allowed(self):
        self.stage_ecs("    public void Execute()\n    {\n"
                       "        foreach (int _ in _numbers)\n        {\n"
                       "            Apply();\n        }\n"
                       "        foreach ((GameEntity coin, int _) in _pairs)\n        {\n"
                       "            Handle(coin);\n        }\n"
                       "        Handle(_requests.Select(_ => true));\n"
                       "        (GameEntity coin, _) = ReadPair();\n    }")
        self.commit_allowed(self.hook('git commit -m "Исправил обход"'))

    def test_ecs_checks_ignore_comments_and_string_literals(self):
        self.stage_ecs('    public void Execute()\n    {\n'
                       '        string text = "foreach (GameEntity _ in _requests) _requests.count > 0";\n'
                       '        string escaped = "\\\" _requests.Count == 0 \\\"";\n'
                       '        string verbatim = @"""quoted"" _requests.count != 0";\n'
                       '        string multiline = @"\n_requests.count > 0\n";\n'
                       '        string raw = """\nforeach (var _ in _requests)\n_requests.count > 0\n""";\n'
                       '        char quote = \'"\';\n'
                       '        // foreach (GameEntity _ in _requests) _requests.Count == 0\n'
                       '        /*\nforeach (MetaEntity __ in _boards)\n0 < _boards.count\n*/\n'
                       '        Apply();\n    }')
        self.commit_allowed(self.hook('git commit -m "Исправил обход"'))

    def test_ecs_checks_do_not_infer_groups_from_comments_or_strings(self):
        self.stage("public class VictoryDialogue\n{\n"
                   '    private const string DECLARATION = "IGroup<GameEntity> _entities;";\n'
                   "    // private readonly IGroup<GameEntity> _entities;\n"
                   "    private readonly List<GameEntity> _entities;\n"
                   "    private bool CanExecute =>\n        _entities.Count > 0;\n}\n")
        self.commit_allowed(self.hook('git commit -m "Исправил обход"'))

    def test_ecs_checks_only_block_added_violations(self):
        source = self.stage_ecs("    public void Execute()\n    {\n"
                                "        foreach (GameEntity _ in _requests)\n        {\n"
                                "            Apply();\n        }\n    }")
        self.git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
                 "commit", "-qm", "Добавил старую фикстуру")
        self.stage(source.replace("    public void Execute()", "    private int _value;\n\n    public void Execute()"))
        self.commit_allowed(self.hook('git commit -m "Исправил поле"'))
        self.stage(source.replace("GameEntity _ in _requests", "GameEntity __ in _requests"))
        self.denied(self.hook('git commit -m "Исправил обход"'), "итератор Entity")

    def test_ecs_group_declarations_are_read_from_index(self):
        source = self.stage_ecs("    public void Execute()\n    {\n"
                                "        foreach (var _ in _requests)\n            Apply();\n    }")
        (self.repo / FILE).write_text(source.replace("IGroup<GameEntity>", "List<GameEntity>"))
        self.denied(self.hook('git commit -m "Исправил обход"'), "итератор Entity")

    def test_destructed_filter_needs_a_reachable_mark(self):
        def feature(*systems):
            return ("public class GameplayFeature : Feature\n{\n    public GameplayFeature(ISystemFactory systems)\n    {\n"
                    + "".join(f"        Add(systems.Create<{system}>());\n" for system in systems) + "    }\n}\n")

        def system(name, matcher, body):
            return (f"public class {name} : IExecuteSystem\n{{\n    private readonly IGroup<GameEntity> _requests;\n\n"
                    f"    public {name}(GameContext game)\n    {{\n        _requests = game.GetGroup({matcher});\n    }}\n\n{body}\n}}\n")

        matcher = "GameMatcher.AllOf(GameMatcher.VictoryRequest)"
        read = "    public void Execute() => Apply(_requests.count);"
        mark = ("    public void Execute()\n    {\n        foreach (GameEntity request in _requests.GetEntities(_buffer))\n"
                "            request.isDestructed = true;\n    }")
        self.stage(feature("VictoryReadSystem", "VictoryMarkSystem"), "Assets/Code/Gameplay/GameplayFeature.cs")
        self.stage(system("VictoryReadSystem", matcher, read), "Assets/Code/Gameplay/VictoryReadSystem.cs")
        self.stage(system("VictoryMarkSystem", matcher, mark), "Assets/Code/Gameplay/VictoryMarkSystem.cs")
        self.git("-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
                 "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
                 "commit", "-qm", "Добавил системы")
        filtered = matcher + ".NoneOf(GameMatcher.Destructed)"
        self.stage(system("VictoryReadSystem", filtered, read), "Assets/Code/Gameplay/VictoryReadSystem.cs")
        self.denied(self.hook('git commit -m "Добавил фильтр"'), "NoneOf(Destructed) без пути: сущность с VictoryRequest")
        self.stage(feature("VictoryMarkSystem", "VictoryReadSystem"), "Assets/Code/Gameplay/GameplayFeature.cs")
        self.commit_allowed(self.hook('git commit -m "Добавил фильтр"'))
        self.stage(system("VictoryReadSystem", filtered, mark), "Assets/Code/Gameplay/VictoryReadSystem.cs")
        self.denied(self.hook('git commit -m "Добавил фильтр"'), "у выборки, которую система только гасит")

    def build_environment(self, body, project=True):
        if project:
            file = self.repo / "src/game/Code.csproj"
            file.parent.mkdir(parents=True)
            file.touch()
        binaries = self.root / "bin"
        binaries.mkdir()
        dotnet = binaries / "dotnet"
        dotnet.write_text("#!/bin/sh\n" + body + "\n")
        dotnet.chmod(0o755)
        return os.environ | {"PATH": str(binaries) + os.pathsep + os.environ["PATH"],
                             "CLAUDE_PROJECT_DIR": str(self.repo)}

    def test_successful_build_returns_empty_output(self):
        env = self.build_environment("exit 0")
        self.assertEqual(self.hook("git push origin main", script="verify-builds.sh", env=env), "")

    def test_build_error_returns_valid_deny_json(self):
        env = self.build_environment("printf '%s\\n' 'error CS0001: fixture failure'\nexit 1")
        self.denied(self.hook("git push origin main", script="verify-builds.sh", env=env), "CS0001")

    def test_build_uses_codex_directory_without_claude_environment(self):
        env = self.build_environment("printf '%s\\n' 'error CS0001: fixture failure'\nexit 1")
        env.pop("CLAUDE_PROJECT_DIR", None)
        for cwd, workdir in ((self.other, self.repo), (self.repo, None)):
            with self.subTest(cwd=cwd, workdir=workdir):
                output = self.hook("git push origin main", script="verify-builds.sh", env=env,
                                   cwd=cwd, workdir=workdir)
                self.denied(output, "CS0001")

    def test_build_directory_flags_and_cd_select_the_actual_repository(self):
        env = self.build_environment("printf '%s\\n' 'error CS0001: fixture failure'\nexit 1")
        env.pop("CLAUDE_PROJECT_DIR", None)
        for prefix in (f"git -C {shlex.quote(str(self.repo))} ", f"cd {shlex.quote(str(self.repo))} && git "):
            with self.subTest(prefix=prefix):
                output = self.hook(prefix + "push origin main", script="verify-builds.sh", env=env, cwd=self.other)
                self.denied(output, "CS0001")

    def test_git_directory_status_does_not_build(self):
        marker = self.root / "dotnet-called"
        env = self.build_environment(f"touch {shlex.quote(str(marker))}\nexit 1")
        command = f"git -C {shlex.quote(str(self.repo))} status --short"
        self.assertEqual(self.hook(command, script="verify-builds.sh", env=env, cwd=self.other), "")
        self.assertFalse(marker.exists())

    def test_build_diagnostic_with_backslashes_and_quotes_is_valid_json(self):
        env = self.build_environment("printf '%s\\n' 'error CS0001: C:\\src\\file.cs: unexpected \"token\"'\nexit 1")
        self.denied(self.hook("git push origin main", script="verify-builds.sh", env=env), "CS0001")

    def test_no_projects_and_unrelated_commands_do_not_build(self):
        marker = self.root / "dotnet-called"
        env = self.build_environment(f"touch {shlex.quote(str(marker))}\nexit 1", project=False)
        for command in ("git push origin main", "git status --short"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command, script="verify-builds.sh", env=env), "")
        self.assertFalse(marker.exists())

    def test_branch_deletion_push_does_not_build(self):
        marker = self.root / "dotnet-called"
        env = self.build_environment(f"touch {shlex.quote(str(marker))}\nexit 1")
        for command in ("git push origin --delete alex/feature", "git push -d origin alex/feature",
                        "git push origin :alex/feature",
                        f"git -C {shlex.quote(str(self.repo))} push origin --delete alex/feature"):
            with self.subTest(command=command):
                self.assertEqual(self.hook(command, script="verify-builds.sh", env=env), "")
        self.assertFalse(marker.exists())
        for command in ("git push origin --delete alex/old && git push origin main", "git push origin HEAD:alex/feature"):
            with self.subTest(command=command):
                self.denied(self.hook(command, script="verify-builds.sh", env=env), "Сборка падает")

    def test_merged_server_branches_list_only_origin_task_branches(self):
        for ref in ("refs/remotes/origin/main", "refs/remotes/origin/alex/feature", "refs/remotes/gitlab/main"):
            self.git("update-ref", ref, "HEAD")
        output = json.loads(self.hook("git fetch --prune", script="pr-description-reminder.py",
                                      tool_response={"exit_code": 0}))["hookSpecificOutput"]
        self.assertIn("Влитые ветки на сервере", output["additionalContext"])
        self.assertIn("origin/alex/feature", output["additionalContext"])
        self.assertIn("без вопроса владельцу", output["additionalContext"])
        self.assertNotIn("gitlab/main", output["additionalContext"])


class CardReminderTests(unittest.TestCase):
    def reminder(self, tool, tool_input, tool_response=None):
        event = {"cwd": str(ROOT), "tool_name": tool, "tool_input": tool_input, "tool_response": tool_response}
        result = subprocess.run([sys.executable, "-B", str(SCRIPTS / "gd-card-reminder.py")], input=json.dumps(event),
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_card_read_puts_game_design_filter_next_to_card(self):
        for tool, tool_input in (("mcp__0335a559__trelloReadCard", {"action": "get"}),
                                 ("mcp__claude-in-chrome__navigate", {"url": "https://trello.com/c/YVFb7IVV"})):
            with self.subTest(tool=tool):
                context = json.loads(self.reminder(tool, tool_input))["hookSpecificOutput"]
                self.assertEqual(context["hookEventName"], "PostToolUse")
                self.assertIn("## Что брать из материалов геймдизайна", context["additionalContext"])
                self.assertIn("раздели её на 200", context["additionalContext"])

    def test_card_read_lists_links_from_description_and_comments(self):
        drive = "https://drive.google.com/file/d/1"
        card = {"cards": {"nodes": [{
            "desc": "Макет: https://www.figma.com/design/abc?node-id=1-2.",
            "webUrl": "https://trello.com/c/YVFb7IVV",
            "members": [{"avatarUrl": "https://trello-members.s3.amazonaws.com/a.png"}],
            "comments": [{"text": f'Видео [{drive}]({drive} "smartCard-inline")',
                          "creator": {"avatarUrl": "https://trello-members.s3.amazonaws.com/b.png"}}]}]}}
        for response in (json.dumps(card), [{"type": "text", "text": json.dumps(card)}], card):
            with self.subTest(response=type(response).__name__):
                context = json.loads(self.reminder("mcp__0335a559__trelloReadCard", {"action": "get"}, response))
                context = context["hookSpecificOutput"]["additionalContext"]
                self.assertIn("- https://www.figma.com/design/abc?node-id=1-2\n", context)
                self.assertEqual(context.count(drive), 1)
                self.assertNotIn("trello-members", context)
                self.assertNotIn("trello.com/c/", context)
                self.assertIn("list_attachments", context)
                self.assertIn("перед передачей МР перечитай", context)

    def test_card_lists_writes_and_other_tools_stay_silent(self):
        for tool, tool_input in (("mcp__0335a559__trelloWriteCard", {"action": "move"}), ("Bash", {"command": "ls"}),
                                 ("mcp__0335a559__trelloReadCard", {"action": "list_by_list"}),
                                 ("mcp__claude-in-chrome__navigate", {"url": "https://github.com"})):
            with self.subTest(tool=tool):
                self.assertEqual(self.reminder(tool, tool_input), "")


class TestFailureReminderTests(unittest.TestCase):
    def reminder(self, tool, tool_input, **event):
        event.update({"cwd": str(ROOT), "tool_name": tool, "tool_input": tool_input})
        result = subprocess.run([sys.executable, "-B", str(SCRIPTS / "test-failure-reminder.py")], input=json.dumps(event),
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_failed_run_reminds_to_fix_tests_without_asking(self):
        running = {"result": {"data": {"status": "running", "progress": {"failures_so_far": [
            {"full_name": "Code.Tests.PlayMode.LevelVictoryVideoTests.WhenVideoReportsAnError", "message": "Expected"}]}}}}
        not_started = {"result": {"data": {"status": "failed", "error": "Test job failed to initialize"}}}
        test_run = '<test-run id="2" testcasecount="246" result="Failed(Child)" total="246" passed="245" failed="1">'
        cases = (("Bash", {"command": "grep '<test-run' playmode.xml"},
                  {"tool_response": {"stdout": test_run, "stderr": "", "interrupted": False}}),
                 ("Bash", {"command": "scripts/run_editmode.sh"}, {"hook_event_name": "PostToolUseFailure",
                  "error": "Exit code 1\n\x1b[31m\x1b[1mSummary: FAIL\x1b[0m  total=280 passed=279 failed=1"}),
                 ("Bash", {"command": "scripts/run_playmode_isolated.sh"},
                  {"tool_response": {"stdout": "\x1b[31m\x1b[1mFAIL\x1b[0m Unity produced no result xml"}}),
                 ("Bash", {"cmd": "tail unity.log"},
                  {"tool_response": "Test run completed. Exiting with code 2 (Failed). One or more tests failed."}),
                 ("mcp__unityMCP__get_test_job", {"job_id": "1"},
                  {"tool_response": [{"type": "text", "text": json.dumps(running)}]}),
                 ("mcp__unityMCP__get_test_job", {"job_id": "1"}, {"tool_response": not_started}))
        for tool, tool_input, event in cases:
            with self.subTest(tool=tool, event=event):
                output = json.loads(self.reminder(tool, tool_input, **event))["hookSpecificOutput"]
                self.assertEqual(output["hookEventName"], event.get("hook_event_name", "PostToolUse"))
                self.assertIn("почини сам", output["additionalContext"])
                self.assertIn("не спрашивай «починить?»", output["additionalContext"])

    def test_passed_runs_and_other_output_stay_silent(self):
        passed = {"result": {"data": {"status": "succeeded", "progress": {"failures_so_far": []},
                                      "result": {"summary": {"total": 16, "passed": 16, "failed": 0}}}}}
        cases = (("Bash", {"command": "grep '<test-run' playmode.xml"},
                  {"tool_response": {"stdout": '<test-run result="Passed" total="246" passed="246" failed="0">'}}),
                 ("Bash", {"command": "scripts/run_playmode_isolated.sh"},
                  {"tool_response": {"stdout": "Summary: PASS  total=246 passed=246 failed=0"}}),
                 ("Bash", {"command": "gh run list --json status"}, {"tool_response": {"stdout": '{"status": "failed", "failed": 3}'}}),
                 ("Bash", {"command": "dotnet build"}, {"tool_response": {"stdout": "Build FAILED."}}),
                 ("Bash", {"command": "cat scripts/run_editmode.sh"},
                  {"tool_response": {"stdout": 'echo "${RED}${BOLD}Summary: FAIL${RESET}  total=$TOTAL passed=$PASSED"'}}),
                 ("mcp__unityMCP__get_test_job", {"job_id": "1"}, {"tool_response": [{"type": "text", "text": json.dumps(passed)}]}),
                 ("mcp__unityMCP__read_console", {"action": "get"}, {"tool_response": 'result="Failed" "status": "failed"'}),
                 ("Read", {"file_path": "playmode.xml"}, {"tool_response": 'result="Failed"'}))
        for tool, tool_input, event in cases:
            with self.subTest(tool=tool, event=event):
                self.assertEqual(self.reminder(tool, tool_input, **event), "")


class GuidelinesPathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="guidelines-path-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        spec = importlib.util.spec_from_file_location("guidelines_path_test", SCRIPTS / "guidelines_path.py")
        self.resolver = importlib.util.module_from_spec(spec)
        with patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(self.resolver)

    def document(self, plugin, name="AI_COLLABORATION_GUIDELINES.md"):
        path = plugin / "skills" / "unity-project-guidelines" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Правила\n")
        return path

    def resolve(self, runtime, name="AI_COLLABORATION_GUIDELINES.md"):
        script = runtime / "scripts" / "agent-hooks" / "guidelines_path.py"
        with patch.object(self.resolver, "__file__", str(script)):
            return Path(self.resolver.guidelines_path(name))

    def test_source_layout_reads_current_guidelines(self):
        plugin = self.root / "source"
        document = self.document(plugin)
        self.assertEqual(self.resolve(plugin / "runtime").resolve(), document.resolve())
        document.write_text("# Обновлённые правила\n")
        self.assertEqual(self.resolve(plugin / "runtime").read_text(), "# Обновлённые правила\n")

    def test_claude_layout_reads_guidelines_from_main_plugin(self):
        plugin = self.root / "claude" / "cache" / "unity-project-guidelines" / "690b5c9"
        document = self.document(plugin, "GIT_WORKFLOW.md")
        self.assertEqual(self.resolve(plugin / "runtime", "GIT_WORKFLOW.md").resolve(), document.resolve())

    def test_codex_layout_reads_sibling_guidelines_plugin(self):
        cache = self.root / "codex" / "cache" / "unity-project-guidelines"
        runtime = cache / "unity-project-hooks" / "local"
        document = self.document(cache / "unity-project-guidelines" / "local")
        self.assertEqual(self.resolve(runtime).resolve(), document.resolve())

    def test_missing_document_reports_required_main_plugin(self):
        with self.assertRaisesRegex(FileNotFoundError, "unity-project-guidelines"):
            self.resolve(self.root / "source" / "runtime")


class RuntimePackageTests(unittest.TestCase):
    def handlers(self, manifest, plugin):
        definition = json.loads(manifest.read_text())["hooks"]
        hooks = json.loads((plugin / definition.removeprefix("./")).read_text())["hooks"]
        return [(event, handler) for event, groups in hooks.items()
                for group in groups for handler in group["hooks"]]

    def test_codex_main_plugin_is_skills_only(self):
        manifest = json.loads((ROOT / ".codex-plugin" / "plugin.json").read_text())
        self.assertFalse(manifest.get("hooks"))
        self.assertTrue((ROOT / manifest["skills"].removeprefix("./")).is_dir())
        self.assertFalse((ROOT / "hooks" / "hooks.json").exists())

    def test_codex_marketplace_separates_the_runtime_package(self):
        marketplace = json.loads((ROOT / ".agents" / "plugins" / "marketplace.json").read_text())
        sources = {plugin["name"]: (ROOT / plugin["source"]["path"]).resolve()
                   for plugin in marketplace["plugins"]}
        self.assertEqual(sources["unity-project-guidelines"], ROOT.resolve())
        self.assertEqual(sources["unity-project-hooks"], RUNTIME.resolve())

    def test_codex_runtime_has_seven_unique_local_handlers(self):
        handlers = self.handlers(RUNTIME / ".codex-plugin" / "plugin.json", RUNTIME)
        self.assertEqual(len(handlers), 7)
        self.assertCountEqual([event for event, _ in handlers], ["UserPromptSubmit", "PreToolUse", "PreToolUse", "PreToolUse",
                                                                 "PostToolUse", "PostToolUse", "PostToolUse"])
        scripts = []
        for _, handler in handlers:
            arguments = shlex.split(handler["command"].replace("${CLAUDE_PLUGIN_ROOT}", str(RUNTIME)))
            script = Path(arguments[-1]).resolve()
            self.assertTrue(script.is_file())
            self.assertTrue(script.is_relative_to(RUNTIME.resolve()))
            if arguments[0] == "python3":
                self.assertIn("-B", arguments)
            scripts.append(script.name)
        self.assertCountEqual(scripts, ["commit-guard.py", "verify-builds.sh", "mcp-long-command-guard.py", "prompt-reminders.py",
                                        "pr-description-reminder.py", "gd-card-reminder.py", "test-failure-reminder.py"])

    def test_claude_main_plugin_points_once_to_same_runtime(self):
        handlers = self.handlers(ROOT / ".claude-plugin" / "plugin.json", ROOT)
        self.assertEqual(len(handlers), 9)
        commands = [shlex.split(handler["command"].replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT))) for _, handler in handlers]
        self.assertTrue(all(command[:3] == ["python3", "-B", str(SCRIPTS / "run-installed.py")] for command in commands))
        scripts = [command[3] for command in commands]
        self.assertTrue(all((SCRIPTS / script).is_file() for script in scripts))
        self.assertCountEqual(scripts, ["commit-guard.py", "verify-builds.sh", "mcp-long-command-guard.py", "prompt-reminders.py",
                                        "pr-description-reminder.py", "gd-card-reminder.py", "test-failure-reminder.py",
                                        "test-failure-reminder.py", "summary-guard.py"])

    def test_claude_hooks_run_the_installed_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            plugins = Path(temporary) / "plugins"
            old, new = (plugins / "cache" / "market" / "rules" / version / "runtime" / "scripts" / "agent-hooks"
                        for version in ("old", "new"))
            for scripts in (old, new):
                scripts.mkdir(parents=True)
                (scripts / "probe.py").write_text("import sys\nprint(__file__, sys.stdin.read(), *sys.argv[1:])\n")
            shutil.copy(SCRIPTS / "run-installed.py", old)
            run = lambda: subprocess.run([sys.executable, "-B", str(old / "run-installed.py"), "probe.py", "flag"],
                                         input="payload", capture_output=True, text=True, timeout=15).stdout
            self.assertRegex(run(), r"/old/runtime/scripts/agent-hooks/probe\.py payload flag")
            (plugins / "installed_plugins.json").write_text(json.dumps({"plugins": {"rules@market": [
                {"installPath": str(new.parents[2]), "lastUpdated": "2026-11-21T09:37:21.467Z"}]}}))
            self.assertRegex(run(), r"/new/runtime/scripts/agent-hooks/probe\.py payload flag")
            (new / "probe.py").unlink()
            self.assertRegex(run(), r"/old/runtime/scripts/agent-hooks/probe\.py payload flag")

    def test_runtime_excludes_guidelines_tests_and_generated_files(self):
        forbidden = [str(path.relative_to(RUNTIME)) for path in RUNTIME.rglob("*")
                     if path.is_symlink() or path.name == "__pycache__" or path.suffix in (".md", ".pyc", ".log")
                     or path.name.startswith("test_")]
        self.assertEqual(forbidden, [])
        self.assertFalse(Path(__file__).resolve().is_relative_to(RUNTIME.resolve()))


if __name__ == "__main__":
    unittest.main()
