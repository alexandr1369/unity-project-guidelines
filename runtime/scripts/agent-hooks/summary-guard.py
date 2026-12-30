#!/usr/bin/env python3
# Хук Claude Code (Stop): возвращает на переделку сводку билда со знаками, которых нет в обычном сообщении с клавиатуры:
# «ёлочками», двоеточием и тире. Владелец пересылает сводку как есть и каждый раз убирал их руками.
# Правило — UNITY_BUILD_GUIDELINES.md, «Сводка билда для команды».
import json
import re
import sys

data = json.load(sys.stdin)
summaries = re.findall(r"^[ \t]*```[^\n]*\n(\s*Билдик \d+.*?)```", data.get("last_assistant_message") or "", re.M | re.S)
signs = sorted(set(re.findall(r"[«»—]|:(?!//)", "".join(summaries))))
if signs and not data.get("stop_hook_active"):
    print(json.dumps({"decision": "block", "reason": "В сводке билда стоят знаки " + " ".join(signs) + ": названия бери в прямые кавычки \"…\", "
                      "вместо двоеточия и тире ставь скобки, «+» или запятую. Отдай исправленную сводку целиком."}, ensure_ascii=False))
