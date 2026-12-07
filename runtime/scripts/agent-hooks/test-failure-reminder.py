#!/usr/bin/env python3
# Хук Claude Code и Codex (PostToolUse, у Claude ещё PostToolUseFailure): если в выводе команды или Unity MCP упал тест
# или прогон, напоминает, что тесты целиком на ассистенте: упавший он чинит сам, а владельца не спрашивает «починить?».
import json
import re
import sys

COMMAND_FAILURE = re.compile(r'result="Failed'                   # NUnit XML: test-case, test-suite, test-run
                             r'|\bfailed="[1-9]'                  # NUnit XML: счётчик упавших
                             # scripts/run_*.sh проекта: итог и прогон без результатов, но не их исходник с ${RESET}
                             r'|FAIL(?:\x1b\[[\d;]*m)?\s+(?:total=\d|Unity produced no result xml)'
                             r'|\(no result xml, unityExit=\d'
                             r'|Exiting with code 2 \(Failed\)')  # лог Unity в batchmode
MCP_FAILURE = re.compile(r'"failures_so_far":\s*\[\s*\{|"failed":\s*[1-9]|"status":\s*"failed"')
MCP_TEST_TOOL = re.compile(r"(?:run_tests|get_test_job)$")


def texts(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        yield json.dumps(value, ensure_ascii=False)
        for item in value.values() if isinstance(value, dict) else value:
            yield from texts(item)


data = json.load(sys.stdin)
tool_input = data.get("tool_input") or {}
if MCP_TEST_TOOL.search(data.get("tool_name") or ""):
    failure = MCP_FAILURE
elif tool_input.get("command") or tool_input.get("cmd"):
    failure = COMMAND_FAILURE
else:
    sys.exit(0)
if not any(failure.search(text) for text in texts([data.get("tool_response"), data.get("error")])):
    sys.exit(0)

reminder = ("В выводе упавший тест или прогон тестов. Тесты целиком на тебе: разбери причину сейчас и почини сам — в текущем МР, "
            "если поломку внесла эта правка, иначе отдельным МР от main тем же заходом. Прогон, который не запустился, "
            "перезапусти сам. Владельца не спрашивай «починить?»: в отчёте одна строка — что падало, почему и в каком МР "
            "исправлено. Правило — AI_COLLABORATION_GUIDELINES.md, «Зона ответственности ассистента».")
print(json.dumps({"hookSpecificOutput": {"hookEventName": data.get("hook_event_name") or "PostToolUse",
                                         "additionalContext": reminder}}, ensure_ascii=False))
