#!/usr/bin/env python3
# Хук Claude Code и Codex (PostToolUse): после чтения карточки трекера кладёт агенту рядом с её текстом раздел
# «Что брать из материалов геймдизайна» из AI_COLLABORATION_GUIDELINES.md. Карточку пишет нейросеть ГД, которая
# проект не видела, поэтому каждый пункт до кода сверяется с гайдлайнами и архитектурой и делается самым простым способом.
# К карточке из API добавляет ссылки из описания и комментариев: вложения туда не входят, а ссылки ГД оставляет и в тексте.
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from guidelines_path import guidelines_section

MATERIALS_SECTION = "## Что брать из материалов геймдизайна"
CARD_READ_TOOL = re.compile(r"trello\w*read\w*card", re.I)
CARD_URL = re.compile(r"trello\.com/c/", re.I)
LINK = re.compile(r"https?://[^\s()\[\]<>\"']+")


def card_texts(value, key=""):
    # Описание и комментарии карточки из ответа трекера: JSON строкой, блоками MCP или объектом.
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            if key in ("desc", "text"):
                yield value
            return
    if isinstance(value, dict):
        for name, item in value.items():
            yield from card_texts(item, name)
    elif isinstance(value, list):
        for item in value:
            yield from card_texts(item, key)


data = json.load(sys.stdin)
tool = data.get("tool_name") or ""
tool_input = data.get("tool_input") or {}
card_read = CARD_READ_TOOL.search(tool) and tool_input.get("action", "get") == "get"
card_opened = tool.endswith("navigate") and CARD_URL.search(json.dumps(tool_input, ensure_ascii=False))
if not card_read and not card_opened:
    sys.exit(0)

reminder = ("Прочитана карточка трекера. До кода, макетов и ветки раздели её на 200: каждый пункт сначала сверь с гайдлайнами, "
            "архитектурой и аналогом в проекте и делай самым простым и чистым способом, который даёт игроку главное. "
            "Новый модуль или интеграцию SDK сначала найди в других проектах на этой машине: готовый переноси файлами как есть. "
            "Деталь, ради которой в коде появятся своё состояние, ожидание или синхронизация, упрости или отложи.\n\n")
if card_read:
    reminder += ("Вложения в этот ответ не входят: открой `list_attachments` и каждое вложение. ГД дописывает комментарии "
                 "и по ходу работы — перед передачей МР перечитай комментарии и вложения.")
    found = (match.rstrip(".,;:!?") for text in card_texts(data.get("tool_response")) for match in LINK.findall(text))
    links = dict.fromkeys(found)
    if links:
        reminder += "\nСсылки из описания и комментариев — открой каждую, как вложение:\n" + "\n".join("- " + link for link in links)
    reminder += "\n\n"
reminder += guidelines_section(MATERIALS_SECTION)
print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": reminder}}, ensure_ascii=False))
