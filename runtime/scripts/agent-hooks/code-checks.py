#!/usr/bin/env python3
# Механические проверки C#-кода по правилам _guidelines. Запускается из commit-guard.py перед `git commit`
# ассистента и смотрит только индексированные изменения: нарушение в строках, которые коммит не трогает, не мешает.
# Каждое новое правило, которое можно проверить механически, добавляется сюда (AI_COLLABORATION_GUIDELINES.md,
# «Проверка нового правила»).
import json
import os
import re
import shlex
import subprocess
import sys
from collections import Counter, defaultdict, namedtuple


# Ответы команд на время одной проверки: правила спрашивают у git одно и то же, индекс за это время не меняется,
# а на большом PR повторы занимали три четверти времени и проверка не укладывалась в лимит хука.
answers = None


def run(args, cwd):
    if answers is None:
        return subprocess.run(args, cwd=cwd, capture_output=True, text=True).stdout

    key = (str(cwd), *args)
    if key not in answers:
        answers[key] = subprocess.run(args, cwd=cwd, capture_output=True, text=True).stdout

    return answers[key]


def changed_lines(cwd, path, base):
    numbers = set()
    for match in re.finditer(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", run(["git", "diff", "--cached", "-U0"] + base + ["--", path], cwd), re.M):
        start, count = int(match.group(1)), int(match.group(2) or "1")
        numbers.update(range(start, start + count))
    return numbers


def merge_head(cwd):
    return run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd).strip()


def added_lines(cwd, path):
    # При слиянии строки вливаемой ветки уже прошли проверку в ней: новыми считаются только строки, которых нет
    # ни в текущей ветке, ни во вливаемой, — разрешение конфликтов и правки поверх.
    numbers = changed_lines(cwd, path, [])
    merging = merge_head(cwd)
    return numbers & changed_lines(cwd, path, [merging]) if merging else numbers


CSHARP_TOKENS = re.compile(
    r'(?P<comment>//[^\n]*|/\*[\s\S]*?(?:\*/|\Z))'
    r'|(?P<raw_dollars>\$*)(?P<raw_quotes>"{3,})'
    r'|(?P<interpolated>\$@"|@\$"|\$")'
    r'|@"(?:""|[^"])*"|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\''
    r'|(?P<punctuation>::|[{}()[\]:])'
)


def csharp_string_comments(source, start, quotes=1, braces=1, verbatim=False):
    if quotes >= 3:
        closing = '"' * quotes
        opening = r"\{" + "{%d,}" % braces if braces else r"(?!)"
        tokens = re.compile(f"{closing}|{opening}")
    else:
        closing = '"'
        escape = '""' if verbatim else r"\\."
        tokens = re.compile(escape + r'|\{\{|"|\{')

    while token := tokens.search(source, start):
        start = token.end()
        if token[0] == closing:
            return start
        if token[0].startswith("{") and (quotes >= 3 or token[0] == "{"):
            start = yield from csharp_comments(source, start, braces)

    return len(source)


def csharp_comments(source, start=0, braces=0):
    nesting = []
    while token := CSHARP_TOKENS.search(source, start):
        start = token.end()
        if token["comment"]:
            yield token
        elif token["raw_quotes"]:
            start = yield from csharp_string_comments(source, start, len(token["raw_quotes"]), len(token["raw_dollars"]))
        elif token["interpolated"]:
            start = yield from csharp_string_comments(source, start, verbatim="@" in token[0])
        elif braces and token["punctuation"]:
            punctuation = token["punctuation"]
            if punctuation in ("(", "[", "{"):
                nesting.append(punctuation)
            elif nesting and punctuation in (")", "]", "}"):
                nesting.pop()
            elif not nesting and punctuation == "}" and source.startswith("}" * braces, token.start()):
                return token.start() + braces
            elif not nesting and punctuation == ":":
                end = source.find("}" * braces, start)
                return end + braces if end != -1 else len(source)

    return len(source)


def established_comment(path, lines, number, comment):
    line = lines[number - 1].lstrip("\ufeff").strip()
    if comment == "// Command + G":
        return "/Editor/" in f"/{path}" and re.fullmatch(r'\[(?:UnityEditor\.)?MenuItem\("[^"]+ %g"\)\]\s+// Command \+ G', line)
    if comment == "// Has execution order to start before every other script":
        return (path.endswith("/SwitchToEntrySceneInEditor.cs") and line == comment and number < len(lines)
                and lines[number].strip() == "public class SwitchToEntrySceneInEditor : MonoBehaviour")
    return False


def added_production_comments(cwd, path, lines, added, previous_path):
    if any(part in f"/{path}" for part in CODE_EXCLUDES):
        return

    source = "\n".join(lines)
    if "//" not in source and "/*" not in source:
        return
    comments = [(source.count("\n", 0, token.start()) + 1, token[0]) for token in csharp_comments(source)]
    if not comments:
        return

    def comments_in(revision, file):
        source = run(["git", "show", f"{revision}:{file}"], cwd)
        return Counter(token[0] for token in csharp_comments(source))

    previous = comments_in("HEAD", previous_path)
    merging = merge_head(cwd)
    if merging:
        previous |= comments_in(merging, path)

    # Prioritise unchanged lines so an identical new copy is reported at its added location.
    for number, comment in sorted(comments, key=lambda entry: entry[0] in added):
        if previous[comment]:
            previous[comment] -= 1
        elif not established_comment(path, lines, number, comment):
            yield number, "добавлен комментарий C#: вырази смысл именами и структурой кода или перенеси пояснение в PR"


def executable_lines(lines, start, end):
    return sum(1 for line in lines[start:end] if line.strip() and not line.strip().startswith("//") and line.strip() not in ("{", "}"))


JUMP_STATEMENT = re.compile(r"(return|continue|break|throw|goto|yield break|_\w*[sS]tateMachine\.Enter)\b")
SWITCH_LABEL = re.compile(r"(?:case\b.*|default)\s*:")


def last_step_lines(lines, start, index):
    # Строки последнего шага перед переходом: от пустой строки на уровне блока; пустая строка во вложенном блоке шаг не делит.
    boundary = index - 1
    depth = 0
    while boundary > start:
        text = lines[boundary].strip()
        if not text and depth == 0:
            break
        depth += text.count("}") - text.count("{")
        boundary -= 1
    return executable_lines(lines, boundary + 1, index)


def jump_spacing(lines, added):
    # CODE_STYLE.md: перед оператором перехода пустая строка, если в блоке больше двух строк на экране; при двух — вплотную.
    # Строки считаются по экрану: инициализатор объекта или цепочка на несколько строк — уже не «две строки».
    # Блок — тело в фигурных скобках или секция case в switch; тело if без скобок блоком не считается.
    # Блок, уже поделённый пустой строкой, может кончаться шагом «одна строка и переход» вплотную.
    # Переход в следующий state последней инструкцией блока — такой же выход; в середине блока это обычный вызов.
    for index, line in enumerate(lines):
        text = line.strip()
        jump = JUMP_STATEMENT.match(text)
        if not jump:
            continue
        indent = len(line) - len(line.lstrip())
        previous = index - 1
        while previous >= 0 and not lines[previous].strip():
            previous -= 1
        if previous < 0 or (len(lines[previous]) - len(lines[previous].lstrip()) < indent and lines[previous].strip() != "{"):
            continue
        if not lines[previous].rstrip().endswith((";", "{", "}")):
            continue
        start = index - 1
        while start >= 0 and not (len(lines[start]) - len(lines[start].lstrip()) < indent and (lines[start].strip() == "{" or SWITCH_LABEL.fullmatch(lines[start].strip()))):
            start -= 1
        end = index + 1
        while end < len(lines) and not (len(lines[end]) - len(lines[end].lstrip()) < indent and (lines[end].strip() == "}" or SWITCH_LABEL.fullmatch(lines[end].strip()))):
            end += 1
        if start < 0 or not added.intersection(range(start + 1, end + 2)):
            continue
        statement_end = index
        balance = 0
        while statement_end < end:
            text_line = lines[statement_end]
            balance += text_line.count("{") + text_line.count("(") - text_line.count("}") - text_line.count(")")
            if balance <= 0 and text_line.rstrip().endswith(";"):
                break
            statement_end += 1
        before = executable_lines(lines, start + 1, index)
        if before == 0 or jump.group(1).endswith("Enter") and executable_lines(lines, statement_end + 1, end):
            continue
        jump_lines = executable_lines(lines, index, statement_end + 1)
        count = before + jump_lines
        blank = not lines[index - 1].strip()
        if count <= 2 and blank:
            yield index + 1, f"перед {jump.group(1)} лишняя пустая строка: в блоке две строки"
        elif count > 2 and not blank and last_step_lines(lines, start, index) + jump_lines > 2:
            yield index + 1, f"перед {jump.group(1)} нужна пустая строка: в блоке больше двух строк"


CONTROL_HEADER = re.compile(r"[ \t]*(?:if|while|for|foreach|switch)[ \t]*\((?P<header>.*)$")
ASSIGNED_NAME = re.compile(r"[ \t]*(?:[\w.]+(?:<[^;=()]*>)?\??(?:\[,*\])*[ \t]+)?(?P<name>[A-Za-z_][\w.]*)[ \t]*(?:[-+*/%&|^]|\?\?)?=(?![=>])"
                           r"|[ \t]*(?:\+\+|--)(?P<prefix>[A-Za-z_][\w.]*)[ \t]*;|[ \t]*(?P<postfix>[A-Za-z_][\w.]*)(?:\+\+|--)[ \t]*;")


def header_after_assignment(lines, added):
    # CODE_STYLE.md, «Методы»: две строки, где вторая работает с результатом первой, — одна мысль. Ловится частый случай:
    # заголовок if, цикла или switch сразу читает значение, которое объявила или присвоила предыдущая инструкция, а между ними
    # пустая строка. Присваивание внутри тела без скобок предыдущей инструкцией не считается.
    text = blank_literals("\n".join(lines)).split("\n")
    for index in range(2, len(text)):
        head = CONTROL_HEADER.match(text[index])
        if not head or text[index - 1].strip() or not text[index - 2].rstrip().endswith(";"):
            continue
        start = index - 2
        while (start > 0 and text[start - 1].strip() and not text[start - 1].strip().startswith("//")
               and not text[start - 1].rstrip().endswith((";", "{", "}"))):
            start -= 1
        assigned = ASSIGNED_NAME.match(text[start])
        name = assigned and (assigned["name"] or assigned["prefix"] or assigned["postfix"])
        if (not name or not added.intersection(range(start + 1, index + 2))
                or not re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", head["header"])):
            continue
        yield index + 1, f"заголовок сразу читает {name} из предыдущей инструкции: поставь его вплотную, без пустой строки"

def config_extension(lines, added):
    # OPTIONAL_ENTITAS.md: extension не заводят на конфиг и данные; чтение/миграция корневого ProgressData — исключение ARCHITECTURE_GUIDELINES.md.
    for number in sorted(added):
        if number > len(lines):
            continue
        line = lines[number - 1]
        if not re.search(r"static\s+[^(]*\(\s*this\s+\w+(Config|Data|Definition)\b", line):
            continue
        if re.search(r"\bValidate\(\s*this\s+ProgressData\b", line) or re.search(
                r"\b(?:ReadFrom|PopulateFromSave)\(\s*this\s+ProgressData\s+\w+\s*,\s*string\s+\w+\s*\)", line):
            continue
        yield number, "extension на конфиг или данные: сделай методом самого конфига"


def component_name(lines, added):
    # OPTIONAL_ENTITAS.md, «Канон именования»: ожидание называют <Факт>Required, <Verb><Object>Request,
    # <Domain>Processing или прилагательным состояния (Unclaimed), а не Pending и его синонимами.
    for number in sorted(added):
        if number > len(lines):
            continue
        match = re.search(r"class (\w+)\s*:\s*I\w*Component\b", lines[number - 1])
        word = match and re.search(r"Pending|Awaiting|Queued|Dirty|InProgress", match.group(1))
        if word:
            yield number, f"в имени компонента {match.group(1)} запрещено {word.group(0)}: <Факт>Required, <Verb><Object>Request, <Domain>Processing или прилагательное состояния"


def component_value_initializer(lines, added):
    # OPTIONAL_ENTITAS.md, «Канон именования»: поле Value компонента без инициализатора — значение приходит через Add/Replace.
    for number in sorted(added):
        if number <= len(lines) and re.search(r"I\w*Component\s*\{.*\bValue\s*=", lines[number - 1]):
            yield number, "у поля Value компонента инициализатор: убери, значение приходит через Add/Replace"


def progress_data_default(lines, added, path=""):
    # ARCHITECTURE_GUIDELINES.md, «Сохранение состояния сущностей»: начальное значение поля ProgressData ставит создание прогресса нового
    # игрока из конфига. Пустая коллекция или вложенные данные через new() — не значение.
    if "/Progress/Data/" not in path:
        return
    for number in sorted(added):
        if number <= len(lines) and re.match(
                r"\s*(?:\[[^\]]*\]\s*)*public\s+(?!const\b|static\b|event\b)[\w<>?,\[\]. ]+?\s+\w+\s*(?:\{[^}]*\}\s*)?=(?![=>]|\s*(?:new|null)\b)", lines[number - 1]):
            yield number, "значение по умолчанию в данных прогресса: ставь его из конфига там, где создаётся прогресс нового игрока"


def component_transform(lines, added):
    # OPTIONAL_ENTITAS.md, «Граница с MonoBehaviour»: Transform в компоненте — точка, которая едет с view сущности (имя …Point,
    # …Points), или собственный view сущности. Неподвижную точку registrar кладёт Vector3.
    for number in sorted(added):
        if number > len(lines):
            continue
        match = re.search(r"class (\w+)\s*:\s*I\w*Component\s*\{\s*public\s+(?:UnityEngine\.)?Transform\b", lines[number - 1])
        name = re.sub(r"Component$", "", match.group(1)) if match else ""
        if match and name not in ("TransformRef", "Transform") and not re.search(r"Points?$", name):
            yield number, f"{match.group(1)} хранит Transform: компонент точки, которая едет с view, называется …Point, а неподвижную точку registrar кладёт Vector3"


CONTEXTS = ("Game", "Meta", "Input")
COMPONENT_CONTEXTS = re.compile(r"^\s*(?P<attributes>(?:\[[^\]]*\]\s*)+)(?:public\s+)?(?:sealed\s+)?class\s+(?P<name>\w+)\s*:\s*[^{]*\bI\w*Component\b")


def component_context(lines, added):
    # OPTIONAL_ENTITAS.md, «Сущности и компоненты»: компонент объявляется в одном контексте — там, где живёт его сущность.
    # Запрос из другого контекста несёт свои компоненты (DebugGems в Game), сохраняемый Gems остаётся в Meta.
    # Исключение — технические Id и Destructed, которые есть у сущностей каждого контекста.
    for number in sorted(added):
        if number > len(lines):
            continue

        match = COMPONENT_CONTEXTS.match(blank_literals(lines[number - 1]))
        if not match or match.group("name") in ("Id", "Destructed"):
            continue

        contexts = [word for word in re.findall(r"\w+", match.group("attributes")) if word in CONTEXTS]
        if len(contexts) > 1:
            yield number, (f"компонент {match.group('name')} объявлен в контекстах {', '.join(contexts)}: компонент живёт в одном "
                           f"контексте, запросу из другого контекста заводят свои компоненты (DebugGems, а не [Game, Meta] Gems)")


RECORD_COPY = re.compile(r"(?:\b[\w.<>\[\],?]+|\bvar)\s+(\w+)\s*=\s*(\w+)\s*\.\s*([A-Z]\w*)\s*;")
RECORD_LOCAL = re.compile(r"\b(\w+)\s*=\s*new\b[\w\s.<>,()]*?\{([^{}]*)\}\s*;")
RECORD_ARGUMENT = re.compile(r"\.\s*(?:Add|Replace)([A-Z]\w*)\s*\(\s*new\b[\w\s.<>,()]*?\{([^{}]*)\}\s*\)")
RECORD_FIELD = r"[A-Z]\w*\s*(?:\+\+|--|[-+*/%|&^]?=(?!=))"


def block_end(source, start):
    depth = 0
    for index in range(start, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            if not depth:
                return index
            depth -= 1
    return len(source)


def component_record(lines, added):
    # OPTIONAL_ENTITAS.md, «Канон именования»: значение компонента — один факт. Запись из нескольких полей в Value
    # раскладывают на компоненты: с ней система, меняющая одно поле, читает запись, правит копию и кладёт обратно целиком,
    # а сборка записи прямо в Add/Replace прячет несколько фактов за одним, и в запросе тоже. Запись элементом списка
    # (List<BroomMove>, List<EffectSetup>) — норма: список записей не разложить по компонентам одной сущности.
    source = blank_literals("\n".join(lines))

    def line(position):
        return source.count("\n", 0, position) + 1

    for match in RECORD_COPY.finditer(source):
        variable, entity, component = match.groups()
        end = block_end(source, match.end())
        replace = re.compile(rf"\b{entity}\s*\.\s*Replace{component}\s*\(\s*{variable}\s*\)").search(source, match.end(), end)
        change = replace and re.compile(rf"\b{variable}\s*\.\s*{RECORD_FIELD}|(?:\+\+|--)\s*{variable}\s*\.\s*[A-Z]").search(
            source, match.end(), replace.start())
        if change and added.intersection({line(match.start()), line(change.start()), line(replace.start())}):
            yield line(replace.start()), (f"{component} хранит запись, а код меняет одно её поле и кладёт запись обратно: "
                                          "каждый факт записи сделай своим компонентом")
    records = [(match.group(1), match.start(), match.group(2)) for match in RECORD_LOCAL.finditer(source)]
    records += [(None, match.start(), match.group(2)) for match in RECORD_ARGUMENT.finditer(source)]
    for variable, start, fields in records:
        if len(re.findall(r"(?:^|,)\s*[A-Z]\w*\s*=(?!=)", fields)) < 2:
            continue
        if variable:
            use = re.compile(rf"\.\s*(?:Add|Replace)([A-Z]\w*)\s*\(\s*{variable}\s*\)").search(source, start, block_end(source, start))
        else:
            use = RECORD_ARGUMENT.match(source, start)
        if use and added.intersection({line(start), line(use.start())}):
            yield line(use.start()), (f"{use.group(1)} получает запись из нескольких полей: каждый факт сделай своим компонентом, "
                                      "запись допустима только элементом списка")


def top_level_expression(expression):
    nesting, result = [], []
    for character in expression:
        if character in "([":
            result.append(character if not nesting else " ")
            nesting.append(character)
        elif character in ")]":
            if not nesting or nesting.pop() != {")": "(", "]": "["}[character]:
                return None
            result.append(character if not nesting else " ")
        else:
            result.append(character if not nesting or character == "\n" else " ")
    return None if nesting else "".join(result)


def flat_boolean_predicate(expression):
    parts = [line.strip() for line in expression.strip().splitlines()]
    if len(parts) < 2:
        return False
    operators = [re.search(r"(&&|\|\|)$", part) for part in parts[:-1]]
    if not all(operators) or len({operator[0] for operator in operators}) != 1:
        return False
    operands = [part[:operator.start()].strip() for part, operator in zip(parts, operators)] + [parts[-1]]
    for operand in operands:
        top = top_level_expression(operand)
        if not operand or top is None or re.search(r"&&|\|\||(?<!\?)\?(?![?.\[])|[;,{}]|=>|(?<![!=<>])=(?!=)", top):
            return False
    return True


def flat_ternary(expression):
    parts = [line.strip() for line in expression.strip().splitlines()]
    if len(parts) != 3 or not parts[1].startswith("?") or not parts[2].startswith(":"):
        return False
    branches = [parts[0], parts[1][1:].strip(), parts[2][1:].strip()]
    for index, branch in enumerate(branches):
        top = top_level_expression(branch)
        if not branch or top is None or re.search(r"[;,{}]", top) or index == 0 and re.search(r"(?<!\?)\?(?![?.\[])", top):
            return False
    return True


def expression_wrapping(lines, added):
    # CODE_STYLE.md, «Методы»: вызов — одной строкой или с компактным хвостом аргументов, сигнатура реализации — одной
    # строкой до 120 символов или столбцом, перенесённое условие — по связкам && и || с телом в скобках.
    # Структурная раскладка сохраняется.
    source = "\n".join(lines)

    masked, position = list(source), 0
    while token := CSHARP_TOKENS.search(source, position):
        position = token.end()
        if token["punctuation"]:
            continue
        if token["raw_quotes"] or token["interpolated"]:
            parser = csharp_string_comments(source, position, len(token["raw_quotes"]), len(token["raw_dollars"])) if token["raw_quotes"] else csharp_string_comments(source, position, verbatim="@" in token[0])
            while True:
                try:
                    next(parser)
                except StopIteration as completed:
                    position = completed.value
                    break
        literal = source[token.start():position]
        blank = re.sub(r"[^\n]", " ", literal)
        if not token["comment"]:
            blank = "{" + blank[1:-1] + "}" if "\n" in blank else "x" + blank[1:]
        masked[token.start():position] = blank
    source = "".join(masked)
    stack, pairs = [], {}
    for index, character in enumerate(source):
        if character == "(":
            stack.append(index)
        elif character == ")" and stack:
            pairs[stack.pop()] = index

    def generic_start(text, end):
        end = len(text[:end].rstrip()) - 1
        if end < 0 or text[end] != ">":
            return None
        depth = 0
        for index in range(end, -1, -1):
            depth += (text[index] == ">") - (text[index] == "<")
            if depth == 0:
                return index if re.search(r"[\w.?]+$", text[:index].rstrip()) else None
        return None

    generic_commas = set()
    for opening in pairs:
        start = generic_start(source, opening)
        if start is not None:
            generic_commas.update(index for index in range(start, opening) if source[index] == ",")
    source = "".join(" " if index in generic_commas else character for index, character in enumerate(source))
    declarations, problems = [], []

    def report(start, end, message):
        first = source.count("\n", 0, start) + 1
        last = source.count("\n", 0, end) + 1
        if added.intersection(range(first, last + 1)) and not any(left <= end and start <= right for left, right, _ in problems):
            problems.append((start, end, (first, message)))

    def expression_end(start):
        nesting = []
        for index in range(start, len(source)):
            character = source[index]
            if not nesting and character in ";,})]":
                return index
            if character in "([{":
                nesting.append(character)
            elif nesting and character in ")]}":
                nesting.pop()
        return len(source)

    def structural(expression):
        builder = re.match(r"\s*\(?\s*(?:Create(?:Meta|Input)?Entity\.Empty|[\w.]+\.CreateSequence|(?:DG\.Tweening\.)?(?:DOTween|DOVirtual)\.\w+|[\w.]+\.DO[A-Z]\w*)\s*\(", expression)
        links = re.findall(r"\n\s*\.\w+(?:<[^\n]+>)?\s*\(", expression)
        # DOTween на своей строке: первое звено — .To(...), цепочка — когда за ним идут настройки.
        tween_root = re.match(r"\s*(?:DG\.Tweening\.)?(?:DOTween|DOVirtual)\s*\n", expression)
        chain = builder and links or tween_root and len(links) > 1
        matcher = re.search(r"\b\w*Matcher\b[\s\S]*\.(AllOf|NoneOf|AnyOf)\s*\(", expression)
        return "{" in expression or expression.lstrip().startswith("[") or bool(chain or matcher)

    expression_heads = list(re.finditer(r"(?P<assignment>(?<![=!<>])=(?!=|>))|(?P<arrow>=>)|(?P<return>\breturn\b)", source))
    structural_breaks = set()

    def mark_internal_breaks(start, end):
        expression = source[start:end]
        first = start + len(expression) - len(expression.lstrip())
        last = end - len(expression) + len(expression.rstrip())
        structural_breaks.update(index for index in range(first, last) if source[index] == "\n")

    for match in expression_heads:
        end = expression_end(match.end())
        expression = source[match.end():end]
        if match["arrow"]:
            body_start = match.end() + len(expression) - len(expression.lstrip())
            structural_breaks.update(index for index in range(match.end(), body_start) if source[index] == "\n")
        if (match["arrow"] or match["return"]) and flat_boolean_predicate(expression) or flat_ternary(expression):
            mark_internal_breaks(match.end(), end)
    for opening, closing in pairs.items():
        top = top_level_expression(source[opening + 1:closing])
        if top is None:
            continue
        start = opening + 1
        for offset in [index for index, character in enumerate(top) if character == ","] + [len(top)]:
            end = opening + 1 + offset
            if flat_ternary(source[start:end]):
                mark_internal_breaks(start, end)
            start = end + 1
    layout = "".join(" " if index in structural_breaks else character for index, character in enumerate(source))

    def wrapped_after(text, position):
        rest = text[position + 1:]
        return "\n" in rest[:len(rest) - len(rest.lstrip())]

    def angle_masked(text):
        depth, result = 0, []
        for character in text:
            depth += character == "<"
            result.append(" " if depth and character == "," else character)
            depth -= character == ">" and depth > 0
        return "".join(result)

    for opening, closing in sorted(pairs.items()):
        prefix_start = source.rfind("\n", 0, len(source[:opening].rstrip())) + 1
        prefix = source[prefix_start:opening].strip()
        prefix = re.sub(r"^(?:\[[^\]]+\]\s*)+", "", prefix)
        declaration = re.match(r"(?:(?:public|private|protected|internal|static|override|abstract|virtual|async|sealed|partial|new|delegate)\s+)+[^=;{}]*$", prefix)
        local_declaration = re.fullmatch(r"\w[\w.<>,?\[\]]*\s+\w+(?:<[^>]+>)?", prefix) and prefix.split()[0] not in ("return", "await", "new", "throw", "yield", "else")
        if (declaration and not prefix.startswith("new ") or local_declaration) and "=>" not in prefix:
            declarations.append((opening, closing))
            parameters = source[opening + 1:closing]
            body = re.search(r"\{|;|=>", source[closing + 1:])
            has_body = bool(body) and body.group() != ";"
            if "\n" in parameters and has_body:
                top = top_level_expression(angle_masked(parameters)) or ""
                commas = [index for index, character in enumerate(top) if character == ","]
                if not wrapped_after(parameters, -1) or not all(wrapped_after(parameters, comma) for comma in commas):
                    report(prefix_start, closing, "сигнатура перенесена частично: в реализации пиши параметры одной строкой или каждый на своей строке, начиная с первого")
            elif has_body and parameters.strip():
                line_end = source.find("\n", closing)
                width = (len(source) if line_end < 0 else line_end) - prefix_start
                if width > GUIDE_WIDTH:
                    report(prefix_start, closing, f"сигнатура реализации в одну строку длиннее {GUIDE_WIDTH} символов ({width}): пиши её столбцом, "
                                                  f"перенос сразу после ( и каждый параметр на своей строке; допуск до {WRAP_WIDTH} — только для вызова, присваивания и условия")
            continue
        control = re.search(r"\b(if|while|for|foreach)\s*$", prefix)
        if "\n" not in source[prefix_start:closing]:
            continue
        if control:
            condition = source[opening + 1:closing]
            top = top_level_expression(condition) or condition
            endings = {line.rstrip()[-2:] for line in top.split("\n")[:-1]}
            if control[1] in ("for", "foreach") or "\n" in source[prefix_start:opening]:
                report(prefix_start, closing, "заголовок перенесён: for, foreach и начало условия до ( пиши одной строкой, длинный запрос вынеси в переменную")
            elif len(endings) != 1 or not endings <= {"&&", "||"} or re.search(r"(&&|\|\|)(?!\s*\n)", top.rstrip()):
                report(prefix_start, closing, "условие перенесено не по связкам: каждое законченное условие на своей строке, одинаковый && или || в конце строки")
            elif not source[closing + 1:].lstrip().startswith(("{", ";")):
                report(prefix_start, closing, "перенесённое условие требует тела в фигурных скобках")
            continue
        if "\n" not in layout[prefix_start:closing]:
            continue
        call_prefix = prefix.rstrip()
        generic = generic_start(call_prefix, len(call_prefix))
        if generic is not None:
            call_prefix = call_prefix[:generic].rstrip()
        invocation = re.search(r"([\w.?]+)\s*$", call_prefix)
        if not invocation or invocation[1] in ("catch", "using", "lock", "switch", "typeof", "nameof", "default", "return"):
            continue
        name = invocation[1].split(".")[-1]
        expression = source[opening:closing + 1]
        if name in ("AllOf", "NoneOf", "AnyOf") or structural(expression):
            continue
        arguments = layout[opening + 1:closing]
        top = top_level_expression(arguments) or ""
        commas = [index for index, character in enumerate(top) if character == ","]
        if "\n" in layout[prefix_start:opening] or wrapped_after(arguments, -1):
            report(prefix_start, closing, "аргументы вызова начинаются с новой строки: оставь на строке вызова аргументы, которые помещаются, и переноси только хвост")
        elif len(commas) >= 2 and all(wrapped_after(arguments, comma) for comma in commas):
            report(prefix_start, closing, "аргументы вызова разложены по одному на строку: заполняй строку и переноси компактный хвост")

    for match in expression_heads:
        if any(start < match.start() < end for start, end in declarations):
            continue
        end = expression_end(match.end())
        expression = source[match.end():end]
        call_breaks = {index for opening, closing in pairs.items() if match.end() <= opening and closing < end
                       for index in range(opening, closing) if source[index] == "\n"}
        outer = "".join(" " if index in call_breaks else layout[index] for index in range(match.end(), end))
        inspected = outer.strip() if match["arrow"] else outer.rstrip()
        if "\n" not in inspected or structural(expression):
            continue
        report(match.start(), end, "выражение перенесено между операндами: присваивание, return и выражение после => начинай на их строке, длинный вызов переноси хвостом аргументов")
    yield from (problem for _, _, problem in sorted(problems))


def inserted_in_list(lines, added):
    # CODE_STYLE.md, «Новые объявления дописывать в конец списка»: новая привязка в инсталлере дописывается в конец своего метода. Поля,
    # константы и matcher-ы хук не проверяет: там соседство по смыслу даёт ложные срабатывания.
    for number in sorted(added):
        if number < 2 or number >= len(lines) or number - 1 in added or number + 1 in added:
            continue
        if all(lines[index].strip().startswith("Container.Bind") for index in (number - 2, number - 1, number)):
            yield number, "привязка вставлена в середину списка: допиши её в конец метода"


def request_before_save(lines, added):
    # CODE_STYLE.md, порядок в системе: запрос на сохранение фиксирует действие самой системы и стоит сразу за ним;
    # запрос, который запускает следующее действие в другой системе (рестарт уровня, метла), идёт после сохранения.
    for index, line in enumerate(lines):
        if not re.search(r"\.isSave\w*Request = true;", line) or index < 2:
            continue
        previous = index - 2
        while previous >= 0 and not lines[previous].strip():
            previous -= 1
        if previous > 0 and lines[previous].strip() == "}":
            previous -= 1
        request = previous >= 0 and re.search(r"\.(is\w+Request = true;|Add\w+Request\()", lines[previous])
        if request and "Save" not in request.group(0) and added.intersection({index + 1, previous + 1}):
            yield index + 1, "запрос другой системе стоит перед сохранением: сохранение закрывает действие этой системы, запрос следующего шага — после него"


def block_body_end(lines, start):
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = start + 1
    while end < len(lines) and not (lines[end].strip() == "}" and len(lines[end]) - len(lines[end].lstrip()) == indent):
        end += 1
    return end


def single_return_getter(lines, added):
    # CODE_STYLE.md, «Форматирование»: свойство из одного выражения пишется через =>, даже если условие
    # переносится по строкам; get { return ...; } с единственным return не пишется.
    for index, line in enumerate(lines):
        if line.strip() != "get" or index + 1 >= len(lines) or lines[index + 1].strip() != "{":
            continue
        end = block_body_end(lines, index + 1)
        body = " ".join(text.strip() for text in lines[index + 2:end] if text.strip())
        if body.startswith("return ") and body.count(";") == 1 and added.intersection(range(index + 1, end + 2)):
            yield index + 1, "свойство из одного выражения: пиши через =>, условие можно перенести по строкам"


EXPRESSION_MEMBER = re.compile(r"\s*(?:\[[^\]]*\]\s*)*(?:public|private|protected|internal)\s")
EXPRESSION_ACCESSOR = re.compile(r"\s*(?:(?:public|private|protected|internal)\s+)+(?:get|set|init)\s*$")
DECLARATION_ASSIGNMENT = re.compile(r"(?<![=!<>])=(?![=>])")


def expression_body_line(lines, added):
    # CODE_STYLE.md, «Форматирование»: у expression-bodied свойства, метода и конструктора реализация всегда на
    # следующей строке после =>. Лямбды, ветви switch, get/set свойства и инициализаторы полей не проверяются.
    for number in sorted(added):
        if number > len(lines):
            continue
        head, arrow, body = lines[number - 1].partition("=>")
        if not arrow or not body.strip() or "{" in head or not EXPRESSION_MEMBER.match(head) or EXPRESSION_ACCESSOR.match(head):
            continue
        previous = None
        while previous != head:
            previous, head = head, re.sub(r"\([^()]*\)", "()", head)
        if not DECLARATION_ASSIGNMENT.search(head):
            yield number, "реализация справа от =>: у свойства, метода и конструктора пиши её на следующей строке"


def awake_method(lines, added):
    # CODE_STYLE.md, «Паттерны Unity»: Awake не пишем. Подписки — в Start, снятие — в OnDestroy; подготовку, которая
    # нужна до первого вызова сразу после создания, делает Initialize, который зовёт фабрика.
    for number in sorted(added):
        if number <= len(lines) and re.match(r"\s*(private|protected)?\s*(override\s+)?void Awake\(\)", lines[number - 1]):
            yield number, "Awake: подписки — в Start, подготовку до первого вызова делает Initialize из фабрики"


def serialized_property_order(lines, added):
    # CODE_STYLE.md, «Порядок членов класса»: блок [field: SerializeField] — первый в секции свойств, выше обычных
    # свойств, в том числе вычисляемых private.
    property_seen = False
    for index, line in enumerate(lines):
        text = line.strip()
        if text.startswith("[field: SerializeField]"):
            if property_seen and index + 1 in added:
                yield index + 1, "сериализуемое свойство ниже обычного: блок [field: SerializeField] идёт первым"
        elif re.match(r"(public|private|protected|internal)\s+(static\s+|override\s+|virtual\s+|abstract\s+)*[\w<>\[\],.?]+\s+[A-Z]\w*\s*(=>|\{\s*get)", text) and "(" not in text.split("=>")[0]:
            property_seen = True


def refresh_method_name(lines, added, path=""):
    # CODE_STYLE.md, «Типы»: Refresh в имени — только у ECS-системы, которая проталкивает состояние (Refresh…System);
    # метод view, окна или сервиса, который перерисовывает или принимает данные, называется Update….
    if path.endswith("System.cs") or "/Editor/" in path:
        return
    for number in sorted(added):
        if number <= len(lines) and re.search(r"\b(void|bool|int|float|string|Task)\s+Refresh\w*\(", lines[number - 1]):
            yield number, "метод с Refresh вне системы: называй его Update… по обновляемой части"


UPDATE_TOGGLE = re.compile(r"\bvoid\s+(Update\w*)\s*\(\s*(?:int\s+\w+\s*,\s*)?bool\s+\w+\s*\)")


def update_toggle_name(lines, added, path=""):
    # CODE_STYLE.md, «Типы»: переключение вида по bool — показ и скрытие. Update…(bool) прячет за аргументом, что увидит
    # игрок; пишется пара Show…/Hide… без параметра, а выбор между ними делает вызывающий.
    if "/Editor/" in path:
        return
    for number in sorted(added):
        match = UPDATE_TOGGLE.search(lines[number - 1]) if number <= len(lines) else None
        if match:
            yield number, f"{match[1]} переключает вид по bool: пиши пару Show…/Hide… без параметра, выбор между ними — у вызывающего"


CONDITION_THRESHOLD = re.compile(
    r"\bbool\s+(?P<flag>(?:Is|Has|Can)\w*Min(?=[A-Z])\w*)|^\s*(?P<member>(?:Is|Has|Can)\w*Min(?=[A-Z])\w*)\s*(?:=\s*-?\w+\s*)?,?\s*$")


def condition_threshold_name(lines, added, path=""):
    # CODE_STYLE.md, «Типы»: условие — флаг, свойство-вопрос, значение enum — называют ситуацией в игре, которую оно
    # проверяет. Min в имени — это порог из его формулы: у порога своё имя, а условие по нему не прочитать.
    for number in sorted(added):
        match = CONDITION_THRESHOLD.search(lines[number - 1]) if number <= len(lines) else None
        if match:
            yield number, (f"{match['flag'] or match['member']} — условие, названное порогом: назови ситуацию в игре, "
                           "которую оно проверяет, словами того, что видит игрок")


DURATION_FRACTION = re.compile(r"\b[A-Za-z_]\w*Duration\s*\*\s*\d*\.\d+f?\b|(?<![\w.])\d*\.\d+f?\s*\*\s*[A-Za-z_]\w*Duration\b")


def duration_fraction(lines, added, path=""):
    # ANIMATION_GUIDELINES.md, «Тайминг и движение»: у каждого шага программной анимации своё сериализованное поле.
    # Доля общего поля литералом (ShakeDuration * 0.25f) — зашитая настройка, которую не подобрать в Inspector.
    if "Assets/Code/" not in path or "/Plugins/" in path or "/Tests/" in path:
        return
    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        if number <= len(source) and DURATION_FRACTION.search(source[number - 1]):
            yield number, "доля длительности литералом: у шага анимации своё сериализованное поле"


TWEEN_TIMER = re.compile(r"\bDelayedCall\s*\(|\bSetDelay\s*\(|\bDOTween\s*\.\s*Sequence\s*\(|^\s*\.\s*Sequence\s*\(")
TWEEN_SERVICE = re.compile(r"\bclass\s+\w+\s*:[^{]*\bI\w*Tween(?:Service|Provider)\b")


def tween_timer(lines, added, path=""):
    # ANIMATION_GUIDELINES.md, «Тайминг и движение»: задержка — AppendInterval и OnComplete в цепочке IDoTweenService.
    # Таймер DOTween мимо сервиса живёт отдельно от цепочек объекта, и CleanUp владельца о нём не знает.
    if "Assets/Code/" not in path or "/Plugins/" in path or "/Tests/" in path or "/Editor/" in path:
        return
    source = blank_literals("\n".join(lines))
    if TWEEN_SERVICE.search(source):
        return
    source = source.split("\n")
    for number in sorted(added):
        if number <= len(source) and TWEEN_TIMER.search(source[number - 1]):
            yield number, "таймер DOTween мимо сервиса: задержка — AppendInterval и OnComplete в цепочке IDoTweenService.CreateSequence"


TWEEN_LIFETIME_CALL = re.compile(r"\.\s*(?:SetLink|DOComplete|DOKill)\s*\(")


def tween_lifetime_call(lines, added, path=""):
    # ANIMATION_GUIDELINES.md, «Тайминг и движение»: аниматор гасит прежнюю цепочку по полю на старте и в CleanUp.
    # SetLink, DOComplete и DOKill на объекте — вторая жизнь анимации мимо шаблона; в аниматорах проекта их нет.
    if "Assets/Code/" not in path or "/Plugins/" in path or "/Tests/" in path or "/Editor/" in path:
        return
    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        if number <= len(source) and TWEEN_LIFETIME_CALL.search(source[number - 1]):
            yield number, ("SetLink, DOComplete и DOKill мимо шаблона аниматора: прежнюю цепочку гасит "
                           "CreateSequence(ref _sequence) на старте и Kill(ref _sequence) в CleanUp")


TWEEN_MANUAL_UPDATE = re.compile(r"\.\s*ManualUpdate\s*\(|\bUpdateType\s*\.\s*Manual\b")


def tween_manual_update(lines, added, path=""):
    # ANIMATION_GUIDELINES.md, «Тайминг и движение»: твин идёт обычным ходом DOTween, как в аниматорах проекта.
    # Ручной ход заводит у вида свой Update с подсчётом кадра мимо шаблона; в проекте так не делают.
    if "Assets/Code/" not in path or "/Plugins/" in path or "/Tests/" in path or "/Editor/" in path:
        return
    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        if number <= len(source) and TWEEN_MANUAL_UPDATE.search(source[number - 1]):
            yield number, ("ручной ход твина (ManualUpdate, UpdateType.Manual) мимо шаблона аниматора: "
                           "твин идёт обычным ходом DOTween, как полоса уровня в LevelHUD")


VIEW_AUDIO_SOURCE = re.compile(r"\bSerializeField\b[^\]]*\].*\bAudioSource\b|^\s*public\s+AudioSource\s+\w+\s*;")


def view_audio_source(lines, added, path=""):
    # ARCHITECTURE_GUIDELINES.md, «Границы зависимостей»: звук живёт в аудиосервисе. Источник на префабе вида умирает вместе
    # с ним посреди звука, а выключатель звуков в настройках о таком источнике не знает.
    if "Assets/Code/" not in path or "/Plugins/" in path or "/Tests/" in path or "/Editor/" in path:
        return
    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        if number <= len(source) and VIEW_AUDIO_SOURCE.search(source[number - 1]):
            yield number, ("источник звука на префабе: звук включает и гасит аудиосервис "
                           "(PlayGlobalSound, StopGlobalSound), вид хранит только источник, который тот вернул")


WINDOW_FACTORY = re.compile(r"\bI(Dialogue|Screen|Window|Popup)Factory\b")


def window_factory_bypass(lines, added, path=""):
    # ARCHITECTURE_GUIDELINES.md, «Экраны и полноэкранные диалоги»: окно открывает общий сервис окон, фабрику зовёт только он.
    # Окно, созданное мимо сервиса, остаётся без очереди, затемнения, кнопки «Назад» и общего закрытия.
    if ("Assets/Code/" not in path or "/Infrastructure/" in path
            or "/Plugins/" in path or "/Tests/" in path or "/Editor/" in path):
        return
    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        factory = WINDOW_FACTORY.search(source[number - 1]) if number <= len(source) else None
        if factory and f"/{factory[1]}s/" not in path:
            yield number, (f"{factory[0]} мимо сервиса окон: любое окно, и маленькую плашку тоже, открывает общий сервис "
                           "(IDialogueService.Open), а мешающий фон или кнопку «Назад» настраивают у окна и сервиса")


WINDOW_TYPE_TEST = re.compile(r"\b(?:is|as)\s+(?:not\s+)?([A-Z]\w*(?:Dialogue|Window|Popup))\b"
                              r"|\btypeof\(\s*([A-Z]\w*(?:Dialogue|Window|Popup))\s*\)")


def window_type_in_infrastructure(lines, added, path=""):
    # ARCHITECTURE_GUIDELINES.md, «Экраны и полноэкранные диалоги»: общий код закрывает любое окно одной строкой.
    # Случай под одно окно дописывают для каждого следующего; конец режима замечает система, которая его ведёт.
    if "Assets/Code/Infrastructure/" not in path:
        return
    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        window = WINDOW_TYPE_TEST.search(source[number - 1]) if number <= len(source) else None
        if window:
            yield number, (f"общий код узнаёт окно {window[1] or window[2]} по типу: закрывай любое окно одной строкой, а режим, "
                           "который кончается вместе с окном, снимает его система, когда окна нет в очереди (IsDialogueTypeQueued)")


WINDOW_CLOSE = re.compile(r"[dD]ialogueService\s*\.\s*Close\s*\(\s*(?P<window>[\w.]+)")
OPEN_WINDOW_CLOSE = re.compile(r"\bOpenDialogue\s*\.\s*(?:Close|Hide)\s*\(")
SERVICE_WINDOW = re.compile(r"\bOpenDialogue\s+is\s+\w+\s+(\w+)|\b(\w+)\s*=\s*[\w.]*\b(?:OpenDialogue\s*(?:as\s+\w+\s*)?;|GetQueuedDialogue\s*<)")


def foreign_window_close(lines, added, path=""):
    # ARCHITECTURE_GUIDELINES.md, «Экраны и полноэкранные диалоги»: окно закрывает себя само, по своей кнопке или по событию
    # UI-сервиса. Окно, взятое из сервиса окон, закрывают только «Назад» и сам сервис; своё, которое класс открыл, закрывать можно.
    if "Assets/Code/" not in path or any(part in path for part in ("/Tests/", "/Dialogues/Service/", "/BackButton/")):
        return
    source = blank_literals("\n".join(lines)).split("\n")
    taken = {name for match in SERVICE_WINDOW.finditer("\n".join(source)) for name in match.groups() if name}
    for number in sorted(added):
        line = source[number - 1] if number <= len(source) else ""
        close = WINDOW_CLOSE.search(line)
        if OPEN_WINDOW_CLOSE.search(line) or close and (close["window"].endswith("OpenDialogue") or close["window"] in taken):
            yield number, ("чужое окно закрыто снаружи: окно закрывает себя само по событию UI-сервиса "
                           "(образец — PurchaseHeartsDialogue и HeartsPurchased), здесь только сообщи о событии")


FLOW_WINDOW = re.compile(r"(?:<\s*|\bis\s+)(?P<window>[A-Z]\w*(?:Dialogue|Window|Popup))\b")
FLOW_ENTER = re.compile(r"\b_?\w*[fF]lowStateMachine\s*\.\s*Enter\s*<")


def flow_window_in_system(lines, added, path=""):
    # STATE_FLOW_AND_ASYNC.md, «Линейный поток состояний»: окно сценария открывает и ждёт state машины потока, отдельным
    # шагом. Система, которая сама открывает или ищет окно и сама входит в машину, делит один сценарий между двумя местами.
    if "/Systems/" not in path or "/Tests/" in path:
        return
    source = blank_literals("\n".join(lines)).split("\n")
    windows = {number: match for number, line in enumerate(source, 1) if (match := FLOW_WINDOW.search(line))}
    entries = {number for number, line in enumerate(source, 1) if FLOW_ENTER.search(line)}
    if entries and added & (entries | windows.keys()):
        for number, window in windows.items():
            yield number, (f"система входит в машину потока и сама работает с окном {window['window']}: окно — первый шаг потока, "
                           "открой его в отдельном state, по Closed переходи в следующий, а система пусть входит в этот state")


CANCELLATION_SOURCE = re.compile(r"\bCancellationTokenSource\??\s+(?P<name>\w+)\s*(?=[=;,)])")


def cancellation_source_name(lines, added, path=""):
    # CODE_STYLE.md, «Поля и свойства»: источник отмены называют cts, поле — _cts, уточнение стоит перед ним: _animationCts.
    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        declared = CANCELLATION_SOURCE.search(source[number - 1]) if number <= len(source) else None
        if declared and not re.fullmatch(r"_?cts|_?[a-z]\w*Cts", declared["name"]):
            yield number, f"источник отмены назван {declared['name']}: по нему не видно, что лежит в поле, назови cts, поле — _cts"


PLAYING_BEHAVIOUR = re.compile(r"\bclass\s+(?P<name>\w+)\s*:\s*MonoBehaviour\b")
PUBLIC_METHOD = re.compile(r"^\s*public\s+(?:(?:static|async|virtual|override)\s+)*[\w.]+(?:<[^()=]*>)?(?:\[\])?\??\s+(?P<name>\w+)\s*(?:<[^()=]*>)?\s*\(")
PLAYING_METHOD = re.compile(r"Play\w*|Stop\w*|Construct|Initialize|CleanUp|(?:Is|Has|Can)[A-Z]\w*")


def playing_behaviour_name(lines, added, path=""):
    # CODE_STYLE.md, «Типы»: роль класса стоит последним словом его имени. MonoBehaviour, у которого наружу только Play…
    # с Initialize/CleanUp, остановкой и вопросами, — аниматор: <Что анимирует>Animator, а не имя движения, которое он показывает.
    if "Assets/Code/" not in path or "/Tests/" in path:
        return
    source = blank_literals("\n".join(lines)).split("\n")
    declared = next(((number, match["name"]) for number, line in enumerate(source, 1) if (match := PLAYING_BEHAVIOUR.search(line))), None)
    if not declared or declared[0] not in added or declared[1].endswith("Animator"):
        return
    if any(re.match(r"\s*public\s+event\b", line) for line in source):
        return
    methods = [match["name"] for line in source if (match := PUBLIC_METHOD.match(line))]
    if any(name.startswith("Play") for name in methods) and all(PLAYING_METHOD.fullmatch(name) for name in methods):
        yield declared[0], (f"класс {declared[1]} наружу только играет анимацию (Play…): по роли это аниматор, "
                            "назови его <Что анимирует>Animator, а слово о движении оставь методам и параметрам")


CURTAIN_PLUGIN_COMPONENT = re.compile(r"\bclass\s+\w+\s*:\s*MonoBehaviour\b")


def curtain_plugin_component(lines, added, path=""):
    # INTRO_CURTAIN.md, «Граница проекта и плагина»: Runtime плагина шторки — фасад и мост к нативу.
    # Компонент плагина на префабе проекта привязывает его анимацию к плагину; плагин читает префаб при выгрузке.
    if "/Plugins/CurtainForge/Runtime/" not in path:
        return
    for number in sorted(added):
        if number <= len(lines) and CURTAIN_PLUGIN_COMPONENT.search(lines[number - 1]):
            yield number, ("компонент в Runtime плагина шторки: на префабе проекта только компоненты Unity, "
                           "то, что идёт за загрузкой, задаёт клип аниматора, плагин читает его при выгрузке")


CURTAIN_PLUGIN_ASSET_PATH = re.compile(r'"Assets/(?!Plugins/CurtainForge/)')


def curtain_plugin_asset_path(lines, added, path=""):
    # INTRO_CURTAIN.md, «Граница проекта и плагина»: ассеты проекта плагин шторки знает только через CurtainDefinition.
    # Путь к ним в коде плагина в следующем проекте ищет файлы прежней игры.
    if "/Plugins/CurtainForge/" not in path:
        return
    for number in sorted(added):
        if number <= len(lines) and CURTAIN_PLUGIN_ASSET_PATH.search(lines[number - 1]):
            yield number, ("путь к ассету проекта в коде плагина шторки: префаб, шрифт, звук и спрайты "
                           "указывают в ассете настроек CurtainDefinition")


TWEEN_INSERT_CALLBACK = re.compile(r"^[ \t]*\.\s*InsertCallback\s*\(")


def tween_insert_callback(lines, added, path=""):
    # ANIMATION_GUIDELINES.md, «Тайминг и движение»: событие стоит в цепочке там, где наступает, — AppendCallback на границе шагов.
    # InsertCallback по посчитанному времени среди шагов пересчитывает момент отдельно от них; остаётся для цепочки из одних событий.
    if "Assets/Code/" not in path or "/Plugins/" in path or "/Tests/" in path or "/Editor/" in path:
        return
    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        if number <= len(source) and TWEEN_INSERT_CALLBACK.search(source[number - 1]):
            yield number, ("InsertCallback в цепочке шагов: событие — AppendCallback на границе шагов, "
                           "момент внутри шага — раздели шаг на два по этому моменту")


SYSTEM_COLLECTION_FIELD = re.compile(
    r"^\s*(?:private|protected|internal|public)\s+(?:static\s+)?(?:readonly\s+)?"
    r"(?:Dictionary|HashSet|SortedDictionary|SortedSet|SortedList)\s*<[^;()]*>\s+_\w+\s*(?:=|;)")


def system_collection_field(lines, added, path=""):
    # OPTIONAL_ENTITAS.md, «Системы»: поле-коллекция системы — только буфер GetEntities или отсортированная копия выборки.
    # Словарь и множество в поле — производный индекс или память между кадрами, которые разъезжаются с компонентами.
    if "Assets/Code/" not in path or "/Systems/" not in path or "/Plugins/" in path or "/Tests/" in path:
        return
    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        if number <= len(source) and SYSTEM_COLLECTION_FIELD.search(source[number - 1]):
            yield number, ("словарь или множество в поле системы: ответ берётся из компонентов сущностей, "
                           "поле-коллекция — только буфер GetEntities или отсортированная копия выборки")


SWITCH_ARM_TUPLE = re.compile(r"=>\s*\([^;]*\)\s*,?\s*$")
EMPTY_VALUE = re.compile(r"\bnull\b|\bstring\.Empty\b")
EMPTY_LITERAL = re.compile(r'(?<![@$"\\])""(?!")')


def switch_arm_empty(lines, added, path=""):
    # CODE_STYLE.md, «Методы»: отсутствие у варианта своей части не передают пустым значением в данных выбора.
    # Часть, которая есть только у некоторых вариантов, лежит в префабе и включается по самому варианту.
    if "Assets/Code/" not in path or "/Plugins/" in path or "/Tests/" in path or "/Editor/" in path:
        return
    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        if number > len(source) or not SWITCH_ARM_TUPLE.search(source[number - 1]):
            continue
        arm = source[number - 1].index("=>")
        if EMPTY_VALUE.search(source[number - 1][arm:]) or EMPTY_LITERAL.search(lines[number - 1][arm:]):
            yield number, ("пустое значение в данных варианта: часть, которой нет у других вариантов, лежит в префабе "
                           "и включается по самому варианту, а не по null или пустой строке")


TWEEN_CALLBACK = re.compile(r"^[ \t]*\.\s*AppendCallback\s*\(", re.M)
TWEEN_ON_COMPLETE = re.compile(r"\.\s*OnComplete\s*\(")


def chain_statement(text, position):
    # Начало инструкции цепочки: ближайшие ; { } на её уровне; блоки лямбд внутри цепочки пропускаются.
    parens = braces = 0
    index = position - 1
    while index >= 0:
        char = text[index]
        parens += {")": 1, "(": -1}.get(char, 0)
        if char == "}":
            braces += 1
        elif char == "{" and braces:
            braces -= 1
        elif char in "{;" and not parens and not braces:
            break
        index -= 1
    return text[index + 1:position]


def tween_final_callback(lines, added, path=""):
    # ANIMATION_GUIDELINES.md, «Тайминг и движение»: действие, которым цепочка кончается, — OnComplete.
    # Последний AppendCallback делит одно завершение на два места; цепочку, которую метод возвращает для продолжения, не трогаем.
    if "Assets/Code/" not in path or "/Plugins/" in path or "/Tests/" in path or "/Editor/" in path:
        return
    source = blank_literals("\n".join(lines))
    for match in TWEEN_CALLBACK.finditer(source):
        number = source.count("\n", 0, match.start()) + 1
        if number not in added:
            continue
        rest = source[closing(source, match.end() - 1) + 1:].lstrip()
        if not rest.startswith(";") and not TWEEN_ON_COMPLETE.match(rest):
            continue
        if not re.match(r"\s*return\b", chain_statement(source, match.start())):
            yield number, "последний AppendCallback цепочки: действие в конце — OnComplete, AppendCallback — для шага, после которого цепочка продолжается"


INDEXED_CALL = re.compile(r"\w\[[^\[\]\n]*\b[a-z_]\w*\s*\.\s*\w[^\[\]\n]*\]\s*\.\s*[A-Za-z_]\w*\s*\(")


def indexed_element_call(lines, added, path=""):
    # CODE_STYLE.md, «Методы»: элемент, на котором вызывается метод, при индексе из другого объекта — локальная переменная.
    # board.BoardSlots[slot.SlotIndex].ShowMergeFrame() заставляет разбирать коллекцию, индекс и действие одной строкой.
    if "Assets/Code/" not in path or "/Plugins/" in path:
        return
    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        if number <= len(source) and INDEXED_CALL.search(source[number - 1]):
            yield number, "метод на элементе по индексу из другого объекта: возьми элемент в локальную переменную, затем вызови метод"


def emit_method_name(lines, added, path=""):
    # OPTIONAL_ENTITAS.md, «Канон именования»: Emit — глагол только в имени системы. Метод, который создаёт сущность,
    # называется Create<Компонент> по компоненту, который она получает.
    if "Assets/Code/" not in path or "/Plugins/" in path:
        return
    for number in sorted(added):
        if number <= len(lines) and re.match(r"\s*(?:(?:private|public|protected|internal|static)\s+)+[\w<>\[\],.?]+\s+Emit[A-Z]\w*(?<!System)\s*\(", lines[number - 1]):
            yield number, "метод Emit…: Emit — только в имени системы, метод называй Create<Компонент> по создаваемой сущности"


ENTITY_CHAIN = re.compile(r"\s*(?:Create\w*Entity\.Empty|[\w.]*\bCreateEntity)\(\)")
CHAIN_COMPONENT = re.compile(r"\.(?:Add|Replace)(?P<added>[A-Z]\w*)\s*\(|\.is(?P<flag>[A-Z]\w*)\s*=\s*true\b")


def entity_creation_name(lines, added, path=""):
    # OPTIONAL_ENTITAS.md, «Канон именования»: метод, который только создаёт сущность, называется Create и полным именем
    # компонента, по которому её найдёт система: Request или Action, иначе маркер вида; если может не создать — TryCreate.
    # Обработчики On… названы своим входом, методы Emit… ловит emit_method_name.
    if "Assets/Code/" not in path or any(part in f"/{path}" for part in CODE_EXCLUDES):
        return
    for method in method_spans(blank_literals("\n".join(lines))):
        name, result = method["name"], method["type"]
        if (result not in ("void", "bool") or {"public", "protected", "internal", "override"} & set(method["modifiers"])
                or re.match(r"(?:On|Emit)[A-Z]", name) or not added.intersection(range(method["declaration"], method["closing"] + 1))):
            continue
        body = re.sub(r"\bif\s*\([^()]*\)|\breturn\s+(?:true|false)\b", ";", method["body"]) if result == "bool" else method["body"]
        statements = [statement for statement in re.sub(r"[{}]", ";", body).split(";") if statement.strip()]
        if len(statements) != 1 or not ENTITY_CHAIN.match(statements[0]):
            continue
        matches = list(CHAIN_COMPONENT.finditer(statements[0]))
        components = [match["added"] or match["flag"] for match in matches]
        flags = [match["flag"] for match in matches if match["flag"]]
        kinds = [component for component in components if component.endswith(("Request", "Action"))] or flags or components
        expected = [("TryCreate" if result == "bool" else "Create") + kind for kind in dict.fromkeys(kinds)]
        if expected and name not in expected:
            yield method["declaration"], f"{name} только создаёт сущность: называй его по её компоненту — {' или '.join(expected)}"


PURCHASE_SYNONYMS = {"buy": "Purchase", "bought": "Purchased"}
DECLARED_NAME = re.compile(
    r"(?<![\w.])(?!(?:return|new|await|throw|case|goto|else|in|is|as|out|ref|params|this|using|yield|when|where|from|select|let|"
    r"public|private|protected|internal|static|readonly|const|override|virtual|abstract|sealed|partial|async|event|extern|volatile)\b)"
    r"[A-Za-z_][\w.]*(?:<[^<>;]*>)?(?:\[\])*\??\s+(?P<name>@?_?[A-Za-z]\w*)\s*(?==>|[=;,){:(<]|\bin\b)")


def purchase_word(lines, added, path=""):
    # CODE_STYLE.md, «Поля и свойства»: одно понятие — одно слово. Покупка называется Purchase и за деньги, и за гемы,
    # поэтому Buy и Bought в новых объявлениях не используются: поиск по одному слову находит все покупки.
    if "Assets/Code/" not in path or "/Plugins/" in path:
        return

    source = blank_literals("\n".join(lines)).split("\n")
    for number in sorted(added):
        if number > len(source):
            continue

        line = source[number - 1]
        names = [match.group("name") for match in DECLARED_NAME.finditer(line)] + [name for _, name in TYPE_DECLARATION.findall(line)]
        for name in dict.fromkeys(names):
            words = {word.lower() for word in NAME_WORDS.findall(name.lstrip("_@"))}
            for word, canonical in PURCHASE_SYNONYMS.items():
                if word in words:
                    yield number, f"имя {name}: покупка называется {canonical}, слово {word.capitalize()} не используем — одно понятие, одно слово"


def unity_time(lines, added, path=""):
    # ARCHITECTURE_GUIDELINES.md, «Границы зависимостей»: время игры берётся у ITimeProvider, а не у UnityEngine.Time.
    if "/Common/Time/" in path or "/Editor/" in path or "/Tests/" in path:
        return
    for number in sorted(added):
        if number <= len(lines) and re.search(r"(?:(?<![\w.])|UnityEngine\.)Time\.(time|deltaTime|unscaledDeltaTime|unscaledTime|realtimeSinceStartup|timeSinceLevelLoad|fixedDeltaTime|timeScale|frameCount)\b", lines[number - 1]):
            yield number, "UnityEngine.Time напрямую: время бери у ITimeProvider"


def self_update(lines, added, path=""):
    # ARCHITECTURE_GUIDELINES.md, «Порядок выполнения»: объект игры не подписывает себя на кадр своим Update.
    # Покадровую работу вида зовёт владелец: Refresh-система каждый кадр передаёт состояние через UI-сервис.
    if "/Gameplay/" not in path and "/Meta/" not in path:
        return
    for number in sorted(added):
        if number <= len(lines) and re.match(r"\s*(private|protected)?\s*void (Update|LateUpdate|FixedUpdate)\(\)", lines[number - 1]):
            yield number, "свой Update у объекта: кадр ему передаёт владелец (Refresh-система через UI-сервис)"


def animator_lifecycle(lines, added, path=""):
    # ARCHITECTURE_GUIDELINES.md, «Границы зависимостей»: у <Owner>Animator нет своих Unity-колбэков; Initialize и
    # CleanUp ему зовёт владелец из своих Start/OnDestroy или фабрика.
    if not any(re.search(r"\bclass \w+Animator\s*:\s*MonoBehaviour\b", line) for line in lines):
        return
    for number in sorted(added):
        if number <= len(lines) and re.match(r"\s*(private|protected)?\s*void (Awake|OnEnable|Start|Update|LateUpdate|OnDisable|OnDestroy)\(\)", lines[number - 1]):
            yield number, "Unity-колбэк у аниматора: Initialize/CleanUp ему зовёт владелец"


def dialogue_lifecycle(lines, added):
    # CODE_STYLE.md, «Паттерны Unity»: наследник окна не заводит второй lifecycle поверх базы, включая OnUpdate.
    source = "\n".join(lines)
    owner = re.search(r"^\s*(?:(?:public|internal|abstract|sealed|partial)\s+)*class\s+\w+\s*:\s*(?:\w+\.)*(DialogueBase|ScreenBase|BaseWindow)\b", source, re.M)
    if not owner:
        return
    for number in sorted(added):
        if number > len(lines):
            continue
        callback = re.match(r"\s*(?:(?:public|private|protected|internal|override|virtual|sealed|new|async|static)\s+)*(?:void|(?:System\.Collections\.)?IEnumerator)\s+(Awake|OnEnable|Start|Update|LateUpdate|FixedUpdate|OnDisable|OnDestroy|OnUpdate)\s*\(\s*\)", lines[number - 1])
        if callback:
            yield number, f"{callback.group(1)} у наследника {owner.group(1)}: используй штатные Initialize/SubscribeUpdates/CleanUp базы; собственный покадровый сценарий во view не добавляй"


def mono_lifecycle_order(lines, added):
    # CODE_STYLE.md: Construct и разовый Set создателя, колбэки Unity, Initialize/SubscribeUpdates, публичные методы, очистка,
    # остальные методы; место задаёт роль, не видимость. Объявленные классом protected virtual/abstract — блок контракта базы.
    owner = next(((number, match) for number, line in enumerate(lines, 1) if (match := re.match(
        r"^([ \t]*)(?:(?:public|internal|abstract|sealed|partial)\s+)*class\s+(\w+)\s*:\s*(?:UnityEngine\.)?MonoBehaviour\b", line))), None)
    if owner is None:
        return

    owner_line, declaration = owner
    indent = len(declaration.group(1)) + 4
    lifecycle = {"Construct": 0, "Initialize": 2, "SubscribeUpdates": 3, "CleanUp": 5, "Dispose": 5, "Unsubscribe": 5}
    methods = []
    for number, line in enumerate(lines[owner_line:], owner_line + 1):
        if line.rstrip() == declaration.group(1) + "}":
            break
        if len(line) - len(line.lstrip()) != indent:
            continue
        text = re.sub(r"^\s*(?:\[[^\]]+\]\s*)+", "", line)
        method = re.match(r"\s*(?:(?:public|protected|internal|private|static|virtual|abstract|override|sealed|async)\s+)*[\w.<>,?\[\]]+\s+(?P<interface>(?:\w+\.)*)(?P<name>\w+)(?:<[^>()]*>)?\s*\(", text)
        if not method:
            continue
        name = method.group("name")
        if name == declaration.group(2):
            continue
        modifiers = text[:method.start("interface")].split()
        callback = re.match(r"\s*(?:(?:public|protected|internal|private|virtual|override|sealed|async)\s+)*(?:void|(?:System\.Collections\.)?IEnumerator)\s+"
                            r"(?:(?:Awake|OnEnable|Start|FixedUpdate|Update|LateUpdate|OnDisable|OnDestroy|Reset|OnValidate|OnTransformParentChanged|OnTransformChildrenChanged|OnRectTransformDimensionsChange|OnApplicationQuit)\s*\(\s*\)"
                            r"|(?:OnApplicationFocus|OnApplicationPause)\s*\(\s*bool\s+\w+\s*\))", text)
        if callback:
            methods.append((number, name, 1))
        elif "protected" in modifiers and {"virtual", "abstract"} & set(modifiers):
            continue
        elif name in lifecycle and "static" not in modifiers:
            methods.append((number, name, lifecycle[name]))
        elif re.match(r"Set[A-Z]", name) and "public" in modifiers and "static" not in modifiers and all(order <= 0.5 for _, _, order in methods):
            methods.append((number, name, 0.5))
        elif not re.match(r"On[A-Z]", name):
            methods.append((number, name, 4 if "public" in modifiers or method.group("interface") else 6))

    for index, (number, name, order) in enumerate(methods):
        for prior_number, prior_name, prior_order in methods[:index]:
            if prior_order > order and {prior_order, order} != {4, 6} and (number in added or prior_number in added):
                yield number, f"порядок MonoBehaviour: {name} ставь перед {prior_name} (Construct и разовый Set создателя → колбэки Unity → Initialize/SubscribeUpdates → публичные методы → CleanUp → остальные методы)"
                break


OVERRIDE_HEAD = re.compile(r"[ \t]*(?:\[[^\]]*\][ \t]*)*(?:(?:public|protected|internal|private|sealed|async)[ \t]+)*override[ \t]+"
                           r"(?:(?:sealed|async)[ \t]+)*[\w.<>,?\[\] ]+?[ \t]+(?P<name>\w+)[ \t]*(?:<[^>()]*>)?[ \t]*\(")


def without_return_guards(text):
    while text.startswith("if ("):
        depth = 0
        for end, symbol in enumerate(text):
            depth += {"(": 1, ")": -1}.get(symbol, 0)
            if symbol == ")" and depth == 0:
                break
        guard = re.match(r"\)\s*(?:\{ return\b[^;{}]*; \}|return\b[^;{}]*;)\s*", text[end:])
        if not guard:
            break
        text = text[end + guard.end():]
    return text


def override_base_first(lines, added):
    # CODE_STYLE.md: в override вызов базы стоит первой строкой, выше — только проверка, которая отменяет действие
    # вместе с базой. Вызов внутри ветки или callback — выбор между своим и базовым действием, его не трогаем.
    for index, line in enumerate(lines):
        method = OVERRIDE_HEAD.match(line)
        if not method:
            continue
        indent = len(line) - len(line.lstrip())
        opening = next((number for number in range(index + 1, len(lines)) if lines[number][:indent + 1].strip()), None)
        if opening is None or lines[opening].strip() != "{":
            continue
        base_call = re.compile(rf"(?:return |(?:[\w.<>,?\[\]]+ )?\w+ = )?(?:await )?base\.{method['name']}\b")
        before = []
        for number in range(opening + 1, block_body_end(lines, opening)):
            statement = lines[number].strip()
            if not statement or statement.startswith("//"):
                continue
            if len(lines[number]) - len(lines[number].lstrip()) == indent + 4 and base_call.match(statement):
                if without_return_guards(" ".join(before)) and added.intersection(range(index + 1, number + 2)):
                    yield number + 1, (f"base.{method['name']} вызывай первой строкой: выше может стоять только проверка, "
                                       "которая отменяет действие вместе с базой")
                break
            before.append(statement)


def dialogue_lifecycle_order(lines, added):
    # CODE_STYLE.md: разовый Set создателя идёт за Construct, Initialize/SubscribeUpdates открывают API окна, CleanUp закрывает
    # его. Объявленные классом protected virtual/abstract — блок контракта базы.
    owner = next((match for line in lines if (match := re.match(
        r"^([ \t]*)(?:(?:public|internal|abstract|sealed|partial)\s+)*class\s+\w+\s*:\s*(?:\w+\.)*(DialogueBase|ScreenBase|BaseWindow)\b", line))), None)
    if not owner:
        return
    dialogue = owner.group(2) == "DialogueBase"
    indent = len(owner.group(1)) + 4
    lifecycle_order = {"Initialize": 1, "SubscribeUpdates": 2, "CleanUp": 5, "Dispose": 5, "Unsubscribe": 5}
    methods = []
    for number, line in enumerate(lines, 1):
        if len(line) - len(line.lstrip()) != indent:
            continue
        text = re.sub(r"^\s*(?:\[[^\]]+\]\s*)+", "", line)
        method = re.match(r"\s*(?:(?:public|protected|internal|private|static|virtual|abstract|override|sealed|async)\s+)*[\w.<>,?\[\]]+\s+(?P<interface>(?:\w+\.)*)(?P<name>\w+)(?:<[^>()]*>)?\s*\(", text)
        if not method:
            continue
        name = method.group("name")
        modifiers = text[:method.start("interface")].split()
        public = "public" in modifiers
        overriding = "override" in modifiers
        if overriding and name not in lifecycle_order and (not dialogue or not public or name.startswith("On")):
            continue
        if "protected" in modifiers and {"virtual", "abstract"} & set(modifiers):
            continue
        role = "interface" if method.group("interface") else "public" if public else "method"
        if name in lifecycle_order and "static" not in modifiers:
            role = "lifecycle"
        elif name == "Construct":
            role = "construct"
        elif public and "static" not in modifiers and re.match(r"Set[A-Z]", name) and all(previous in ("construct", "setup") for _, _, previous in methods):
            role = "setup"

        methods.append((number, name, role))

    lifecycle = [(number, name) for number, name, role in methods if role == "lifecycle"]
    if not lifecycle:
        return

    ranks = {"construct": 0, "setup": 0.5, "interface": 3, "public": 4, "method": 6}
    unordered = set() if dialogue else {3, 4, 6}
    ordered = []
    for number, name, role in methods:
        rank = lifecycle_order[name] if role == "lifecycle" else ranks[role]
        if any(previous_rank > rank and not {previous_rank, rank} <= unordered and added.intersection({previous, number}) for previous, previous_rank in ordered):
            yield number, f"{name} нарушает порядок диалога: Construct и разовый Set создателя, Initialize/SubscribeUpdates, интерфейсы и публичные методы, CleanUp, остальные методы"
        ordered.append((number, rank))


def condition_operands(condition):
    depth, current, operands, index = 0, "", [], 0
    while index < len(condition):
        char = condition[index]
        depth += (char == "(") - (char == ")")
        if depth == 0 and condition[index:index + 2] in ("&&", "||"):
            operands.append(current.strip())
            current, index = "", index + 2
            continue
        current += char
        index += 1
    return operands + [current.strip()]


MEMBER_OPERAND = re.compile(r"^!?(_\w+|[A-Z]\w*)(\.\w+(\(\))?)*(\s*(==|!=|<=|>=|<|>)\s*(null|true|false|\d+(\.\d+)?f?|_\w+(\.\w+)*|[A-Z]\w*(\.\w+)*))?$")


THRESHOLD_OPERAND = re.compile(r"\s(?:<=|>=|<|>)\s_\w*[cC]onfig\w*\.|_\w*[cC]onfig\w*\..*\s(?:<=|>=|<|>)\s")


def inline_member_condition(lines, added):
    # CODE_STYLE.md, «Поля и свойства»: условие из двух и больше проверок, собранное только из полей, свойств и
    # сервисов класса, выносится в приватное свойство-вопрос, а составное условие с порогом из конфига — в метод-вопрос
    # или локальную переменную; в строке остаются условия на локальных и параметрах, которые читаются одним взглядом.
    declared = {match.group(1) for match in (re.match(r"\s*(?:\[.*\]\s*)*(?:public|private|protected|internal)\b[^(=]*?\b(\w+)\s*(?:\{|=>|=|;|$)", line) for line in lines) if match}
    for index, line in enumerate(lines):
        match = re.match(r"\s*(?:else )?if \((.*)$", line)
        if not match:
            continue
        condition, end = match.group(1), index
        while condition.count("(") + 1 > condition.count(")") and end + 1 < len(lines):
            end += 1
            condition += " " + lines[end].strip()
        operands = condition_operands(condition[:condition.rfind(")")])
        if len(operands) < 2 or not added.intersection(range(index + 1, end + 2)):
            continue
        roots = [re.match(r"!?(\w+)", operand).group(1) for operand in operands if MEMBER_OPERAND.match(operand)]
        if len(roots) == len(operands) and all(root.startswith("_") or root in declared for root in roots):
            yield index + 1, "условие из полей и свойств класса: вынеси в приватное свойство-вопрос (CanShowDialogue, CanDeal)"
        elif any(THRESHOLD_OPERAND.search(operand) for operand in operands):
            yield index + 1, "составное условие с порогом из конфига не читается одним взглядом: назови его целиком — приватный метод-вопрос (IsHintShown) или локальная переменная"


GUARD_HEAD = re.compile(r"^(?P<indent>[ \t]*)if \((?P<condition>.*)\)[ \t]*$")
GUARD_EXIT = re.compile(r"^[ \t]*(?:continue|break|return|throw)\b[^;]*;[ \t]*$")


def and_operands(condition):
    top = top_level_expression(condition)
    return set(condition_operands(condition)) if top and "&&" in top and "||" not in top else set()


def split_guard(lines, added):
    # CODE_STYLE.md, «Методы»: подряд идущие guard-ы с одним выходом по умолчанию объединяют в один if. Без исключений ловится
    # пара, где оба условия требуют один и тот же операнд &&: это одна проверка A && (X || Y), разрезанная на две.
    text = blank_literals("\n".join(lines)).split("\n")
    guards = [(index, head["indent"], and_operands(head["condition"]), lines[index + 1].strip())
              for index in range(len(text) - 1)
              if (head := GUARD_HEAD.match(text[index])) and GUARD_EXIT.match(text[index + 1])]
    for (first, indent, operands, exit), (second, next_indent, next_operands, next_exit) in zip(guards, guards[1:]):
        shared = sorted(operands & next_operands)
        if (not shared or indent != next_indent or exit != next_exit or any(line.strip() for line in text[first + 2:second])
                or not added.intersection(range(first + 1, second + 3))):
            continue
        yield second + 1, (f"guard с тем же выходом «{exit}» снова требует {shared[0]}: объедини с предыдущим в один if — "
                           f"{shared[0]} && (… || …)")


PROCESS_MARKER = re.compile(r"(ing|Processing)$")
CODE_EXCLUDES = ("/Generated/", "/Tests/", "/Plugins/")


def closing(text, start):
    depth = 0
    for index in range(start, len(text)):
        depth += {"(": 1, ")": -1}.get(text[index], 0)
        if depth == 0:
            return index
    return len(text)


def matcher_clauses(text, matcher):
    for match in re.finditer(rf"\.{matcher}\(", text):
        close = closing(text, match.end() - 1)
        yield text.count("\n", 0, match.start()) + 1, text.count("\n", 0, close) + 1, re.findall(r"\w+Matcher\.(\w+)", text[match.start():close + 1])


def anyof_matcher(lines, added, path):
    if any(part in f"/{path}" for part in CODE_EXCLUDES):
        return
    for start, end, _ in matcher_clauses("\n".join(lines), "AnyOf"):
        if added.intersection(range(start, end + 1)):
            yield start, "AnyOf в ручной ECS-выборке: используй матчер компонента, AllOf или NoneOf; альтернативы проверяй у владельца"


def noneof_clauses(text):
    return matcher_clauses(text, "NoneOf")


def code_feature(path):
    folder = os.path.dirname(path)
    return os.path.dirname(folder) if os.path.basename(folder) in ("Systems", "Factory", "Extensions") else folder


def noneof_problems(code, changed):
    # OPTIONAL_ENTITAS.md, «Системы»: NoneOf — по флагу «уже сделано», который ставит сама исключающая фича,
    # по идущему процессу (…ing, …Processing) или у близнецов одного модуля: одна система берёт AllOf(X), другая
    # NoneOf(X), а X — вид сущности, его нигде не снимают. Снятие (= false, Remove) фичу владельцем флага не делает:
    # LevelStartRequired снимает Level, а ставит LevelVictory. Компонент с данными (LevelAttempt) — состояние сущности,
    # его меняют и другие фичи: решение «уже есть» — проверкой в теле. Флаг, который исключают в фиче, где его
    # не ставят и где нет близнеца, — фильтр «кто в выборке» (выход из игры): положительным <Субъект>Active в AllOf.
    # View ставит фабрика вида, у Destructed отдельное правило.
    excluders, includers = {}, {}
    for path, text in code.items():
        for _, _, components in noneof_clauses(text):
            for component in components:
                excluders.setdefault(component, set()).add(path)
        for _, _, components in matcher_clauses(text, "AllOf"):
            for component in components:
                includers.setdefault(component, set()).add(code_feature(path))
    verdicts, data = {}, None
    for path, added in changed.items():
        for start, end, components in noneof_clauses(code[path]):
            if not added.intersection(range(start, end + 1)):
                continue
            for component in components:
                if component in ("View", "Destructed") or PROCESS_MARKER.search(component):
                    continue
                if component not in verdicts:
                    setter = re.compile(rf"\bis{component}\s*=\s*(?!false\b)\w+|\.(Add|Replace){component}\(")
                    remover = re.compile(rf"\bis{component}\s*=\s*false\b|\.Remove{component}\(")
                    data = data_components(code) if data is None else data
                    setters = {code_feature(other) for other, text in code.items() if setter.search(text)}
                    twins = includers.get(component, set()) if not any(remover.search(text) for text in code.values()) else set()
                    flag = component not in data
                    verdicts[component] = all(feature in twins or flag and feature in setters
                                              for feature in {code_feature(other) for other in excluders[component]})
                if not verdicts[component]:
                    yield path, start, (f"NoneOf({component}) — это не флаг «уже сделано» своей фичи: компонент с данными или флаг ставят вне фичи, "
                                        "где его исключают, а близнеца с AllOf в этом модуле нет. Решение системы («уже есть», «ещё ждём») — "
                                        "проверкой в теле по выборке AllOf, выход из игры — положительным <Субъект>Active в AllOf")


def blank_literals(source):
    return re.sub(r'(?P<raw>"{3,})[\s\S]*?(?P=raw)|@"(?:""|[^"])*"|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?\*/',
                  lambda match: re.sub(r"[^\n]", " ", match.group()), source)


def brace_blocks(text):
    blocks, opened = [], []
    for match in re.finditer(r"[{}]", text):
        if match.group() == "{":
            opened.append(match.start())
        elif opened:
            blocks.append((opened.pop(), match.start()))
    return blocks


def class_spans(text, blocks):
    closes = dict(blocks)
    return [(match.group(1), match.end() - 1, closes.get(match.end() - 1, len(text)))
            for match in re.finditer(r"\b(?:class|struct)\s+(\w+)[^{;]*\{", text)]


def statement_start(text, position):
    return max(text.rfind(mark, 0, position) for mark in ";{}") + 1


def matcher_components(text):
    excluded = {component for _, _, components in noneof_clauses(text) for component in components}
    return set(re.findall(r"\w+Matcher\s*\.\s*(\w+)", text)) - excluded - {"AllOf", "AnyOf", "NoneOf"}


def system_order(sources):
    # Плоский порядок систем каждого корня: фича добавляет системы и вложенные фичи через Add(systems.Create<X>()).
    # Одноимённые фичи разных модулей (Gameplay и Meta BoostersFeature) различаются по namespace и using родителя.
    features = {}
    for text in sources.values():
        if "Create<" in text:
            namespace = next(iter(re.findall(r"\bnamespace\s+([\w.]+)", text)), "")
            usings = set(re.findall(r"^\s*using\s+([\w.]+)\s*;", text, re.M))
            for name, start, end in class_spans(text, brace_blocks(text)):
                added = re.findall(r"\bAdd\s*\(\s*\w+\s*\.\s*Create\s*<\s*(\w+)\s*>", text[start:end])
                if added:
                    features.setdefault(name, []).append((namespace, usings, added))

    def walk(feature, seen, flat):
        namespace, usings, added = feature
        for name in added:
            flat.append(name)
            options = features.get(name, []) if name not in seen else []
            visible = [option for option in options
                       if option[0] in usings or namespace == option[0] or namespace.startswith(option[0] + ".")]
            for option in visible or options:
                walk(option, seen | {name}, flat)
        return flat

    order = {}
    for root in features.keys() - {name for options in features.values() for _, _, added in options for name in added}:
        for index, name in enumerate(name for feature in features[root] for name in walk(feature, {root}, [])):
            order.setdefault(name, []).append((root, index))
    return order


DESTRUCT_MARK = re.compile(r"\b(\w+)\s*\.\s*isDestructed\s*=\s*true\b")
CALLBACK_HEADER = re.compile(r"=>\s*$|\bdelegate\s*(?:\([^()]*\))?\s*$")
LOCAL_FUNCTION = re.compile(r"^\s*(?!(?:if|else|for|foreach|while|switch|using|lock|catch|fixed|return|new|await|yield)\b)"
                            r"(?:(?:static|async|unsafe)\s+)*[\w.<>\[\],?]+\s+\w+\s*\([^()]*\)\s*$")
GROUP_FIELD = re.compile(r"\b(\w+)\s*=\s*[\w.]*\bGetGroup\s*\(")
CONDITIONAL = re.compile(r"\b(?:if|else|for|foreach|while|case|default)\b|\?|=>")
DestructMark = namedtuple("DestructMark", "path line owner member callback components removed loops")


def destruct_marks(sources):
    # Где сущность помечают isDestructed = true: класс и метод, callback ли это, какие компоненты у сущности видны
    # (обход группы, чтение is/has/значения) и какие снимаются безусловно рядом с пометкой.
    for path, text in sources.items():
        sites = list(DESTRUCT_MARK.finditer(text))
        if not sites:
            continue
        blocks = brace_blocks(text)
        classes = class_spans(text, blocks)
        for site in sites:
            position, variable = site.start(), re.escape(site.group(1))
            line = text.count("\n", 0, position) + 1
            owners = [span for span in classes if span[1] < position < span[2]]
            if not owners:
                yield DestructMark(path, line, None, "", True, set(), set(), set())
                continue
            owner, class_start, class_end = max(owners, key=lambda span: span[1])
            chain = sorted(block for block in blocks if class_start < block[0] < position < block[1])
            headers = [text[statement_start(text, start):start] for start, _ in chain]
            callback = (not chain or "=>" in text[statement_start(text, position):position]
                        or any(CALLBACK_HEADER.search(header) or LOCAL_FUNCTION.match(header) for header in headers[1:]))
            member = next(iter(re.findall(r"(\w+)\s*\(", headers[0])), "") if chain else ""
            scope_start, scope_end = chain[0] if chain else (statement_start(text, position), site.end())
            scope = text[scope_start:scope_end]
            groups = {match.group(1): matcher_components(text[match.end():closing(text, match.end() - 1)])
                      for match in GROUP_FIELD.finditer(text, class_start, class_end)}
            components = set(re.findall(rf"\b{variable}\s*\.\s*(?:is|has)([A-Z]\w*)\b(?!\s*=(?!=))", scope))
            components |= set(re.findall(rf"\b{variable}\s*\.\s*([A-Z]\w*)\b(?!\s*(?:[(<]|=(?!=)))", scope))
            loops = set(re.findall(rf"\b{variable}\s+in\s+(?:this\s*\.\s*)?(\w+)", scope))
            for field in loops | set(re.findall(rf"\b{variable}\s*=\s*(?:this\s*\.\s*)?(\w+)\s*\.", scope)):
                components |= groups.get(field, set())
            removed = set()
            for removal in re.finditer(rf"\b{variable}\s*\.\s*(?:is(\w+)\s*=\s*false\b|Remove(\w+)\s*\()", scope):
                at = scope_start + removal.start()
                block = max((block for block in blocks if block[0] < at < block[1]), default=(0, len(text)))
                if block[0] < position < block[1] and not CONDITIONAL.search(text[statement_start(text, at):at]):
                    removed.add(removal.group(1) or removal.group(2))
            yield DestructMark(path, line, owner, member, callback, components - {"Destructed", "Enabled"}, removed, loops)


def reaches(mark, system, field, order):
    # Пометку видит выборка system, если её ставят вне ECS-цикла или раньше в Execute-проходе; пометку из Cleanup
    # и из систем после system убирает Cleanup-проход того же кадра. Сама system, гася сущность при обходе этой же
    # выборки, пути не создаёт: обход идёт по снимку группы.
    if mark.callback or mark.owner not in order:
        return True
    if mark.member == "Cleanup":
        return False
    if mark.owner == system:
        return field is None or field not in mark.loops
    if system not in order:
        return True
    return any(root != other or index < position for root, index in order[mark.owner] for other, position in order[system])


def destructed_filter_problems(code, changed):
    # OPTIONAL_ENTITAS.md, «Системы»: NoneOf(Destructed) — только при достижимом пути. Без пути, при снятии компонента
    # из AllOf той же пометкой и у выборки, которую система только гасит, фильтр мёртвый.
    added = []
    for path, lines in changed.items():
        text = blank_literals(code[path])
        for match in re.finditer(r"\.NoneOf\(", text):
            close = closing(text, match.end() - 1)
            start, end = text.count("\n", 0, match.start()) + 1, text.count("\n", 0, close) + 1
            if "Destructed" in re.findall(r"\w+Matcher\.(\w+)", text[match.start():close + 1]) and lines.intersection(range(start, end + 1)):
                added.append((path, start, text, match.start(), close))
    if not added:
        return
    sources = {path: blank_literals(text) for path, text in code.items()}
    order = system_order(sources)
    marks = list(destruct_marks(sources))
    for path, line, text, position, close in added:
        statement = text[statement_start(text, position):text.find(";", close)]
        components = matcher_components(statement)
        owners = [span for span in class_spans(text, brace_blocks(text)) if span[1] < position < span[2]]
        if not components or not owners:
            continue
        system, class_start, class_end = max(owners, key=lambda span: span[1])
        field = next(iter(re.findall(r"^\s*(?:this\s*\.\s*)?(\w+)\s*=(?!=)", statement)), None)
        if field:
            body = text[class_start:class_end]
            uses = [use for use in re.finditer(rf"\b{field}\b", body) if not re.match(r"\s*(?:;|=(?!=))", body[use.end():])]
            extinguished = re.findall(rf"\bforeach\s*\(\s*[\w.]+\s+(\w+)\s+in\s+(?:this\s*\.\s*)?{field}\b[^;{{}}]*?\)\s*"
                                      rf"(?:\{{\s*\1\s*\.\s*isDestructed\s*=\s*true\s*;\s*\}}|\1\s*\.\s*isDestructed\s*=\s*true\s*;)", body)
            if uses and len(extinguished) == len(uses):
                yield path, line, "NoneOf(Destructed) у выборки, которую система только гасит: повторная пометка ничего не меняет, убери фильтр (OPTIONAL_ENTITAS.md, «Системы»)"
                continue
        found = [mark for mark in marks if mark.components & components]
        if any(reaches(mark, system, field, order) for mark in found if not mark.removed & components):
            continue
        reasons = [f"{mark.owner}.{mark.member} снимает {', '.join(sorted(mark.removed & components))}" if mark.removed & components
                   else f"{mark.owner}.Cleanup" if mark.member == "Cleanup" else f"{system} гасит обходом этой выборки" if mark.owner == system
                   else f"{mark.owner} после {system}" for mark in found]
        yield path, line, (f"NoneOf(Destructed) без пути: сущность с {', '.join(sorted(components))} не помечают раньше в Execute-проходе "
                           f"или вне ECS-цикла" + (f" ({'; '.join(dict.fromkeys(reasons))})" if reasons else "") +
                           ". OPTIONAL_ENTITAS.md, «Системы»: пути нет — убери фильтр; путь есть, а хук его не видит, — покажи путь владельцу")


def timer_up_problems(code, changed):
    # OPTIONAL_ENTITAS.md, «Реквесты, очистка и финализаторы»: на один флаг-триггер реагирует одна система. Проверяется
    # только ...TimerUp: запрос вторая система законно читает как блокирующий факт или ведёт второй шаг его обработки.
    waiting, places = {}, []
    for path, source in code.items():
        if "TimerUp" not in source:
            continue
        text = blank_literals(source)
        classes = class_spans(text, brace_blocks(text))
        for match in re.finditer(r"\bGetGroup\s*\(", text):
            close = closing(text, match.end() - 1)
            owner = max((span for span in classes if span[1] < match.start() < span[2]), key=lambda span: span[1], default=None)
            if not owner or not owner[0].endswith("System"):
                continue
            for component in matcher_components(text[match.end():close]):
                if component.endswith("TimerUp"):
                    waiting.setdefault(component, set()).add(owner[0])
                    places.append((path, text.count("\n", 0, match.start()) + 1, text.count("\n", 0, close) + 1, component))
    for path, start, end, component in places:
        if len(waiting[component]) > 1 and changed.get(path, set()).intersection(range(start, end + 1)):
            yield path, start, (f"{component} ждут несколько систем: {', '.join(sorted(waiting[component]))}. На один флаг реагирует одна система, "
                                f"общую паузу держит условие готовности (OPTIONAL_ENTITAS.md, «Реквесты, очистка и финализаторы»)")


def noneof_marker(cwd):
    changed = {path: added_lines(cwd, path) for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).split()
               if path.endswith(".cs") and not any(part in path for part in CODE_EXCLUDES)}
    if not changed:
        return []
    code = {}
    for path in run(["git", "ls-files", "*.cs"], cwd).split():
        if not any(part in path for part in CODE_EXCLUDES) and os.path.isfile(os.path.join(cwd, path)):
            code[path] = open(os.path.join(cwd, path), encoding="utf-8-sig", errors="ignore").read()
    for path in changed:
        code[path] = run(["git", "show", f":{path}"], cwd)
    return [f"{path}:{number}: {message}" for path, number, message in
            [*noneof_problems(code, changed), *destructed_filter_problems(code, changed), *group_kind_problems(code, changed),
              *record_component_problems(code, changed), *timer_up_problems(code, changed)]]


def system_direct_save(cwd):
    # OPTIONAL_ENTITAS.md, «Реквесты, очистка и финализаторы»: в проекте с запросом isSaveProgressRequest система
    # сохраняет им; сервис зовут только системы самого сохранения.
    if not run(["git", "grep", "-l", "isSaveProgressRequest = true", "--", "*.cs"], cwd).strip():
        return []
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).split():
        name = os.path.basename(path)
        if not name.endswith("System.cs") or "SaveProgress" in name or "/Tests/" in path:
            continue
        lines = run(["git", "show", f":{path}"], cwd).split("\n")
        for number in sorted(added_lines(cwd, path)):
            if number <= len(lines) and re.search(r"\.SaveProgress\(\)", lines[number - 1]):
                found.append(f"{path}:{number}: система сохраняет напрямую: ставь CreateEntity.Empty().isSaveProgressRequest = true")
    return found


COLLECTION_INTERFACES = ("IEnumerable", "IReadOnlyList", "IReadOnlyCollection", "IReadOnlyDictionary", "IList", "ICollection",
                         "IDictionary", "ISet", "IComparer", "IEqualityComparer")
DIRECT_THROW = re.compile(r"\bthrow\s+new\s+(?!OperationCanceledException\b)\w*Exception\s*\(")


def receives_dependencies(lines):
    # Класс получает зависимости из контейнера: метод с [Inject] или конструктор, который принимает сервис или контекст.
    text = "\n".join(lines)
    if re.search(r"\bstatic\s+class\b|:\s*ScriptableObject\b", text):
        return False
    if "[Inject]" in text:
        return True
    classes = set(re.findall(r"\bclass\s+(\w+)", text))
    for constructor in re.finditer(r"\bpublic\s+(?P<name>\w+)\s*\((?P<parameters>[^)]*)\)", text):
        types = re.findall(r"(?:^|,)\s*(?:this\s+)?([\w.]+)(?:<[^>]*>)?\s+\w+", constructor["parameters"])
        if constructor["name"] in classes and any(re.fullmatch(r"I[A-Z]\w*|\w+Context", name) and name not in COLLECTION_INTERFACES
                                                  for name in types):
            return True
    return False


def direct_throws(lines, added):
    # CODE_STYLE.md, «Методы»: класс с зависимостями из контейнера бросает исключения через IExceptionProvider.
    if not receives_dependencies(lines):
        return
    for number in sorted(added):
        if number <= len(lines) and DIRECT_THROW.search(lines[number - 1]):
            yield number, ("исключение напрямую в классе с зависимостями: бросай через IExceptionProvider, "
                           "нужного вида в провайдере нет — добавь его туда")


def direct_throw(cwd):
    # Напрямую бросают там, куда контейнер не доходит: конфиги, статические расширения, данные, редактор, тесты,
    # и в проекте без провайдера.
    if not run(["git", "grep", "-l", "interface IExceptionProvider", "--", "*.cs"], cwd).strip():
        return []
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).split():
        if not path.endswith(".cs") or any(part in f"/{path}" for part in CODE_EXCLUDES + ("/Editor/",)):
            continue
        lines = run(["git", "show", f":{path}"], cwd).split("\n")
        found.extend(f"{path}:{number}: {message}" for number, message in direct_throws(lines, added_lines(cwd, path)))
    return found


def duplicate_save_stage(cwd):
    # Общая фаза сохранения одна; тестовая композиция не считается регистрацией runtime.
    paths = run(["git", "grep", "--cached", "-l", "SaveProgressOnRequestSystem", "--", "*.cs",
                 ":!*/Tests/*", ":!*/Generated/*", ":!*/Editor/*", ":!*/Plugins/*"], cwd).splitlines()
    registrations = []
    for path in paths:
        source = run(["git", "show", f":{path}"], cwd)
        source = re.sub(r"//[^\n]*|/\*[\s\S]*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group()), source)
        for match in re.finditer(r"\b(?:Create\s*<\s*SaveProgressOnRequestSystem\s*>\s*|new\s+SaveProgressOnRequestSystem\s*)\(", source):
            start = source.count("\n", 0, match.start()) + 1
            end = source.count("\n", 0, match.end()) + 1
            registrations.append((path, start, end))
    if len(registrations) < 2:
        return []
    found = []
    for path, start, end in registrations:
        if added_lines(cwd, path).intersection(range(start, end + 1)):
            found.append(f"{path}:{start}: повторная общая фаза сохранения: оставь единственный SaveProgressOnRequestSystem, зависимые действия ставь после него")
    return found


MEMBER_MODIFIERS = r"(?:(?:static|readonly|const|virtual|override|abstract|sealed|new|async|unsafe|extern)\s+)*"
INTERNAL_MEMBER = re.compile(r"^\s+(?:\[[^\]]*\]\s*)*" + MEMBER_MODIFIERS + r"internal\s+" + MEMBER_MODIFIERS
                             + r"(?!(?:class|struct|interface|enum|record|delegate)\b)[\w<>\[\],.?]+(?:\s*<[^>]*>)?\s+(\w+)"
                             r"\s*(?:<[^>]*>)?\s*(?:\(|=(?!=)|;|\{|=>)")


def unread_internal(cwd):
    # GIT_WORKFLOW.md, «Ревью pull request»: видимость шире private — для читателя снаружи. internal-член, имя
    # которого не встречается ни в одном другом файле, никто извне не читает, и он остаётся private.
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).splitlines():
        if not path.endswith(".cs") or "Assets/Code/" not in path or "/Generated/" in path or "/Plugins/" in path:
            continue
        lines = run(["git", "show", f":{path}"], cwd).split("\n")
        for number in sorted(added_lines(cwd, path)):
            match = INTERNAL_MEMBER.match(lines[number - 1]) if number <= len(lines) else None
            if not match:
                continue
            readers = run(["git", "grep", "--cached", "-l", "-w", "-e", match.group(1), "--", "*.cs"], cwd).splitlines()
            if not [reader for reader in readers if reader != path]:
                found.append(f"{path}:{number}: internal {match.group(1)} не читают вне файла: оставь private, "
                             "видимость расширяет PR, в котором появляется читатель")
    return found


PRIVATE_FIELD = re.compile(r"^[ \t]+private\s+(?!(?:static|const|event|FirebaseApp)\b)(?:readonly\s+)?[\w.]+(?:<[^;=(){}]*>)?(?:\[,*\])*\??\s+"
                           r"(_\w+)\s*(?P<end>;|=(?![=>]))", re.M)


CSHARP_COMMENT = re.compile(r'(?P<literal>"{3,}[\s\S]*?"{3,}|@"(?:""|[^"])*"|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\')'
                            r'|//[^\n]*|/\*[\s\S]*?\*/')


def unread_private_fields(source):
    # Строки остаются: поле может читаться только внутри интерполяции, $"{_screenProvider.Width}".
    text = CSHARP_COMMENT.sub(lambda match: match.group("literal") or re.sub(r"[^\n]", " ", match.group()), source)
    if re.search(r"\bpartial\s+(?:class|struct)\b", text):
        return {}

    fields = {}
    for match in PRIVATE_FIELD.finditer(text):
        name = match.group(1)
        mentions = len(re.findall(rf"\b{name}\b", text))
        writes = len(re.findall(rf"\b{name}\s*=(?![=>])", text))
        declaration = 1 if match.group("end") == ";" else 0
        if mentions == writes + declaration and not text[:match.start()].rstrip().endswith("]"):
            fields[name] = text.count("\n", 0, match.start(1)) + 1
    return fields


def unread_private_field(cwd):
    # CODE_STYLE.md, «Методы»: вместе с последним чтением зависимости уходят её поле и параметр. Проверяются только поля,
    # которые остались без чтения этим коммитом: прежние находки и строки вливаемой ветки не мешают. FirebaseApp держат
    # полем нарочно, по документации Firebase.
    found = []
    bases = [base for base in ("HEAD", merge_head(cwd)) if base]
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).splitlines():
        if not path.endswith(".cs") or "Assets/Code/" not in path or any(part in path for part in CODE_EXCLUDES):
            continue
        unread = unread_private_fields(run(["git", "show", f":{path}"], cwd))
        known = {name for base in bases if unread for name in unread_private_fields(run(["git", "show", f"{base}:{path}"], cwd))}
        found += [f"{path}:{number}: поле {name} получает значение, но его никто не читает: удали его вместе с параметром "
                  "и привязкой, которые держались ради него" for name, number in unread.items() if name not in known]
    return found


ENUM_DECLARATION = re.compile(r"^[ \t]*(?:\[[^\]\n]*\]\s*)*(?:(?:public|internal)\s+)?enum\s+(\w+)", re.M)
NAMESPACE_HEAD = re.compile(r"\bnamespace\s+[\w.]+\s*$")
TYPED_MEMBER = re.compile(r"(?:^|[{;])[ \t]*(?:\[[^\]\n]*\]\s*)*(?:(?:public|private|protected|internal)\s+)+" + MEMBER_MODIFIERS
                          + r"(?P<type>[\w.<>\[\],? ]+?)\s+\w+\s*(?:;|=|\{)")
TYPED_PROPERTY = re.compile(r"^[ \t]*(?P<type>[\w.<>\[\],?]+)\s+\w+\s*\{\s*(?:get|set|init)\b")


def enum_owner_folder(cwd):
    # ARCHITECTURE_GUIDELINES.md, «Структура модулей»: перечисление лежит рядом с типами, которые его хранят, а без полей
    # своего типа — рядом с кодом, который его использует. Новое объявление, которое нужно только классам одной подпапки
    # его папки, а другие места его не упоминают, переносится в эту подпапку. Тесты и редактор не в счёт.
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AMR"], cwd).splitlines():
        if not path.endswith(".cs") or "Assets/Code/" not in path or any(part in path for part in (*CODE_EXCLUDES, "/Editor/")):
            continue
        text = blank_literals(run(["git", "show", f":{path}"], cwd))
        blocks = brace_blocks(text)
        added = added_lines(cwd, path)
        folder = os.path.dirname(path) + "/"
        for match in ENUM_DECLARATION.finditer(text):
            number = text.count("\n", 0, match.start(1)) + 1
            if number not in added or any(not NAMESPACE_HEAD.search(text, 0, start) for start, end in blocks
                                          if start < match.start(1) < end):
                continue

            name = match.group(1)
            word = re.compile(rf"\b{name}\b")
            mentions = [line.split(":", 2) for line in run(["git", "grep", "--cached", "--full-name", "-n", "-w", "-e", name,
                                                             "--", "*.cs"], cwd).splitlines()]
            runtime = [(file, line) for file, _, line in mentions if "/Tests/" not in file and "/Editor/" not in file]
            holders = {file for file, line in runtime
                       if any(word.search(member["type"]) for member in [*TYPED_MEMBER.finditer(line), *TYPED_PROPERTY.finditer(line)])}
            owners = holders or {file for file, _ in runtime if file != path}
            if not owners or any(not file.startswith(folder) for file, _ in runtime):
                continue

            home = os.path.commonpath([os.path.dirname(file) for file in owners]) + "/"
            if home != folder:
                found.append(f"{path}:{number}: перечисление {name} нужно только классам из {home}: положи его туда; выше "
                             "лежит перечисление, которое хранят разные подпапки или используют другие модули")
    return found


TYPE_DECLARATION = re.compile(r"\b(class|struct|enum|interface|record)\s+([A-Z]\w*)")
TYPE_BASES = re.compile(r"\b(?:class|struct|record)\s+([A-Z]\w*)[^:{;]*:([^{]+)")
NAME_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+")
TYPED_NAME = re.compile(r"(?<![\w.<\[])(?P<type>[A-Z]\w*)\??\s+(?P<name>@?_?[A-Za-z]\w*)\s*(?==>|[=;,){:]|\bin\b)")


def type_head(name, kind):
    words = NAME_WORDS.findall(name[1:] if kind == "interface" and re.match(r"I[A-Z]", name) else name)
    return words[-2] if len(words) > 1 and words[-1] == "Base" else words[-1]


def type_head_word(cwd):
    # CODE_STYLE.md, «Поля и свойства»: имя хранит главное слово своего типа — последнее слово его имени, сокращают только
    # уточнения перед ним: ShopPurchaseData purchaseData, IStaticDataService staticDataService. Сущности и контексты ECS
    # называются по виду, поле компонента — Value, у абстрактной базы главное слово стоит перед Base. Главное слово можно
    # взять и у интерфейса проекта, который тип реализует: EntityBehaviour : IEntityView — view, viewPrefab. Фабрику систем
    # ISystemFactory называют systems, поле — _systems: решение владельца, список фичи читается как systems.Create<...>().
    staged = [path for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AMR"], cwd).splitlines()
              if path.endswith(".cs") and "Assets/Code/" in path and "/Generated/" not in path and "/Plugins/" not in path]
    if not staged:
        return []

    types, bases = {}, {}
    for line in run(["git", "grep", "--cached", "-h", "-E", r"(class|struct|enum|interface|record) [A-Z]", "--",
                     "*Assets/Code/*.cs", ":!*/Generated/*", ":!*/Plugins/*"], cwd).splitlines():
        for kind, name in TYPE_DECLARATION.findall(blank_literals(line)):
            if not name.endswith(("Entity", "Context")):
                types.setdefault(name, kind)
        for name, base_list in TYPE_BASES.findall(blank_literals(line)):
            bases.setdefault(name, re.findall(r"\bI[A-Z]\w*", base_list))
    found = []
    for path in staged:
        added = added_lines(cwd, path)
        for number, line in enumerate(blank_literals(run(["git", "show", f":{path}"], cwd)).split("\n"), 1):
            if number not in added:
                continue

            for match in TYPED_NAME.finditer(line):
                type_name, name = match.group("type", "name")
                if type_name not in types or name == "Value" or (type_name, name.lstrip("_")) == ("ISystemFactory", "systems"):
                    continue

                head = type_head(type_name, types[type_name])
                role_heads = [type_head(role, "interface") for role in bases.get(type_name, []) if types.get(role) == "interface"]
                words = [word.lower() for word in NAME_WORDS.findall(name.lstrip("_@"))]
                if not any(head_word.lower() in words for head_word in [head] + role_heads):
                    found.append(f"{path}:{number}: имя {name} теряет главное слово типа {type_name} — {head}: сокращай "
                                 f"уточнения перед ним, а {head} оставь, иначе не видно, что это за объект (ShopPurchaseData purchaseData)")
    return found


def vendor_package_files(cwd):
    # INTEGRATION_GUIDELINES.md, «Установка SDK»: пакет Google (Firebase, EDM, Google Mobile Ads) кладёт список своих файлов
    # `*_version-*_manifest.txt`. Коммит, который трогает такой пакет, оставляет в индексе каждый файл списка, кроме
    # исключённых `.gitignore` и копии EDM в Assets, когда EDM стоит пакетом UPM. Папку пакета можно перенести глубже,
    # например в `Assets/Plugins`: файл с тем же путём внутри пакета считается на месте.
    staged = set(run(["git", "diff", "--cached", "--name-only", "--no-renames", "-z"], cwd).split("\0"))
    indexed = set(run(["git", "ls-files", "--cached", "-z"], cwd).split("\0"))
    found = []
    for manifest in sorted(path for path in indexed if re.search(r"_version-[^/]*_manifest\.txt$", path) and "Assets/" in path):
        root = manifest[:manifest.index("Assets/")]
        listed = {root + line.strip() for line in run(["git", "show", f":{manifest}"], cwd).splitlines() if line.strip()}
        if manifest not in staged and not staged & listed:
            continue

        upm_edm = "com.google.external-dependency-manager" in run(["git", "show", f":{root}Packages/manifest.json"], cwd)
        missing = sorted(path for path in listed - indexed
                         if not (upm_edm and path.startswith(root + "Assets/ExternalDependencyManager/"))
                         and not any(other.endswith("/" + path[len(root + "Assets/"):]) for other in indexed))
        ignored = set(run(["git", "check-ignore", "--no-index", "--", *missing], cwd).splitlines()) if missing else set()
        found.extend(f"{path}: нет файла из списка пакета {manifest}: ставь пакет целиком из официального дистрибутива, "
                     f"большие бинарники — через LFS" for path in missing if path not in ignored)
    return found


def audio_preload(cwd):
    # ARCHITECTURE_GUIDELINES.md, «Границы зависимостей»: звук импортируется без Preload Audio Data, данные грузит
    # аудиосервис в Preload…Sounds. С предзагрузкой Unity грузит клип вместе с конфигом при старте игры.
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AMR", "-z"], cwd).split("\0"):
        if not path.endswith(".meta") or "Assets/" not in path or "/Plugins/" in path:
            continue
        lines = run(["git", "show", f":{path}"], cwd).split("\n")
        if "AudioImporter:" not in lines:
            continue
        added = added_lines(cwd, path)
        found.extend(f"{path}:{number}: звук с предзагрузкой: выключи Preload Audio Data, данные грузит аудиосервис в Preload…Sounds"
                     for number, line in enumerate(lines, 1) if number in added and line.strip() == "preloadAudioData: 1")
    return found


def audio_prewarm(cwd):
    # ARCHITECTURE_GUIDELINES.md, «Границы зависимостей»: данные клипа из конфига грузит аудиосервис в Preload…Sounds
    # этапа, на котором звук играет. Без прогрева клип загрузится при первом воспроизведении, прямо во время игры.
    found = []
    prewarm_sources = None
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AMR", "-z"], cwd).split("\0"):
        if not path.endswith(".cs") or "Assets/" not in path or "/Plugins/" in path or "/Editor/" in path:
            continue
        lines = run(["git", "show", f":{path}"], cwd).split("\n")
        if not any(re.search(r":\s*ScriptableObject\b", line) for line in lines):
            continue
        added = added_lines(cwd, path)
        for number, line in enumerate(lines, 1):
            match = re.match(r"\s*public (?:AudioClip|List<AudioClip>|AudioClip\[\]) (\w+);", line)
            if number not in added or not match:
                continue
            if prewarm_sources is None:
                files = run(["git", "grep", "--cached", "-l", "-z", "LoadAudioData", "--", "*.cs"], cwd).split("\0")
                prewarm_sources = [run(["git", "show", f":{file}"], cwd) for file in files if file]
            clip = match.group(1)
            if not any(re.search(rf"\b{clip}\.LoadAudioData\(\)|\bin {clip}\)", source) for source in prewarm_sources):
                found.append(f"{path}:{number}: клип {clip} не прогревается: добавь его LoadAudioData в Preload…Sounds аудиосервиса "
                             f"того этапа, где он звучит, иначе он загрузится при первом воспроизведении")
    return found


def video_frame_size(data):
    # Наибольший кадр дорожек ролика по заголовкам moov → trak → tkhd: ширина и высота — числа 16.16 в конце tkhd.
    def boxes(start, end):
        while start + 8 <= end:
            size, kind, header = int.from_bytes(data[start:start + 4], "big"), data[start + 4:start + 8], 8
            if size == 1:
                size, header = int.from_bytes(data[start + 8:start + 16], "big"), 16
            elif size == 0:
                size = end - start
            if size < header:
                return
            yield kind, start + header, start + size
            start += size

    width = height = 0
    for movie in (box for box in boxes(0, len(data)) if box[0] == b"moov"):
        for track in (box for box in boxes(movie[1], movie[2]) if box[0] == b"trak"):
            for kind, start, _ in boxes(track[1], track[2]):
                if kind == b"tkhd":
                    offset = start + (88 if data[start:start + 1] == b"\x01" else 76)
                    width = max(width, int.from_bytes(data[offset:offset + 4], "big") >> 16)
                    height = max(height, int.from_bytes(data[offset + 4:offset + 8], "big") >> 16)
    return width, height


def video_size(cwd):
    # MOBILE_RENDERING.md, «Видео»: кадр ролика для VideoPlayer не больше 1920×1088. Шире аппаратный декодер слабого
    # Android-устройства ролик не открывает, и окно остаётся без него, хотя в редакторе и на флагмане всё видно.
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AMR", "-z"], cwd).split("\0"):
        if not path.lower().endswith((".mp4", ".m4v", ".mov")) or "Assets/" not in path:
            continue
        width, height = video_frame_size(subprocess.run(["git", "show", f":{path}"], cwd=cwd, capture_output=True).stdout)
        if width > 1920 or height > 1088:
            found.append(f"{path}: кадр {width}x{height} больше 1920x1088: слабые Android-устройства такой ролик не откроют, "
                         f"уменьши кадр")
    return found


def editor_root_tag(cwd):
    # SCENE_COMPOSITION.md, «Владельцы объектов сцены»: редакторский корень [EditorTools] с макетами и помощниками
    # редактора помечен тегом EditorOnly. Выключенный объект попадает в сборку и грузит вместе со сценой всё,
    # на что ссылается: выключенный макет Figma в лобби coin-merge тянул 36 несжатых текстур. Макет добавляли
    # под уже существующий корень, его строки не менялись, поэтому проверяется вся сцена, которую трогает коммит.
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AMR", "-z"], cwd).split("\0"):
        if not path.endswith(".unity"):
            continue
        lines = run(["git", "show", f":{path}"], cwd).split("\n")
        for number, line in enumerate(lines, 1):
            if not re.fullmatch(r"\s*m_Name: '?\[EditorTools\]'?\s*", line):
                continue
            tag = next((index for index in range(number + 1, min(number + 4, len(lines) + 1))
                        if lines[index - 1].strip().startswith("m_TagString:")), None)
            if tag and lines[tag - 1].strip() != "m_TagString: EditorOnly":
                found.append(f"{path}:{tag}: корень [EditorTools] без тега EditorOnly: выключенные объекты под ним попадают "
                             f"в сборку и грузят свои текстуры вместе со сценой")
    return found


UI_SCRIPTS = {"fe87c0e1cc204ed48ad3b37840f39efc": "Image", "1344c3c82d62a2a41a3576d8abb8e3ea": "RawImage",
              "5f7201a12d95ffc409449d95f23cf332": "Text", "f4688fdb7df04437aeb418b961361dc5": "Text",
              "4e29b1a8efbd4b44bb3f3716e73f07ff": "Button", "9085046f02f69544eb97fd06b6048fe2": "Toggle",
              "67db9e8f0e2ae9c40bc1e2b64352a6b4": "Slider", "1aa08ab6e0800fa44ae55d278d1423e3": "ScrollRect",
              "d199490a83bb2b844b9695cbf13b01ef": "InputField", "2da0c512f12947e489f739169773d7ca": "InputField",
              "31a19414c41e5ae4aae2af33fee712f6": "Mask", "3312d7739989d2b4e91e6319e9a96d76": "Mask",
              "30649d3a9faa99c48a7b1166b86bf2a0": "LayoutGroup", "59f8146938fff824cb5fd77236b75775": "LayoutGroup",
              "8a8695521f0d02e499659fee002a26c2": "LayoutGroup"}
UI_INTERACTIVE = {"Button": "button", "Toggle": "toggle", "Slider": "slider", "ScrollRect": "scroll", "InputField": "input"}
UI_ROLE_COMPONENT = {role: component for component, role in UI_INTERACTIVE.items()}
UI_ROLE_COMPONENT.update(image="Image", rawImage="RawImage", text="Text", mask="Mask")
UI_NAME = re.compile(r"[A-Z][A-Za-z0-9]*_(screen|dialogue|container|item|button|toggle|slider|image|rawImage|particle|text"
                     r"|input|scroll|mask|point)")
UnityNode = namedtuple("UnityNode", "name tag position father children rect classes raycast visible press box align")
UI_BOX_KEYS = ("m_AnchorMin", "m_AnchorMax", "m_AnchoredPosition", "m_SizeDelta", "m_Pivot")


def project_scripts(cwd):
    # Свой класс проекта с именем компонента uGUI (`Toggle` настроек coin-merge) играет ту же роль.
    metas = [path for path in run(["git", "ls-files", "--cached", "-z", "--", "*.cs.meta"], cwd).split("\0")
             if path.rsplit("/", 1)[-1][:-len(".cs.meta")] in UI_INTERACTIVE]
    scripts = {}
    for path in metas:
        guid = re.search(r"^guid: (\w+)", run(["git", "show", f":{path}"], cwd), re.M)
        if guid:
            scripts[guid.group(1)] = path.rsplit("/", 1)[-1][:-len(".cs.meta")]
    return scripts


def unity_box(transform):
    # Якорь, середина от якоря и размер узла: (якорь x, якорь y, x, y, ширина, высота). У растянутого узла размер
    # задаёт родитель, по префабу его не узнать — None.
    found = [re.search(rf"^  {key}: \{{x: ([^,]+), y: ([^}}]+)\}}$", transform, re.M) for key in UI_BOX_KEYS]
    if not all(found):
        return None

    low, high, position, size, pivot = [(float(match.group(1)), float(match.group(2))) for match in found]
    if low != high:
        return None

    return (*low, *(position[axis] + (0.5 - pivot[axis]) * size[axis] for axis in (0, 1)), *size)


def text_align(component):
    # Край поля, к которому прижата надпись: left, right или "" у надписи по центру. У TMP это флаги, у Text — номер из девяти.
    flags = re.search(r"^  m_HorizontalAlignment: (\d+)$", component, re.M)
    if flags:
        return {"1": "left", "4": "right"}.get(flags.group(1), "")

    number = re.search(r"^    m_Alignment: (\d)$", component, re.M)
    return ("left", "", "right")[int(number.group(1)) % 3] if number else ""


def unity_nodes(text, scripts=None):
    # Узлы сцены или префаба по fileID их GameObject. Ребёнок из вложенного префаба остаётся в списке детей своим
    # fileID трансформа: имя его корня лежит в исходном префабе и проверяется там, а переименование экземпляра —
    # в `renames` по экземпляру и цели.
    heads = list(re.finditer(r"^--- !u!(\d+) &(-?\d+)( stripped)?$", text, re.M))
    objects = {head.group(2): (head.group(1), bool(head.group(3)), head.end(), following.start() if following else len(text))
               for head, following in zip(heads, heads[1:] + [None])}

    def body(fid):
        _, _, start, end = objects[fid]
        return text[start:end]

    def reference(source, key):
        match = re.search(rf"^  {key}: \{{fileID: (-?\d+)", source, re.M)
        return match.group(1) if match else "0"

    owner = {fid: reference(body(fid), "m_GameObject") for fid, (kind, stripped, _, _) in objects.items()
             if kind in ("4", "224", "114") and not stripped}
    targets = {owner.get(reference(body(fid), "m_TargetGraphic")) for fid, (kind, _, _, _) in objects.items() if kind == "114"}
    nodes = {}
    for fid, go in owner.items():
        if objects[fid][0] == "114":
            continue

        transform, source = body(fid), body(go) if go in objects else ""
        tag = re.search(r"^  m_TagString: (.*)$", source, re.M)
        name = re.search(r"^  m_Name: (.*)$", source, re.M)
        classes, raycast, visible, press, align = [], [], False, None, ""
        for component in re.findall(r"^  - component: \{fileID: (-?\d+)\}", source, re.M):
            kind = objects.get(component, ("0",))[0]
            if kind == "223":
                classes.append("Canvas")
            if kind != "114":
                continue

            script = re.search(r"m_Script: \{fileID: -?\d+, guid: (\w+)", body(component))
            guid = script.group(1) if script else ""
            cls = UI_SCRIPTS.get(guid) or (scripts or {}).get(guid, "Script")
            classes.append(cls)
            if cls in ("Image", "RawImage", "Text") and re.search(r"^  m_RaycastTarget: 1$", body(component), re.M) \
                    and re.search(r"^  m_Enabled: 1$", body(component), re.M):
                raycast.append(cls)
            if cls == "Image" and re.search(r"^  m_Enabled: 1$", body(component), re.M) \
                    and reference(body(component), "m_Sprite") != "0" \
                    and not re.search(r"^  m_Color: .*\ba: 0\}$", body(component), re.M):
                visible = True
            if cls == "Text":
                align = text_align(body(component))
            if cls == "Button":
                transition = re.search(r"^  m_Transition: (\d)$", body(component), re.M)
                press = (transition.group(1) if transition else "1", owner.get(reference(body(component), "m_TargetGraphic")))
        father = reference(transform, "m_Father")
        nodes[go] = UnityNode(name.group(1).strip().strip("'\"") if name else "?", tag.group(1).strip() if tag else "",
                              objects[go][2] + name.start(1) if name else objects[fid][2], owner.get(father),
                              tuple(owner.get(child, child) for child in re.findall(r"^  - \{fileID: (-?\d+)\}$", transform, re.M)),
                              objects[fid][0] == "224", tuple(sorted(classes)), tuple(sorted(raycast)), visible, press,
                              unity_box(transform), align)
    renames = {}
    for fid, (kind, _, start, end) in objects.items():
        if kind != "1001":
            continue

        parent = re.search(r"^\s+m_TransformParent: \{fileID: (-?\d+)", body(fid), re.M)
        parent = owner.get(parent.group(1) if parent else "0")
        for match in re.finditer(r"- target: \{fileID: (-?\d+)[^}]*\}\n\s+propertyPath: m_Name\n\s+value: (.*)", text[start:end]):
            renames[fid, match.group(1)] = (match.group(2).strip().strip("'\""), start + match.start(2), parent)
    return nodes, targets, renames


def ui_hierarchy_problems(text, previous_texts, scripts=None):
    # UI_HIERARCHY_GUIDELINES.md, «Именование» и «Размещение компонентов». Узел UI называется `<Смысл>_<роль>` по главной
    # роли: кнопка, тогл, слайдер, скролл и поле ввода важнее картинки на том же узле. `_image`, `_rawImage` и `_text`
    # остаются листьями: сердце с числом в HUD — `Heart_container`. Соседи не повторяют имя, тексты не ловят тапы.
    # Проверяются новые и изменённые узлы, старое дерево чинит аудит. Корень префаба называется файлом, который грузит
    # фабрика (`UIBackground`, `BalloonHint`), макеты под `[EditorTools]` и `EditorOnly` хук не смотрит.
    # «Паттерн окна» и «Паттерн скролла»: у окна с `MisstapCatcher_button` панель `Content_container/Background_image`
    # ловит тапы, иначе тап по пустому месту внутри закрывает окно. Контент скролла под маской — `Content_container`
    # с прозрачным `Image` и Raycast Target: без подложки список тянется только за кнопки.
    # «Состояния кнопок»: на нажатие отвечает видимое тело кнопки. Обводка под телом и прозрачный приёмник тапа темнеют
    # незаметно, переход None не отвечает совсем. Кнопка без спрайтов (catcher, чёрный фон «Нажмите, чтобы забрать») —
    # не картинка, на которую нажимают, ей отвечать нечем.
    # «Раскладка»: иконка с надписью, которые вместе стоят посередине, лежат в группе. Ловится надпись, прижатая к краю
    # своего поля: поле шире слова, и запас остаётся с одной стороны. Надпись по центру поля рядом с картинкой — счётчик
    # с кристаллом на краю или подпись к превью, такие места смотрят глазами на всех языках.
    nodes, targets, renames = unity_nodes(text, scripts)
    previous = [unity_nodes(other, scripts) for other in previous_texts]

    def same(node, other, fields):
        return other is not None and all(getattr(node, field) == getattr(other, field) for field in fields)

    changed = {go for go, node in nodes.items() if not any(same(node, old[0].get(go), ("name", "classes", "raycast")) for old in previous)}
    grown = {go for go, node in nodes.items() if not any(same(node, old[0].get(go), ("children",)) for old in previous)}
    moved = {go for go, node in nodes.items() if not any(same(node, old[0].get(go), ("box", "align")) for old in previous)}

    def chain(go):
        while go in nodes:
            yield go
            go = nodes[go].father

    def ui(go):
        top = list(chain(go))
        return nodes[go].rect and (nodes[top[-1]].rect or any("Canvas" in nodes[link].classes for link in top)) \
            and not any(nodes[link].name == "[EditorTools]" or nodes[link].tag == "EditorOnly" for link in top)

    problems = []

    def report(go, message, name=None, position=None):
        node_path = "/".join([*reversed([nodes[link].name for link in chain(go)]), *([name] if name else [])])
        problems.append((text.count("\n", 0, position or nodes[go].position) + 1, f"{node_path}: {message}"))

    for key, (name, position, parent) in renames.items():
        if parent in nodes and ui(parent) and not UI_NAME.fullmatch(name) \
                and not any(old[2].get(key, ("",))[0] == name for old in previous):
            report(parent, "имя экземпляра префаба в UI — `<Смысл>_<роль>` без номера копии: строки списка создаёт код", name, position)

    for go, node in nodes.items():
        if not ui(go):
            continue

        match = UI_NAME.fullmatch(node.name)
        role = match.group(1) if match else None
        interactive = [UI_INTERACTIVE[cls] for cls in node.classes if cls in UI_INTERACTIVE]
        canvas_root = "Canvas" in node.classes and not (node.father in nodes and ui(node.father))
        if go in changed and node.father is not None:
            if canvas_root and not re.fullmatch(r"[A-Z][A-Za-z0-9]*", node.name):
                report(go, "корень канваса называется по владельцу без суффикса: `LevelHUD`, `BoardHUD`")
            elif not canvas_root and not role:
                report(go, "имя узла UI — `<Смысл>_<роль>` с суффиксом главной роли: `Close_button`, `Gems_container`")
        if go in changed and role and interactive and role not in interactive and role not in ("dialogue", "screen", "item"):
            report(go, f"на узле компонент роли _{interactive[0]}: имя по главной роли, а не по графике")
        elif go in changed and UI_ROLE_COMPONENT.get(role) and not {UI_ROLE_COMPONENT[role], "Script", "LayoutGroup"} & {*node.classes}:
            report(go, f"_{role} без компонента {UI_ROLE_COMPONENT[role]}: суффикс называет главную роль узла")
        if role in ("image", "rawImage", "text") and node.children and go in changed | grown:
            report(go, f"_{role} с детьми: узел с детьми называется _container, его картинка служит подложкой")
        if go in changed and "Text" in node.raycast and go not in targets and not interactive:
            report(go, "текст ловит тапы: у декоративного текста выключи Raycast Target")

    def named(go, name):
        return [child for child in nodes[go].children if child in nodes and nodes[child].name == name]

    for go, node in nodes.items():
        if not ui(go):
            continue

        catchers = named(go, "MisstapCatcher_button") + named(go, "Background_button")
        panels = [panel for content in named(go, "Content_container") for panel in named(content, "Background_image")]
        if catchers and panels and not nodes[panels[0]].raycast and {*catchers, *panels} & changed:
            report(panels[0], "панель окна с промахом не ловит тап: пустое место внутри закрывает окно, включи Raycast Target у панели")
        viewports = [child for child in node.children if child in nodes and "Mask" in nodes[child].classes]
        contents = [child for viewport in viewports for child in nodes[viewport].children if child in nodes]
        if "ScrollRect" in node.classes and len(contents) == 1 and {go, *viewports, *contents} & (changed | grown) \
                and (nodes[contents[0]].name != "Content_container" or "Image" not in nodes[contents[0]].raycast):
            report(contents[0], "контент скролла — Content_container с прозрачным Image и Raycast Target: без подложки список "
                                "тянется только за кнопки")

    for go, node in nodes.items():
        if not node.press or not ui(go) or any(same(node, old[0].get(go), ("press",)) for old in previous):
            continue

        transition, target = node.press
        layers = [layer for layer in nodes if nodes[layer].visible and go in chain(layer)]
        outline = target in layers and nodes[target].name == "Background_image" and named(nodes[target].father, "Body_image")
        if layers and transition != "3" and (transition == "0" or target not in layers or outline):
            report(go, "нажатия не видно: затемнение (Color Tint) ставится на тело кнопки `Body_image`, а не на обводку, "
                       "прозрачный слой или None")

    def picture(go):
        inside = [go, *(child for child in nodes[go].children if child in nodes)]
        classes = {cls for link in inside for cls in nodes[link].classes}
        return bool({"Image", "RawImage"} & classes) and not {"Text", *UI_INTERACTIVE} & classes

    for go, node in nodes.items():
        labels = [child for child in node.children if child in nodes and "Text" in nodes[child].classes]
        if len(labels) != 1 or "LayoutGroup" in node.classes or not node.box or not nodes[labels[0]].align or not ui(go):
            continue

        label = nodes[labels[0]]
        for icon in [child for child in node.children if child in nodes and child != labels[0] and picture(child)]:
            boxes = nodes[icon].box, label.box
            if not all(boxes) or any(box[0] != 0.5 for box in boxes) or boxes[0][1] != boxes[1][1] \
                    or not (go in changed | grown or {icon, labels[0]} & (changed | moved)):
                continue

            (_, _, x, y, width, height), (_, _, label_x, label_y, label_width, label_height) = boxes
            gap = abs(x - label_x) - (width + label_width) / 2
            middle = (min(x - width / 2, label_x - label_width / 2) + max(x + width / 2, label_x + label_width / 2)) / 2
            if abs(y - label_y) <= max(height, label_height) / 2 and -min(width, label_width) / 2 <= gap <= width \
                    and abs(middle) <= node.box[4] / 10:
                report(go, f"{nodes[icon].name} и {label.name} стоят посередине на своих координатах: слово другой длины уводит "
                           "пару в сторону. Положи их в HorizontalLayoutGroup с выравниванием по центру")

    siblings = defaultdict(list)
    for go, node in nodes.items():
        if node.father in nodes and ui(go):
            siblings[node.father, node.name].append(go)
    for (_, name), group in siblings.items():
        if len(group) > 1 and set(group) & (changed | grown):
            report(group[0], f"{len(group)} соседа с именем {name}: внутри одного родителя имена не повторяются")
    return sorted(problems)


def ui_hierarchy(cwd):
    found, scripts = [], None
    merging = merge_head(cwd)
    changes = iter(run(["git", "diff", "--cached", "--name-status", "-M", "--diff-filter=AMR", "-z"], cwd).split("\0"))
    for status in changes:
        if not status:
            break

        previous_path = next(changes)
        path = next(changes) if status.startswith("R") else previous_path
        if not path.endswith((".prefab", ".unity")) or "Assets/" not in path or re.search(r"/(Plugins|Samples|TextMesh Pro)/", path):
            continue

        bases = [] if status.startswith("A") else ["HEAD"] + ([merging] if merging else [])
        previous = [text for base in bases for text in [run(["git", "show", f"{base}:{previous_path}"], cwd)] if text]
        text = run(["git", "show", f":{path}"], cwd)
        scripts = scripts if scripts is not None else project_scripts(cwd)
        found.extend(f"{path}:{line}: {message}" for line, message in ui_hierarchy_problems(text, previous, scripts))
    return found


def foreign_app_config(cwd):
    # INTEGRATION_GUIDELINES.md, «Установка SDK»: файл приложения из кабинета Firebase (`google-services.json`,
    # `GoogleService-Info.plist`) относится к одному приложению. Коммит, который трогает такой файл или настройки
    # проекта Unity, оставляет в индексе только файлы с Android- или iOS-идентификатором этого проекта.
    staged = set(run(["git", "diff", "--cached", "--name-only", "--no-renames", "-z"], cwd).split("\0"))
    indexed = run(["git", "ls-files", "--cached", "-z"], cwd).split("\0")
    found = []
    for settings in (path for path in indexed if path.endswith("ProjectSettings/ProjectSettings.asset")):
        root = settings[:-len("ProjectSettings/ProjectSettings.asset")]
        configs = [path for path in indexed if path.startswith(root + "Assets/")
                   and path.rsplit("/", 1)[-1] in ("google-services.json", "GoogleService-Info.plist")]
        if settings not in staged and not staged.intersection(configs):
            continue

        block = re.search(r"^  applicationIdentifier:\n((?:    .*\n)*)", run(["git", "show", f":{settings}"], cwd), re.M)
        identifiers = dict(re.findall(r"^    (\w+): (\S+)$", block.group(1), re.M)) if block else {}
        for config in configs:
            text = run(["git", "show", f":{config}"], cwd)
            if config.endswith(".json"):
                clients = json.loads(text).get("client", [])
                names = {client.get("client_info", {}).get("android_client_info", {}).get("package_name") for client in clients}
                expected = identifiers.get("Android")
            else:
                names = set(re.findall(r"<key>BUNDLE_ID</key>\s*<string>([^<]*)</string>", text))
                expected = identifiers.get("iPhone")
            if expected and expected not in names:
                found.append(f"{config}: файл приложения {', '.join(sorted(filter(None, names)))}, а у проекта {expected}: "
                             f"ключи и файлы из кабинетов добавляй при регистрации этого приложения, чужие убери")
    return found

USING_DIRECTIVE = re.compile(r"^[ \t]*using[ \t]+(?:static[ \t]+)?(?:\w+[ \t]*=[ \t]*)?([A-Za-z_][\w.]*)[ \t]*;", re.M)
NAMESPACE_DECLARATION = re.compile(r"^[ \t]*namespace[ \t]+([A-Za-z_]\w*)", re.M)
# JSON-сериализация — инструмент языка, как System.Text.Json: её берут модели сохранений любого модуля.
LANGUAGE_NAMESPACES = {"System", "Microsoft", "Mono", "Newtonsoft"}


def project_code(path):
    # Свой игровой код Unity-проекта: без вендорских плагинов, тестов, сгенерированного и инструментов редактора.
    return path.endswith(".cs") and "Assets/" in path and not re.search(r"/(Plugins|Tests|Generated|Editor)/", path)


def top_folder(path):
    return path.split("Assets/", 1)[1].split("/")[0]


def nearby_projects(cwd):
    # Unity-проекты в папке, где лежит основная копия репозитория, кроме неё самой и её worktree. Список не задан
    # заранее: у каждого пользователя на машине свои проекты.
    common = os.path.realpath(os.path.join(cwd, run(["git", "rev-parse", "--git-common-dir"], cwd).strip()))
    folder = os.path.dirname(os.path.dirname(common))
    projects = []
    for root, folders, _ in os.walk(folder):
        if os.path.isfile(os.path.join(root, "ProjectSettings", "ProjectVersion.txt")):
            other = run(["git", "rev-parse", "--git-common-dir"], root).strip()
            if not other or os.path.realpath(os.path.join(root, other)) != common:
                projects.append(root)
            folders.clear()
        elif root[len(folder):].count(os.sep) >= 3:
            folders.clear()
        else:
            folders[:] = sorted(name for name in folders if not name.startswith(".") and name != "Library")
    return folder, projects


def sdk_root(name):
    # Производитель: Firebase и Firebase.Analytics — один SDK. Под корнем Unity живут разные пакеты, поэтому
    # для неё корень — два сегмента: Unity.Notifications, UnityEngine.Purchasing.
    parts = name.split(".")
    return ".".join(parts[:2] if parts[0] in {"Unity", "UnityEngine", "UnityEditor"} else parts[:1])


def sdk_product(name):
    # Продукт производителя: Google.Play и Google.Ads — разные интеграции.
    return ".".join(name.split(".")[:2])


def module_folder(path):
    # Папка модуля: третий уровень от Assets (Code/Meta/Firebase), у фич четвёртый (Code/Gameplay/Features/Boosters).
    parts = path.split("Assets/", 1)[1].split("/")
    return "/".join(parts[:4 if parts[2:3] == ["Features"] else 3])


def sibling_modules(products, analogs):
    # Модуль соседнего проекта на продукте SDK. Решает проект, где продукт берут чаще всего: если он разбросан
    # по модулям, это библиотека общего назначения. Модуль — папка, где лежит не меньше половины таких файлов
    # и хотя бы два файла с этим производителем: один файл с namespace движка — ещё не интеграция.
    modules = {}
    for product in products:
        users = defaultdict(list)
        for owner, path, _, names in analogs:
            if any(sdk_product(name) == product for name in names):
                users[owner].append(path)
        if not users:
            continue

        project = max(sorted(users), key=lambda owner: len(users[owner]))
        folder, count = Counter(module_folder(path) for path in users[project]).most_common(1)[0]
        members = [path for owner, path, _, names in analogs if owner == project and module_folder(path) == folder
                   and any(sdk_root(name) == sdk_root(product) for name in names)]
        if count * 2 >= len(users[project]) and len(members) >= 2:
            modules[product] = (project, folder)
    return modules


def carried_over(source, analog):
    # Файл перенесён как есть, если в нём на месте хотя бы половина значимых строк исходника: правки под проверки
    # этого проекта меняют отдельные строки, а написанный заново файл совпадает только скобками и using.
    lines = {line.strip() for line in source.splitlines()}
    meaningful = [line.strip() for line in analog.splitlines() if len(line.strip()) > 3 and not USING_DIRECTIVE.match(line)]
    return bool(meaningful) and sum(line in lines for line in meaningful) * 2 >= len(meaningful)


def fresh_products(sources, used, own_roots):
    # Продукты SDK, которых ещё нет в коде проекта: не свой код, не язык и не взятый раньше производитель.
    fresh = {}
    for path, source in sources.items():
        roots = own_roots | LANGUAGE_NAMESPACES | set(NAMESPACE_DECLARATION.findall(source))
        products = {sdk_product(name) for name in USING_DIRECTIVE.findall(source)
                    if sdk_root(name) not in used and name.split(".")[0] not in roots}
        if products:
            fresh[path] = products
    return fresh


def sibling_problems(fresh, sources, analogs):
    # SDK проходит, если коммит переносит как есть хотя бы один файл с ним из соседнего проекта: остальные файлы
    # коммита с этим SDK подключают модуль в этом проекте.
    products = sorted(set().union(*fresh.values()))
    modules = {product: module for product, module in sibling_modules(products, analogs).items()
               if not any(any(sdk_product(name) == product for name in names)
                          and os.path.basename(path) == os.path.basename(staged) and carried_over(sources[staged], text)
                          for _, path, text, names in analogs for staged in sources)}
    found = []
    for path, path_products in sorted(fresh.items()):
        missing = sorted(path_products & modules.keys())
        if missing:
            project, folder = modules[missing[0]]
            found.append(f"{path}: {', '.join(missing)} впервые в коде проекта, а в проекте {project} на нём уже есть модуль "
                         f"{folder}: перенеси его файлы как есть первым коммитом, подгонку под этот проект — вторым")
    return found


def sibling_module(cwd):
    # ARCHITECTURE_GUIDELINES.md, «Сначала существующее решение»: свой код, который впервые в проекте берёт namespace
    # стороннего SDK или пакета, начинает интеграцию. Если в Unity-проекте рядом на этом namespace уже есть модуль,
    # коммит переносит его файлы как есть, а подгонка под этот проект идёт следующим коммитом.
    staged = [path for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM", "-z"], cwd).split("\0")
              if project_code(path)]
    grep = run(["git", "grep", "-h", "-F", "using", "HEAD", "--", "*.cs", ":!*/Plugins/*"], cwd)
    used = {sdk_root(name) for name in USING_DIRECTIVE.findall(grep)}
    if not staged or not used:
        return []

    sources = {path: run(["git", "show", f":{path}"], cwd) for path in staged}
    tops = {top_folder(path) for path in staged}
    declared = re.findall(r"^HEAD:([^:\n]+):[ \t]*namespace[ \t]+([A-Za-z_]\w*)",
                          run(["git", "grep", "-F", "namespace", "HEAD", "--", "*.cs"], cwd), re.M)
    own_roots = {root for path, root in declared if project_code(path) and top_folder(path) in tops}
    fresh = fresh_products(sources, used, own_roots)
    if not fresh:
        return []

    folder, projects = nearby_projects(cwd)
    wanted = {sdk_root(product) for products in fresh.values() for product in products}
    analogs = []
    for project in projects:
        for top in sorted({top_folder(path) for path in fresh}):
            for root, _, files in os.walk(os.path.join(project, "Assets", top)):
                for name in sorted(files):
                    path = os.path.relpath(os.path.join(root, name), project).replace(os.sep, "/")
                    if not project_code(path):
                        continue

                    with open(os.path.join(root, name), encoding="utf-8", errors="replace") as file:
                        text = file.read()
                    names = {name for name in USING_DIRECTIVE.findall(text) if sdk_root(name) in wanted}
                    if names:
                        analogs.append((os.path.relpath(project, folder).split(os.sep)[0], path, text, names))
    return sibling_problems(fresh, sources, analogs)


def ecs_group_usage(lines, added):
    # OPTIONAL_ENTITAS.md: у Entity-итератора доменное имя.
    source = blank_literals("\n".join(lines))
    groups = set(re.findall(r"\bIGroup\s*<\s*(?:\w+\.)*\w*Entity\s*>\s+(\w+)\b", source))
    rules = (
        (r"\bforeach\s*\(\s*(?:\w+\.)*\w*Entity\s+_+\s+in\s+[^;{}]*?\)", False,
         "итератор Entity _/__/___: сохрани доменное имя, даже если сущность не читается"),
        (r"\bforeach\s*\(\s*var\s+_+\s+in\s+(?:this\s*\.\s*)?(\w+)"
         r"(?:\s*\.\s*(?:GetEntities\s*\([^()]*\)|AsEnumerable\s*\(\s*\)))?\s*\)", True,
         "итератор Entity _/__/___: сохрани доменное имя, даже если сущность не читается"),
    )
    for pattern, requires_group, message in rules:
        for match in re.finditer(pattern, source):
            if requires_group and match.group(1) not in groups:
                continue
            start = source.count("\n", 0, match.start()) + 1
            end = source.count("\n", 0, match.end()) + 1
            if added.intersection(range(start, end + 1)):
                yield start, message


def analytics_text_constant(lines, added, path):
    # ARCHITECTURE_GUIDELINES.md, «Границы зависимостей»: имя события, ключ и значение параметра аналитики
    # пишутся текстом в вызове; константа с именем, которое повторяет текст, только уводит от вызова.
    analytics_call = re.compile(r"Analytics|DTDUserCard|AdjustEvent")
    production = "/Tests/" not in path and "/Generated/" not in path
    for index, line in enumerate(lines):
        match = re.match(r"\s*(?:(?:public|private|protected|internal|static)\s+)*const\s+string\s+(\w+)\s*=", line)
        if not match or index + 1 not in added:
            continue
        name = match.group(1)
        usages = [other for number, other in enumerate(lines) if number != index and re.search(rf"\b{name}\b", other)]
        sender = production and "Analytics" in path and not name.endswith("FORMAT")
        if "ANALYTICS" in name or sender or production and any(analytics_call.search(usage) for usage in usages):
            yield index + 1, "текст аналитики в const: имя события, ключ и значение параметра пиши текстом в вызове"


def text_template(lines, added, path):
    # UI_HIERARCHY_GUIDELINES.md, «Текст и ссылки»: шаблон текста, который видит игрок, — сериализованное поле рядом
    # с текстом и шаблоном по умолчанию, а не константа и не интерполяция в коде.
    if "/Assets/Code/" not in "/" + path or re.search(r"/(Tests|Editor|Generated)/", path):
        return
    target = r"(?:\.text\s*=|\.SetText\s*\()\s*"
    # окна отладки игрок не видит: слова и шаблоны в них не переводят и не настраивают
    has_player_text = "Debug" not in os.path.basename(path) and any("TMP_Text" in line for line in lines)
    for number in sorted(number for number in added if number <= len(lines)):
        line = lines[number - 1]
        constant = re.search(target + r"string\.Format\(\s*[A-Z][A-Z0-9_]*\s*,", line)
        interpolated = re.search(target + r'\$"((?:[^"\\]|\\.)*)"', line)
        if constant or interpolated and re.sub(r"\{[^{}]*\}", "", interpolated.group(1)):
            yield number, "шаблон текста в коде: вынеси его в сериализованное поле рядом с текстом, шаблон — значением по умолчанию"
        elif re.search(target + r"[^;]*\.ToString\(\s*(?:\"|[A-Z][A-Z0-9_]*\s*[,)])", line):
            yield number, "формат числа в коде: вынеси его в сериализованное поле рядом с текстом, например \"{0:#,0}\" для разделителя тысяч"
        elif has_player_text and re.search(r'\bconst\s+string\s+(?:\w*FORMAT\w*\s*=|\w+\s*=\s*"[^"]*\{\d)', line):
            yield number, "формат текста константой: вынеси его в сериализованное поле рядом с текстом, как остальные форматы окон"
        elif has_player_text and re.search(target + r'"[^"]*[^\W\d_]{2}[^"]*"\s*[;)]', line):
            yield number, "слово для игрока в коде: вынеси его в LocalizedString"


def singular(word):
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("sses", "shes", "ches", "xes", "zes", "oes", "uses")):
        return word[:-2]
    return word[:-1] if word.endswith("s") and not word.endswith(("ss", "us")) else word


def camel_tail(name):
    return re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", name)[-1].lower()


def group_matchers(source):
    for match in re.finditer(r"\b(_\w+)\s*=\s*\w+\s*\.\s*GetGroup\s*\(", source):
        close = closing(source, match.end() - 1)
        matcher = source[match.end():close]
        allof = [component for _, _, components in matcher_clauses(matcher, "AllOf") for component in components]
        components = allof or ([] if "NoneOf" in matcher else re.findall(r"\w+Matcher\s*\.\s*(\w+)", matcher)[:1])
        yield match.group(1), source.count("\n", 0, match.start()) + 1, source.count("\n", 0, close) + 1, components


def ecs_group_iterators(lines, added):
    # OPTIONAL_ENTITAS.md, «Именование»: итератор — имя выборки в единственном числе. _levelAttempts с итератором
    # levelProgress называет одну сущность двумя именами. Пара вложенных обходов одной выборки называет итераторы по роли.
    source = blank_literals("\n".join(lines))
    groups = set(re.findall(r"\bIGroup\s*<\s*(?:\w+\.)*\w*Entity\s*>\s+(\w+)\b", source))
    iterators = {}
    for match in re.finditer(r"\bforeach\s*\(\s*(?:(?:\w+\.)*\w*Entity|var)\s+(\w+)\s+in\s+(?:this\s*\.\s*)?(_\w+)\b", source):
        if match.group(2) in groups:
            iterators.setdefault(match.group(2), []).append((match.group(1), source.count("\n", 0, match.start()) + 1))
    for name, uses in iterators.items():
        base = name.lstrip("_")
        if len({iterator for iterator, _ in uses}) > 1:
            continue
        for iterator, line in uses:
            if singular_words(iterator) != singular_words(base) and iterator.strip("_") and line in added:
                yield line, (f"итератор {iterator} у выборки {name}: итератор — имя выборки в единственном числе ({singular(base)}); "
                             "если перебираешь другую сущность, назови выборку по её виду")


def singular_words(name):
    return "".join(singular(word.lower()) for word in re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", name))


def data_components(code):
    found = set()
    for text in code.values():
        for match in re.finditer(r"\bclass\s+(\w+)\s*:\s*[^{;]*\bI\w*Component\b[^{;]*\{([^{}]*)\}", blank_literals(text)):
            if re.search(r"\bpublic\s+[\w<>\[\],.? ]+\s+\w+\s*[;=]", match.group(2)):
                found.add(match.group(1))
    return found


def record_component_problems(code, changed):
    # OPTIONAL_ENTITAS.md, «Канон именования»: значение компонента — один факт. Компонент, чей Value — свой класс или
    # структура из нескольких полей, хранит запись: её раскладывают на компоненты, и в запросе тоже. Запись допустима
    # только элементом списка (List<BroomMove>, List<EffectSetup>), поэтому списки и массивы не проверяются, как и view.
    records = {}
    for text in code.values():
        source = blank_literals(text)
        for match in re.finditer(r"\b(?:class|struct)\s+(\w+)\b([^{;]*)\{", source):
            if re.search(r"\bI\w*Component\b|MonoBehaviour|ScriptableObject", match.group(2)):
                continue
            body = source[match.end():block_end(source, match.end())]
            fields = re.findall(r"\bpublic\s+(?!static\b|const\b|override\b|virtual\b|abstract\b)[\w.<>\[\],? ]+?\s+\w+\s*(?:;|=|\{\s*get)", body)
            records.setdefault(match.group(1), len(fields))
    for path, added in changed.items():
        source = blank_literals(code[path])
        for match in re.finditer(r"\bclass\s+(\w+)\s*:[^{]*\bI\w*Component\b[^{]*\{\s*public\s+([\w.]+)\??\s+Value\s*;", source):
            start, end = source.count("\n", 0, match.start()) + 1, source.count("\n", 0, match.end()) + 1
            record = match.group(2).split(".")[-1]
            if records.get(record, 0) >= 2 and added.intersection(range(start, end + 1)):
                yield path, start, (f"{match.group(1)} хранит запись {record} из {records[record]} полей: каждый факт сделай своим "
                                    "компонентом, запись допустима только элементом списка")


def marker_components(code):
    found = set()
    for text in code.values():
        for match in re.finditer(r"\bclass\s+(\w+)\s*:\s*[^{;]*\bI\w*Component\b[^{;]*\{([^{}]*)\}", blank_literals(text)):
            if not re.search(r"\bpublic\s+[\w<>\[\],.? ]+\s+\w+\s*[;=]", match.group(2)):
                found.add(match.group(1))
    return found


def named_marker(name, components, markers):
    # Самый длинный хвост имени выборки, который назван маркером: _coinUnlocks -> CoinUnlock, _unlockedSlots -> Slot.
    # Хвост, которым заканчивается компонент матчера, закрывает проверку: имя опирается на матчер, в том числе на
    # частный вид (_effects по HealEffect, _boltArmaments по BouncingVegetableBoltArmament).
    words = [word[:1].upper() + word[1:] for word in re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", name.lstrip("_"))]
    for index in range(len(words)):
        tail = "".join(words[index:])
        single = "".join(words[index:-1]) + singular(words[-1])
        if any(component.endswith((tail, single)) for component in components):
            return None
        if single in markers:
            return single
    return None


def group_kind_problems(code, changed):
    # OPTIONAL_ENTITAS.md, «Именование»: выборку называют по виду сущности — первому компоненту матчера. Компонент
    # с данными, который система читает или требует, имя не меняет: AllOf(LevelProgress, LevelAttempt) — это
    # _levelProgress, а не _levelAttempts. Уточнение-состояние перед видом (_animatingSlots) решается на ревью.
    # Имя, которое называет маркер, обязано найти его в матчере: _coins по AllOf(ParentSlotId) держится на совпадении
    # данных, а не на виде, и подхватит сущность другого вида, которой повесят тот же компонент.
    data = data_components(code)
    markers = marker_components(code)
    for path, added in changed.items():
        for name, start, end, components in group_matchers(blank_literals(code[path])):
            if not components or not added.intersection(range(start, end + 1)):
                continue
            absent = named_marker(name, components, markers)
            if absent:
                yield path, start, (f"выборка {name} названа по {absent}, а в матчере его нет: вид сущности ставь первым в AllOf, "
                                    f"даже если выборку уже сужает компонент с данными, иначе назови выборку по виду из матчера "
                                    f"(OPTIONAL_ENTITAS.md, «Канон именования», поле группы)")
                continue
            word = singular(name.lstrip("_")).lower()
            kind = components[0]
            if word.endswith((singular(camel_tail(kind)), kind.lower())):
                continue
            named_by = [component for component in components[1:] if component in data and word.endswith(singular(camel_tail(component)))]
            if named_by:
                yield path, start, (f"выборка {name} названа по компоненту данных {named_by[0]}, а сущность в ней — {kind}: называй выборку "
                                    f"по виду сущности, данные, которые система читает, имя не меняют")


METHOD_HEAD = re.compile(r"^[ \t]*(?:\[[^\]\n]*\]\s*)*(?P<modifiers>(?:(?:public|private|protected|internal|static|override|virtual|"
                         r"abstract|async|sealed|new|partial|unsafe|extern)\s+)+)(?P<type>[\w.<>,\[\]?() ]+?)\s+(?P<name>\w+)\s*"
                         r"(?:<[^>\n]*>)?\s*\(", re.M)
BRANCHING = re.compile(r"\b(?:if|else|for|foreach|while|do|switch|try|catch|return|yield|throw|lock|using|goto)\b|=>|\?(?!\.)")
EXECUTE_LIMIT = 30
GUIDE_WIDTH = 120
WRAP_WIDTH = 140


def method_spans(text):
    # Методы с телом в тексте без литералов: имя, модификаторы, тип, строка объявления, строки скобок тела и само тело.
    for match in METHOD_HEAD.finditer(text):
        if match["type"].strip() in ("class", "struct", "interface", "record", "enum", "delegate", "event", "return", "new", "else"):
            continue
        parameters_end = closing(text, match.end() - 1)
        head = re.match(r"[^{;=]*?(?=\{|;|=>)", text[parameters_end + 1:])
        if not head:
            continue
        start = parameters_end + 1 + head.end()
        if text.startswith(";", start):
            continue
        expression = text.startswith("=>", start)
        end = text.find(";", start) if expression else block_end(text, start + 1)
        yield {"name": match["name"], "modifiers": match["modifiers"].split(), "type": match["type"].strip(),
               "declaration": text.count("\n", 0, match.start("name")) + 1, "opening": text.count("\n", 0, start) + 1,
               "closing": text.count("\n", 0, end) + 1, "body": text[start + (2 if expression else 1):end], "expression": expression}


def execute_lengths(source):
    return [method["closing"] - method["opening"] - 1 for method in method_spans(blank_literals(source))
            if method["name"] == "Execute" and not method["expression"]]


CLASS_HEAD = re.compile(r"^\s*(?:\[[^\]]*\]\s*)*(?:(?:public|internal|private|protected|abstract|sealed|static|partial)\s+)*"
                        r"class\s+(\w+)(?:<[^>{]*>)?\s*(?::\s*([\w.]+))?", re.M)


def class_bases(source):
    return {name: base.split(".")[-1] for name, base in CLASS_HEAD.findall(blank_literals(source))}


def dropped_base_class(cwd):
    # ARCHITECTURE_GUIDELINES.md, «Сначала существующее решение»: новый случай ставят рядом с принятым устройством, а само
    # устройство остаётся. Ловит класс, с которого правка сняла базовый класс проекта. Наследник прежнего базового проходит.
    approved, found = approvals(cwd, "base-classes"), []
    revisions = [revision for revision in ("HEAD", merge_head(cwd)) if revision]

    def ancestors(name):
        chain = []
        while name and name not in chain:
            chain.append(name)
            files = run(["git", "grep", "--cached", "-l", "-w", f"class {name}", "--", "*.cs"], cwd).splitlines()
            name = next(filter(None, (class_bases(run(["git", "show", f":{file}"], cwd)).get(name) for file in files)), "")
        return chain

    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=M"], cwd).split():
        if not path.endswith(".cs") or any(part in f"/{path}" for part in CODE_EXCLUDES):
            continue
        source = run(["git", "show", f":{path}"], cwd)
        before = [class_bases(run(["git", "show", f"{revision}:{path}"], cwd)) for revision in revisions]
        for name, base in class_bases(source).items():
            old = before[0].get(name)
            if (not old or name in approved or re.match(r"I[A-Z]", old) or any(bases.get(name) == base for bases in before)
                    or old in ancestors(base) or not run(["git", "grep", "--cached", "-l", "-w", f"class {old}", "--", "*.cs"], cwd)):
                continue
            number = next(i for i, line in enumerate(source.split("\n"), 1) if re.search(rf"\bclass {name}\b", line))
            found.append(f"{path}:{number}: {name} больше не наследует {old}: новый случай ставь отдельным шагом рядом, а принятое "
                         f"устройство оставь как было. Если без этого нельзя, сначала спроси владельца, а после согласия запиши его: "
                         f"`python3 -B {shlex.quote(os.path.realpath(__file__))} --approve-base {name} \"владелец согласился, потому что …\"`")
    return found


def execute_length(cwd):
    # OPTIONAL_ENTITAS.md, «Системы»: тело Execute — не больше 30 строк, считая пустые строки и внутренние скобки.
    # Ловит Execute, который правка удлинила сверх предела или создала таким; прежняя длина, которую правка не растит, не мешает.
    found, merging = [], merge_head(cwd)
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).split():
        if not path.endswith("System.cs") or any(part in f"/{path}" for part in CODE_EXCLUDES):
            continue
        before = [length for revision in ("HEAD", merging) if revision
                  for length in execute_lengths(run(["git", "show", f"{revision}:{path}"], cwd))]
        for method in method_spans(blank_literals(run(["git", "show", f":{path}"], cwd))):
            length = method["closing"] - method["opening"] - 1
            if method["name"] != "Execute" or method["expression"] or length <= EXECUTE_LIMIT or before and length <= max(before):
                continue
            grown = f"было {max(before)}" if before else "новый"
            found.append(f"{path}:{method['declaration']}: Execute — {length} строк тела ({grown}), предел {EXECUTE_LIMIT}: сначала убери "
                         "лишнее — проверку без сценария, переменную-синоним, перенос, — затем вынеси шаг с собственным решением; "
                         "обёртку ради длины не вводи")
    return found


def one_line_wrapper(lines, added, path):
    # CODE_STYLE.md, «Методы»: однострочный метод, который вызывается в одном месте, не заводят — вызов пишется на месте.
    # Многострочная цепочка создания сущности остаётся шагом, привязки инсталлеров — их форма.
    if any(part in f"/{path}" for part in CODE_EXCLUDES) or path.endswith("Installer.cs"):
        return
    text = blank_literals("\n".join(lines))
    spans = list(method_spans(text))
    names = Counter(method["name"] for method in spans)
    for method in spans:
        body = method["body"].strip()
        if ("private" not in method["modifiers"] or method["type"] != "void" or names[method["name"]] > 1 or "\n" in body
                or body.count(";") > 1 or BRANCHING.search(body)):
            continue
        uses = [use.start() for use in re.finditer(rf"\b{method['name']}\b", text) if text.count("\n", 0, use.start()) + 1 != method["declaration"]]
        if len(uses) != 1 or not re.match(rf"{method['name']}\s*\(", text[uses[0]:]):
            continue
        call = text.count("\n", 0, uses[0]) + 1
        if call in added or added.intersection(range(method["declaration"], method["closing"] + 1)):
            yield method["declaration"], f"{method['name']} — однострочный метод с одним вызовом (строка {call}): пиши вызов на месте"


FOREACH_HEAD = re.compile(r"\bforeach\s*\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)")
GUARD = re.compile(r"\bif\s*\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)\s*(?:(?:continue|return)\s*;|\{\s*(?:continue|return)\s*;\s*\})(?!\s*else\b)")
DECISION = re.compile(r"\b(?:if|for|foreach|while|switch)\b|&&|\|\|")
SYSTEM_ENTRIES = {"Execute", "Initialize", "Cleanup", "TearDown"}


def only_instruction(work, call):
    # Одна инструкция, та же инструкция под условием без else или вызов, результат которого следующая строка сразу отдаёт дальше.
    instructions = [part.strip() for part in re.split(r"[;{}]", work) if part.strip()]
    if not instructions or re.search(r"\belse\b", work) or not call.search(instructions[0]):
        return False
    result = re.match(r"[\w<>\[\], .?]+?\s(\w+)\s*=(?!=)", instructions[0])
    return len(instructions) == 1 or len(instructions) == 2 and bool(
        re.match(r"if\s*\(", instructions[0]) or result and re.search(rf"\b{result[1]}\b", instructions[1]))


def hidden_system_work(lines, added, path):
    # CODE_STYLE.md, «Методы»: вся работа метода — не шаг. Если в Execute остались обход, пропуск лишних сущностей и одно действие
    # с вызовом приватного метода, который зовут один раз, а выборки, развилки или составное условие лежат в нём, сценарий спрятан.
    if not path.endswith("System.cs") or any(part in f"/{path}" for part in CODE_EXCLUDES):
        return
    text = blank_literals("\n".join(lines))
    spans = list(method_spans(text))
    for entry in spans:
        if entry["name"] not in SYSTEM_ENTRIES:
            continue
        work = GUARD.sub(" ", FOREACH_HEAD.sub(" ", entry["body"]))
        for method in spans:
            if ("private" not in method["modifiers"] or not DECISION.search(method["body"])
                    or len(re.findall(rf"\b{method['name']}\b", text)) != 2
                    or not only_instruction(work, re.compile(rf"\b{method['name']}\s*\("))):
                continue
            if added.intersection([*range(entry["declaration"], entry["closing"] + 1), *range(method["declaration"], method["closing"] + 1)]):
                yield entry["declaration"], (f"вся работа {entry['name']} лежит в {method['name']}: перенеси её в {entry['name']}, "
                                             "методом оставь только расчёт со своим вопросом")


LIFECYCLE_METHODS = {"Initialize", "SubscribeUpdates", "Start", "OnEnable", "CleanUp", "OnDestroy", "OnDisable", "Dispose"}
SUBSCRIPTION = re.compile(r"^[ \t]*(?P<event>[\w.\[\]()]+)[ \t]*(?P<sign>[+-])=[ \t]*(?P<handler>\w+);", re.M)


def split_lifecycle_pair(lines, added, path):
    # CODE_STYLE.md, «Методы»: подготовка и снятие читаются парой. Если снятие написано прямо в методе жизненного цикла,
    # подготовка тоже пишется прямо в нём, а не в методе с одним вызовом, и наоборот.
    if any(part in f"/{path}" for part in CODE_EXCLUDES):
        return
    text = blank_literals("\n".join(lines))
    spans = list(method_spans(text))
    names = Counter(method["name"] for method in spans)
    direct, helped = defaultdict(set), defaultdict(list)
    for method in spans:
        subscriptions = {(found["event"], found["handler"], found["sign"]) for found in SUBSCRIPTION.finditer(method["body"])}
        if method["name"] in LIFECYCLE_METHODS:
            for event, handler, sign in subscriptions:
                direct[event, handler, sign].add(method["name"])
            continue

        if "private" not in method["modifiers"] or method["type"] != "void" or names[method["name"]] > 1 or BRANCHING.search(method["body"]):
            continue

        uses = [use.start() for use in re.finditer(rf"\b{method['name']}\b", text) if text.count("\n", 0, use.start()) + 1 != method["declaration"]]
        if len(uses) != 1 or not re.match(rf"{method['name']}\s*\(", text[uses[0]:]):
            continue

        call = text.count("\n", 0, uses[0]) + 1
        caller = next((owner for owner in spans if owner["name"] in LIFECYCLE_METHODS and owner["declaration"] < call < owner["closing"]), None)
        if caller and (call in added or added.intersection(range(method["declaration"], method["closing"] + 1))):
            helped[method["declaration"], method["name"], caller["name"]].extend(subscriptions)
    for (declaration, name, caller), subscriptions in helped.items():
        for event, handler, sign in sorted(subscriptions):
            pair = direct.get((event, handler, "-" if sign == "+" else "+"))
            if pair:
                yield declaration, (f"{name} вызывается один раз из {caller}, а пара к {event} {sign}= {handler} написана прямо в "
                                    f"{sorted(pair)[0]}: пиши эти строки в теле {caller}, чтобы подготовка и снятие читались рядом")
                break


CONDITION_HEAD = re.compile(r"^[ \t]*(?:\}\s*)?(?P<head>(?:else\s+)?(?:if|while))\s*\(", re.M)
BOOL_RELAY = re.compile(r"^[ \t]*bool\s+(?P<name>\w+)\s*=\s*(?P<value>[^;{}]+);[ \t]*\n[ \t]*(?P<head>if)\s*\(\s*(?P<negation>!?)\s*(?P=name)\s*\)", re.M)
STATEMENT_KEYWORD = re.compile(r"(?:if|else|for|foreach|while|do|switch|using|lock|fixed|try|catch|finally|case|default|checked|unchecked|get|set)\b")
SIGNATURE_HEAD = re.compile(r"(?!(?:return|await|throw|new|yield)\b)(?:[\w.<>\[\],?]+\s+)+\w+\s*(?:<[^>]*>)?\s*\(")


def needless_wrap(lines, added):
    # CODE_STYLE.md, «Форматирование» и «Методы»: условие, вызов и присваивание, которые с отступом помещаются в направляющую
    # 120 символов, пишутся одной строкой; до 140 одной строкой можно. bool-переменная, которая только переносит перенесённый
    # вызов в следующий if, не заводится: условие с вызовом помещается в 140 — вызов идёт в условие, длиннее — вызов сокращают.
    text = re.sub(r'(?P<raw>"{3,})[\s\S]*?(?P=raw)|@"(?:""|[^"])*"|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*|/\*[\s\S]*?\*/',
                  lambda match: re.sub(r"[^\n]", "#" if match.group().startswith("/") or "\n" in match.group() else "x", match.group()), "\n".join(lines))

    def line_of(position):
        return text.count("\n", 0, position) + 1

    def prefix(start):
        return start - text.rfind("\n", 0, start) - 1

    def joined(start, end):
        return re.sub(r"(?<=[(\[]) | (?=[)\]])", "", re.sub(r"\s*\n\s*", " ", text[start:end].strip()))

    def one_line(start, end):
        return prefix(start) + len(joined(start, end))

    for match in CONDITION_HEAD.finditer(text):
        opening = match.end() - 1
        end = closing(text, opening)
        condition = text[opening:end + 1]
        if line_of(opening) == line_of(end) or "=>" in condition or "{" in condition or "#" in condition:
            continue
        length = one_line(match.start("head"), end + 1)
        if length <= GUIDE_WIDTH and added.intersection(range(line_of(opening), line_of(end) + 1)):
            yield line_of(opening), f"условие помещается в строку: одной строкой {length} символов, направляющая {GUIDE_WIDTH}"
    depth, start = 0, 0
    for index, character in enumerate(text):
        depth += {"(": 1, "[": 1, ")": -1, "]": -1}.get(character, 0)
        if character in "{}" and not depth:
            start = index + 1
        if character != ";" or depth:
            continue
        statement_start, start = start, index + 1
        while keyword := STATEMENT_KEYWORD.match(text[statement_start:index].lstrip()):
            statement_start += len(text[statement_start:index]) - len(text[statement_start:index].lstrip())
            header = text.find("(", statement_start, index)
            if keyword[0] in ("if", "while", "for", "foreach", "using", "lock", "fixed") and header >= 0:
                statement_start = closing(text, header) + 1
            elif keyword[0] in ("case", "default"):
                statement_start = text.find(":", statement_start) + 1
            elif keyword[0] == "else":
                statement_start += keyword.end()
            else:
                break
        statement_start += len(text[statement_start:index]) - len(text[statement_start:index].lstrip())
        statement = text[statement_start:index + 1]
        parts = statement.split("\n")
        if (len(parts) < 2 or "=>" in statement or re.search(r"[#{}]", statement) or STATEMENT_KEYWORD.match(statement)
                or SIGNATURE_HEAD.match(statement) and "=" not in statement.split("(")[0]
                or any(part.strip().startswith("[") for part in parts)
                or any(part.strip().startswith((".", "?", ":", "+", "&&", "||")) for part in parts[1:])
                or any(part.rstrip().endswith(("&&", "||", "+", "?", ":", "??")) for part in parts[:-1])
                or not added.intersection(range(line_of(statement_start), line_of(index) + 1))):
            continue
        length = one_line(statement_start, index + 1)
        if length <= GUIDE_WIDTH:
            yield line_of(statement_start), f"перенос не нужен: одной строкой {length} символов, направляющая {GUIDE_WIDTH}"
    for match in BOOL_RELAY.finditer(text):
        value = match["value"]
        top = top_level_expression(value) or "?"
        if ("\n" not in value.strip() or "#" in value or len(re.findall(rf"\b{match['name']}\b", text)) != 2
                or match["negation"] and re.search(r"&&|\|\||[=!<>]=|[<>?]|\bis\b|\bas\b", top)):
            continue
        length = prefix(match.start("head")) + len(f"if ({match['negation']}{joined(match.start('value'), match.end('value'))})")
        if not added.intersection(range(line_of(match.start()), line_of(match.end()) + 1)):
            continue
        if length <= WRAP_WIDTH:
            yield line_of(match.start()), (f"{match['name']} только переносит перенесённый вызов в if: пиши вызов в условии, одной "
                                           f"строкой {length} символов, допуск {WRAP_WIDTH}")
        elif re.fullmatch(r"\s*(?:await\s+)?[\w.?]+(?:<[\w<>,.? ]*>)?\s*\(\s*\)\s*", top):
            yield line_of(match.start()), (f"{match['name']} только переносит перенесённый вызов в if, а хвост вызова висит перед "
                                           f"блоком: сократи вызов, чтобы условие с ним уместилось в {WRAP_WIDTH} (сейчас {length})")


CHECKS = (jump_spacing, config_extension, component_name, expression_wrapping, request_before_save,
          single_return_getter, awake_method, inline_member_condition, inserted_in_list, component_value_initializer, component_record,
          serialized_property_order, dialogue_lifecycle, mono_lifecycle_order, dialogue_lifecycle_order, override_base_first, ecs_group_usage,
          ecs_group_iterators, expression_body_line, needless_wrap, component_context, split_guard,
          header_after_assignment, component_transform)
PATH_CHECKS = (refresh_method_name, progress_data_default, update_toggle_name, condition_threshold_name, unity_time, self_update, animator_lifecycle, anyof_matcher, analytics_text_constant, one_line_wrapper, split_lifecycle_pair, hidden_system_work,
               purchase_word, text_template, duration_fraction, emit_method_name, entity_creation_name, tween_timer,
               tween_final_callback, tween_lifetime_call, indexed_element_call, tween_manual_update,
               curtain_plugin_component, curtain_plugin_asset_path, tween_insert_callback, system_collection_field, switch_arm_empty,
               view_audio_source, window_factory_bypass, window_type_in_infrastructure, foreign_window_close,
               flow_window_in_system, cancellation_source_name, playing_behaviour_name)


VOCABULARY_EXCLUDES = [":!*/Generated/*", ":!*/Tests/*", ":!*/Editor/*", ":!*/Plugins/*"]


def stem(word):
    word = word.lower()
    for suffix in ("ing", "ed", "es", "s", "e"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[:-len(suffix)]
    return word


def camel_words(name):
    return re.findall(r"[A-Z]+(?=[A-Z][a-z]|\d|\b)|[A-Z]?[a-z]+|\d+", name)


def approvals_path(cwd, kind):
    return os.path.join(cwd, run(["git", "rev-parse", "--git-common-dir"], cwd).strip(), f"approved-{kind}.json")


def approvals(cwd, kind):
    try:
        return json.load(open(approvals_path(cwd, kind), encoding="utf-8"))
    except (OSError, ValueError):
        return []


def approved_words(cwd):
    return set(approvals(cwd, "type-words"))


def approve_words(words, cwd):
    approved = approved_words(cwd) | {stem(word) for word in words}
    json.dump(sorted(approved), open(approvals_path(cwd, "type-words"), "w", encoding="utf-8"), indent=1)
    print("Одобрены слова: " + ", ".join(words))


def approve(kind, name, reason, cwd):
    approved = dict(approvals(cwd, kind)) | {name: reason}
    json.dump(approved, open(approvals_path(cwd, kind), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"Записано, зачем нужно {name}: {reason}")


def new_type_words(cwd):
    # CODE_STYLE.md, «Перед тем как назвать…»: слово в имени нового типа берут из модуля, MonoBehaviour фичи или того,
    # что видит игрок. Слова нет в коде проекта до коммита — оно новое: источник находит и одобряет ассистент, владельца не спрашивают.
    # В первом коммите репозитория словаря ещё нет, сверять не с чем.
    if not run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd).strip():
        return []
    revisions = ["HEAD"] + ([merge_head(cwd)] if merge_head(cwd) else [])
    identifiers = "\n".join(run(["git", "grep", "-h", "-o", "-I", "-E", "[A-Za-z][A-Za-z0-9_]*", revision, "--", "*.cs"] + VOCABULARY_EXCLUDES, cwd)
                            for revision in revisions)
    vocabulary = {stem(word) for identifier in set(identifiers.split()) for word in camel_words(identifier)}
    vocabulary |= approved_words(cwd)
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).split():
        if not path.endswith(".cs") or any(part in path for part in ("/Generated/", "/Tests/", "/Editor/")):
            continue
        lines = run(["git", "show", f":{path}"], cwd).split("\n")
        for number in sorted(added_lines(cwd, path)):
            match = number <= len(lines) and re.search(r"\b(?:class|struct|enum|interface)\s+(\w+)", lines[number - 1])
            if not match:
                continue
            words = [word for word in camel_words(match.group(1)) if not word.isdigit() and stem(word) not in vocabulary]
            if words:
                found.append(f"{path}:{number}: новое слово {', '.join(words)} в имени {match.group(1)}: возьми слово из модуля, "
                             f"его SDK, MonoBehaviour или того, что видит игрок. Источник нашёлся — одобри сам из папки проекта: "
                             f"`python3 -B {shlex.quote(os.path.realpath(__file__))} --approve-word {' '.join(words)}`, "
                             f"нет — переименуй. Владельца об отдельном слове не спрашивай")
    return found


SAVED_COMPONENT = re.compile(r"\bclass\s+(\w+)\s*:\s*ISavedComponent\b")
SAVED_FIELD = re.compile(r"\s*(?:\[[^\]]*\]\s*)*public\s+(?!(?:const|static|event|class|struct|enum|delegate)\b)"
                         r"[\w<>?,\[\]. ]+?\s+(\w+)\s*(?:[;{]|=(?!>))")


def saved_fields(source):
    # Имя поля данных прогресса и его ключ в сейве: под тем же ключом лежит то же данное, как бы поле ни называлось.
    fields = {}
    for number, line in enumerate(source.split("\n"), 1):
        match = SAVED_FIELD.match(line)
        if match and not re.search(r"\b(?:JsonIgnore|NonSerialized)\b", line):
            key = re.search(r'JsonProperty\("([^"]+)"', line)
            fields[number] = (match.group(1), key.group(1) if key else match.group(1))
    return fields


def saved_data(cwd):
    # ARCHITECTURE_GUIDELINES.md, «Сохранение состояния сущностей»: новое данное в сейве заводят, только когда видимое игроку
    # не выводится из уже сохранённого. Новый класс данных проверяется там, где на него ссылается поле или компонент сейва.
    revisions = [revision for revision in ("HEAD", "MERGE_HEAD", "refs/remotes/origin/HEAD")
                 if run(["git", "rev-parse", "-q", "--verify", revision], cwd).strip()]
    if "HEAD" not in revisions:
        return []
    saved = "\n".join(run(["git", "grep", "-h", "ISavedComponent", revision, "--", "*.cs"], cwd) for revision in revisions)
    saved_components = dict.fromkeys(SAVED_COMPONENT.findall(saved))
    approved = approvals(cwd, "saved-data")
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).split():
        if not path.endswith(".cs") or any(part in path for part in ("/Generated/", "/Tests/", "/Editor/")):
            continue
        source = run(["git", "show", f":{path}"], cwd)
        lines = source.split("\n")
        added = added_lines(cwd, path)
        previous = [run(["git", "show", f"{revision}:{path}"], cwd) for revision in revisions]
        new = {}
        for number in added:
            component = number <= len(lines) and SAVED_COMPONENT.search(lines[number - 1])
            if component and component.group(1) not in saved_components:
                nearby = dict.fromkeys(name for old in previous for name in SAVED_COMPONENT.findall(old))
                new[number] = component.group(1), nearby or saved_components
        if "/Progress/Data/" in path and any(previous):
            known = {name: key for old in previous for name, key in saved_fields(old).values()}
            for number, (name, key) in saved_fields(source).items():
                if number in added and name not in known and key not in known.values():
                    new[number] = name, known
        for number, (name, nearby) in sorted(new.items()):
            if name not in approved:
                found.append(f"{path}:{number}: новое данное в сейве {name}. Рядом уже сохраняется: {', '.join(nearby) or 'ничего'}. "
                             f"Скажи одной фразой, что видит игрок, и выведи это из уже сохранённого: вывелось — данное не заводи. "
                             f"Не выводится — запиши почему из папки проекта: `python3 -B {shlex.quote(os.path.realpath(__file__))} "
                             f"--approve-saved {name} \"игрок видит …, не выводится, потому что …\"` и назови его владельцу одной строкой. "
                             f"Просьба карточки ГД — не причина")
    return found


def saved_key(cwd):
    # ARCHITECTURE_GUIDELINES.md, «Сохранение состояния сущностей»: каждое слово имени поля даёт ключу сейва свою первую букву.
    # Проверяется только новый ключ: поле под прежним ключом и перенесённая пара «имя — ключ» молчат.
    paths = [path for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).split()
             if path.endswith(".cs") and "/Progress/Data/" in path]
    if not paths:
        return []
    revisions = [revision for revision in ("HEAD", "MERGE_HEAD", "refs/remotes/origin/HEAD")
                 if run(["git", "rev-parse", "-q", "--verify", revision], cwd).strip()]
    known = {pair for revision in revisions
             for pair in saved_fields(run(["git", "grep", "-h", "JsonProperty", revision, "--", "*/Progress/Data/*.cs"], cwd)).values()}
    found = []
    for path in paths:
        added = added_lines(cwd, path)
        previous = {key for revision in revisions for _, key in saved_fields(run(["git", "show", f"{revision}:{path}"], cwd)).values()}
        for number, (name, key) in saved_fields(run(["git", "show", f":{path}"], cwd)).items():
            if number not in added or key == name or key in previous or (name, key) in known:
                continue
            words = camel_words(name)
            starts = "".join("(?:" + "|".join(word[:end] for end in range(len(word), 0, -1)) + ")" for word in words)
            if not re.fullmatch(starts, key, re.I):
                found.append(f"{path}:{number}: ключ «{key}» поля {name} собран не из всех слов имени: по первым буквам это "
                             f"«{''.join(word[0] for word in words).lower()}», при совпадении с соседним ключом добавь следующую букву "
                             f"отличающегося слова. Исправь сейчас: после первой сборки замена ключа — это перевод сохранений")
    return found


CONSTANT = re.compile(r"\b(?:const\s+[\w.]+|static\s+readonly\s+(?:int|float|double|long|string|Vector[234]|Color(?:32)?|TimeSpan))\s+(\w+)\s*=\s*(?!Shader\.|Animator\.)\S")
FIXED_CONSTANT = re.compile(r"_(?:PATH|KEY|ID|SCENE_NAME)$|^NO_|_IN_(?:SECOND|MINUTE|HOUR|DAY)$|^FULL_PERCENT$")


def new_constant(cwd):
    # CODE_STYLE.md, «Поля и свойства»: константа — последний выбор. Без вопросов проходит то, чего в редакторе не правят:
    # путь, ключ, id, имя сцены, отметка «нет», единицы времени, 100 % и id параметров шейдера и аниматора. `static readonly`
    # с готовым значением — та же константа. Имя, которое в коде уже было, — не новая константа.
    if not run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd).strip():
        return []
    approved = approvals(cwd, "constants")
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).split():
        if not path.endswith(".cs") or "/Assets/Code/" not in "/" + path or any(part in path for part in ("/Generated/", "/Tests/", "/Editor/")):
            continue
        lines = run(["git", "show", f":{path}"], cwd).split("\n")
        for number in sorted(added_lines(cwd, path)):
            constant = number <= len(lines) and CONSTANT.search(lines[number - 1])
            name = constant and constant.group(1)
            if not name or FIXED_CONSTANT.search(name) or name in approved:
                continue
            if run(["git", "grep", "-l", "-E", rf"(const|static readonly) +[A-Za-z0-9.]+ +{name} *=", "HEAD", "--", "*.cs"], cwd):
                continue
            found.append(f"{path}:{number}: новая константа {name}: константа — последний выбор. Захочет ли кто-нибудь подправить это "
                         f"в редакторе? Тогда это поле или конфиг, а текст для игрока — LocalizedString. Есть ли это в языке или движке? "
                         f"Тогда бери готовое. Дважды «нет» — запиши почему из папки проекта: "
                         f"`python3 -B {shlex.quote(os.path.realpath(__file__))} --approve-const {name} \"никто не подправит, потому что …\"`")
    return found


def nested_feature(cwd):
    # OPTIONAL_ENTITAS.md, «Состав и порядок фич»: фичи добавляет только корневая фича, которую создаёт состояние;
    # фича модуля содержит только системы.
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).split():
        if not path.endswith("Feature.cs") or any(part in path for part in ("/Generated/", "/Tests/")):
            continue
        lines = run(["git", "show", f":{path}"], cwd).split("\n")
        owner = next((m.group(1) for m in (re.search(r"class (\w+Feature)\s*:\s*Feature\b", line) for line in lines) if m), None)
        if not owner:
            continue
        creations = run(["git", "grep", "--cached", "-h", f"Create<{owner}>(", "--", "*.cs", ":!*/Tests/*"], cwd).splitlines()
        if any("Add(" not in line for line in creations):
            continue
        for number in sorted(added_lines(cwd, path)):
            match = number <= len(lines) and re.search(r"Create<(\w+Feature)>\(", lines[number - 1])
            if match:
                found.append(f"{path}:{number}: фича {match.group(1)} внутри фичи модуля {owner}: регистрируй её в корневой фиче, рядом, в нужной фазе")
    return found


FEATURE_TYPE = re.compile(r"\b([A-Z]\w*Feature)\b")
FEATURE_CREATION = re.compile(r"\b(?:Create<|new )([A-Z]\w*Feature)(?:>\(|\()")
FEATURE_MEMBER = re.compile(r"^\s*(?:private|protected|internal|public)\b[^(=]*?\b([A-Z]\w*Feature)\s+\w+\s*[;={]")
FEATURE_BODY = re.compile(r"\boverride\s+(?:async\s+)?void\s+(Initialize|Execute|Cleanup|TearDown)\b")


def feature_owner(cwd):
    # OPTIONAL_ENTITAS.md, «Состав и порядок фич»: система фичу не создаёт, не хранит и не прогоняет, поэтому любая фича
    # в её файле лишняя. Сервис создаёт фичу на время одного прогона и полем не держит. Остальные классы, кроме состояний
    # игры и списков фич, фичи не создают. Сама фича — только список систем, своего Execute у неё нет. Список из одной
    # другой фичи — лишняя обёртка: второе имя у того же набора.
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AMR"], cwd).split():
        if not path.endswith(".cs") or path.endswith("State.cs") or any(part in f"/{path}" for part in CODE_EXCLUDES):
            continue
        lines = blank_literals(run(["git", "show", f":{path}"], cwd)).split("\n")
        system, service = path.endswith("System.cs"), path.endswith("Service.cs")
        parts = [(number, part) for number, line in enumerate(lines, 1) for part in re.findall(r"\bAdd\(\s*\w+\.Create<(\w+)>", line)]
        if path.endswith("Feature.cs") and len(parts) == 1 and parts[0][1].endswith("Feature"):
            found.append(f"{path}:{parts[0][0]}: в списке одна строка, и это {parts[0][1]}: обёртка лишняя, создавай {parts[0][1]} напрямую")
        for number in sorted(added_lines(cwd, path)):
            line = lines[number - 1] if number <= len(lines) else ""
            if path.endswith("Feature.cs"):
                match = FEATURE_BODY.search(line)
                if match:
                    found.append(f"{path}:{number}: у фичи своё тело {match.group(1)}: фича — только список систем, новый шаг "
                                 f"кадра — система в этом списке")
                continue
            owned = FEATURE_TYPE if system else FEATURE_MEMBER if service else FEATURE_CREATION
            match = not re.match(r"\s*(?:using|namespace)\b", line) and owned.search(line)
            if match:
                found.append(f"{path}:{number}: {match.group(1)} " + (
                    "внутри системы: система фичу не создаёт, не хранит и не прогоняет, для кадра это один шаг" if system else
                    "хранится в сервисе: создай её перед прогоном и убери сразу после" if service else
                    "создаётся вне состояния игры: фичу создаёт состояние, корневая фича через Add или сервис на время прогона"))
    return found


def foreign_domain_feature(cwd):
    # OPTIONAL_ENTITAS.md, «Состав и порядок фич»: фича модуля стоит в корневой фиче своего домена, Meta или Gameplay.
    def domain(namespace):
        return next((part for part in namespace.split(".") if part in ("Gameplay", "Meta")), None)

    def namespace_of(source):
        match = re.search(r"^\s*namespace ([\w.]+)", source, re.M)
        return match.group(1) if match else ""

    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).split():
        if not path.endswith("Feature.cs") or any(part in path for part in ("/Generated/", "/Tests/")):
            continue
        source = run(["git", "show", f":{path}"], cwd)
        lines, own = source.split("\n"), namespace_of(source)
        parts = own.split(".")
        visible = set(re.findall(r"^\s*using ([\w.]+);", source, re.M)) | {".".join(parts[:size]) for size in range(1, len(parts) + 1)}
        for number in sorted(added_lines(cwd, path)):
            match = number <= len(lines) and re.search(r"Create<(\w+Feature)>\(", lines[number - 1])
            if not match:
                continue
            declared = run(["git", "grep", "--cached", "-l", "-w", f"class {match.group(1)}", "--", "*.cs", ":!*/Tests/*"], cwd).splitlines()
            owners = {namespace_of(run(["git", "show", f":{owner}"], cwd)) for owner in declared} & visible
            domains = {domain(owner) for owner in owners}
            if len(domains) == 1 and None not in domains | {domain(own)} and domain(own) not in domains:
                found.append(f"{path}:{number}: фича {match.group(1)} из {domains.pop()} в корневой фиче {domain(own)}: оставь её в корневой фиче "
                             f"своего домена. Порядок внутри одного кадра — не причина: запрос доживает до следующего, а система, "
                             f"которой ещё рано, ждёт ранним return")
    return found


def term_translations(lines, added):
    # UI_HIERARCHY_GUIDELINES.md, «Текст и ссылки»: новый или изменённый ключ заполнен на всех языках проекта.
    languages = sum(1 for line in lines if re.match(r"    - Name: ", line))
    found = []
    for number, line in enumerate(lines, 1):
        term = re.match(r"    - Term: (.+)", line)
        if not term:
            continue
        end = next((i for i in range(number, len(lines)) if re.match(r"    \S", lines[i])), len(lines))
        values = [value.strip() for value in lines[number:end] if re.match(r"      - ", value)]
        if added & set(range(number, end + 1)) and (len(values) < languages or any(value in ("-", '- ""') for value in values)):
            found.append((number, f"ключ {term.group(1)} заполнен не на всех {languages} языках: переведи его сразу"))
    return found


def untranslated_terms(cwd):
    found = []
    for path in run(["git", "diff", "--cached", "--name-only", "--diff-filter=AM"], cwd).split():
        if path.endswith("I2Languages.asset"):
            lines = run(["git", "show", f":{path}"], cwd).split("\n")
            found.extend(f"{path}:{number}: {message}" for number, message in term_translations(lines, added_lines(cwd, path)))
    return found


def paths_equal_to_merge_base(cwd, paths, revision):
    if not paths or not revision:
        return set()

    base = run(["git", "merge-base", "HEAD", revision], cwd).strip()
    if not base:
        return set()

    diff = subprocess.run(["git", "--literal-pathspecs", "diff", "--cached", "--name-only",
                           "--no-renames", "-z", base, "--", *paths], cwd=cwd, capture_output=True, text=True)
    return set(paths) - set(diff.stdout.split("\0")) if diff.returncode == 0 else set()


def restored_pr_base_paths(cwd, paths):
    # Сравниваем целые записи индекса. В paths только файлы, реально отличающиеся от HEAD.
    if not paths:
        return set()

    candidates = paths_equal_to_merge_base(cwd, paths, "refs/remotes/origin/HEAD")
    if not candidates:
        return set()

    # По умолчанию ветка может быть частью стека, поэтому подтверждаем базу открытого PR.
    try:
        result = subprocess.run(["gh", "pr", "view", "--json", "baseRefOid,headRefName,state"],
                                cwd=cwd, capture_output=True, text=True, timeout=4)
        pr = json.loads(result.stdout) if result.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return set()

    if pr.get("state") != "OPEN" or pr.get("headRefName") != run(["git", "branch", "--show-current"], cwd).strip():
        return set()

    return paths_equal_to_merge_base(cwd, candidates, pr.get("baseRefOid"))


def violations(cwd):
    global answers
    answers = {}
    try:
        return index_problems(cwd)
    finally:
        answers = None


def index_problems(cwd):
    found = {}
    changes = iter(run(["git", "diff", "--cached", "--name-status", "-M", "--diff-filter=AMR", "-z"], cwd).split("\0"))
    for status in changes:
        if not status:
            break
        previous_path = next(changes)
        renamed = status.startswith("R")
        path = next(changes) if renamed else previous_path
        if not path.endswith(".cs") or "/Generated/" in path:
            continue
        lines = run(["git", "show", f":{path}"], cwd).split("\n")
        added = added_lines(cwd, path)
        problems = list(added_production_comments(cwd, path, lines, added, previous_path))
        if not renamed:
            problems.extend(problem for check in CHECKS for problem in check(lines, added))
            problems.extend(problem for check in PATH_CHECKS for problem in check(lines, added, path))
        messages = [f"{path}:{number}: {message}" for number, message in problems]
        if messages:
            found[path] = messages

    restored = restored_pr_base_paths(cwd, found)
    code_problems = [message for path, messages in found.items() if path not in restored for message in messages]
    return code_problems + new_type_words(cwd) + saved_data(cwd) + saved_key(cwd) + new_constant(cwd) + nested_feature(cwd) + feature_owner(cwd) + foreign_domain_feature(cwd) + untranslated_terms(cwd) + noneof_marker(cwd) + system_direct_save(cwd) + direct_throw(cwd) + duplicate_save_stage(cwd) + unread_internal(cwd) + unread_private_field(cwd) + enum_owner_folder(cwd) + type_head_word(cwd) + vendor_package_files(cwd) + foreign_app_config(cwd) + sibling_module(cwd) + audio_preload(cwd) + audio_prewarm(cwd) + video_size(cwd) + editor_root_tag(cwd) + ui_hierarchy(cwd) + execute_length(cwd) + dropped_base_class(cwd)


def self_test():
    import tempfile
    from pathlib import Path
    from unittest.mock import patch

    shop_branch = ["if (!TryPurchaseTray(storage))", "{", "    SendStoreOpen();", "    OpenShop();", "    continue;", "}"]
    assert list(jump_spacing(shop_branch, {5})), "continue after two lines needs a blank line"
    assert not list(jump_spacing(["if (!TryPurchaseTray(storage))", "{", "    OpenShop();", "    continue;", "}"], {4})), "Two-line branch keeps continue close"
    assert not list(jump_spacing(["    if (skip)", "        continue;"], {2})), "Braceless guard is not a block"
    multiline_guard = ["{", "    Read();", "    if (first ||", "        second)", "        continue;", "}"]
    assert not list(jump_spacing(multiline_guard, {5})), "Braceless guard with a wrapped condition is not a block"
    switch_sections = ["switch (kind)", "{", "    case First:", "        Apply();", "        break;", "    case Second:",
                       "        Apply();", "        Notify();", "        break;", "    default:", "        throw new InvalidOperationException();", "}"]
    assert [number for number, _ in jump_spacing(switch_sections, set(range(1, 13)))] == [9], "Each case section is its own block"
    failed_load = ["{", "    Debug.LogError(message);", "    Reset();", "    throw new InvalidOperationException(message);", "}"]
    assert list(jump_spacing(failed_load, {4})), "throw after two lines needs a blank line"
    finished_step = ["foreach (GameEntity slot in slots)", "{", "    if (slot.Id != targetId)", "        continue;", "",
                     "    slot.FinishSlotAnimation();", "    break;", "}"]
    assert not list(jump_spacing(finished_step, {7})), "One line after a blank line keeps break close"
    assert not list(jump_spacing(finished_step[:6] + [""] + finished_step[6:], {8})), "A blank line before that break is allowed too"
    assert list(jump_spacing(finished_step[:6] + ["    Notify();"] + finished_step[6:], {8})), "Two lines after a blank line need a blank line"
    nested_blank = ["{", "    if (ready)", "    {", "        Apply();", "", "        Notify();", "    }", "    break;", "}"]
    assert list(jump_spacing(nested_blank, {8})), "A blank line inside a nested block does not split the outer block"
    state_exit = ["{", "    ActualizeProgress();", "    _saveLoadService.SaveProgress();", "    _stateMachine.Enter<ServicesWarmupState>();", "}"]
    assert list(jump_spacing(state_exit, {4})), "Entering the next state after two steps needs a blank line"
    assert not list(jump_spacing(state_exit[:3] + [""] + state_exit[3:], {5})), "A blank line before entering the next state is expected"
    assert not list(jump_spacing(state_exit[:4] + ["    UpdateView();", "}"], {4})), "Entering a state in the middle of a block is an ordinary call"
    wrapped = [
        ["if", "    (ready) return;"],
        ["service.Do", "    (first, second);"],
        ["if (first &&", "    second) return;"],
        ["else if (first", "    || second) { }"],
        ["while (TryRead(out value) &&", "    IsReady(value)) Apply(value);"],
        ["do { Apply(); } while (first", "    && second);"],
        ["if (Check(first,", "    second) && third)", "{", "}"],
        ["if (first && second &&", "    third)", "{", "}"],
        ["if (first ||", "    second &&", "    third)", "{", "}"],
        ["for (int index = 0;", "    index < Count(); index++) { }"],
        ["foreach (Entity entity in", "    Entities()) { }"],
        ["foreach (Entity entity in Find(value =>", "    value.Ready)) { }"],
        ["bool prepared =", "    TryPrepare(first, second);"],
        ["bool sameRequest = request.isEnabled &&", "    request.creationIndex == creationIndex;"],
        ["bool enabled = entity", "    .isEnabled;"],
        ["Apply(", "    first,", "    second);"],
        ["Apply(first,", "    second,", "    third);"],
        ["return Other(", "    first, second);"],
        ["service.Do<Foo<Bar>>(", "    first,", "    second);"],
        ["Apply(", '    $"{Format(")")}", second);'],
        ["dialogue.Play(() =>", "    Apply(", "        first,", "        second));"],
        ["private bool IsBusy =>", "    First || Second ||", "    Third;"],
        ["private bool IsBusy =>", "    First &&", "    Second ||", "    Third;"],
        ["private bool IsBusy =>", "    Check(first,", "        second) ||", "    Third;"],
        ["ownedTrays.Sort((left, right) => left.Ready", "    ? Compare(first,", "        second)", "    : Other());"],
        ["Apply(", "    ready", "        ? GetReady()", "        : GetWaiting());"],
        ["return ready", "    ? Read<Foo, Bar>(first,", "        second)", "    : Other();"],
        ["var group = game.GetGroup(GameMatcher", "    .AllOf(GameMatcher.Slot, GetMatcher<Foo<Bar>>(", "        first,", "        second)));"],
        ["bool ready = request.IsEnabled &&", "    request.HasCoins()", "        .Equals(true);"],
        ["var values = source", "    .Where(IsReady)", "    .ToList();"],
        ["private bool TryPrepare(GameEntity entity, MetaEntity storage,", "    out int boardId)", "{", "    boardId = 0;", "    return true;", "}"],
        ["public Dialogue(", "    Service first, Service second) { }"],
        ["public Dialogue(Service first,", "    Service second) { }"],
        ["private bool IsReady(int first,", "    int second) =>", "    first > second;"],
        ["        private void Construct(IStaticDataService staticDataService, IExceptionProvider exceptionProvider, IDoTweenService doTweenService)",
         "        {", "        }"],
        ["        public OpenBoosterUnlockDialogueOnTimerUpSystem(GameContext game, MetaContext meta, IDialogueService dialogueService)",
         "        {", "        }"],
    ]
    for sample in wrapped:
        assert list(expression_wrapping(sample, set(range(1, len(sample) + 1)))), sample
        assert not list(expression_wrapping(sample, {len(sample) + 1})), "Untouched wrapping stays outside the change"
    allowed = [
        ["bool prepared = TryPrepareBoosterUse(storage, booster, needsTarget, ref requestWaitsForBoard, out int boardId, out List<BroomMove> moves);"],
        ["private bool IsBusy =>", "    First || Second;"],
        ["private bool IsBusy() =>", "    First || Second;"],
        ["private bool IsBoardBusy =>", "    _animatingSlots.count > 0 ||", "    _selectedSlots.count > 0 ||", "    _interactActions.count > 0 ||", "    _broomRequests.count > 0;"],
        ["private bool IsBusy() =>", "    First ||", "    Second;"],
        ["return First &&", "    Second &&", "    Third;"],
        ["dialogue.Closed += () =>", "    OnDialogueClosed(dialogue);"],
        ["dialogue.Play(onComplete: () =>", "    OnDialogueClosed(dialogue));"],
        ["ownedTrays.Sort((left, right) => left.Denomination != right.Denomination", "    ? right.Denomination.CompareTo(left.Denomination)", "    : left.Tray.CompareTo(right.Tray));"],
        ["return ready", "    ? GetReady()", "    : GetWaiting();"],
        ['return ready', '    ? "ready"', '    : "waiting";'],
        ["int index = ready", "    ? GetReady()", "    : GetWaiting();"],
        ["Apply(ready", "    ? GetReady()", "    : GetWaiting());"],
        ["Apply(first, ready", "    ? GetReady()", "    : GetWaiting());"],
        ["Apply(first,", "    ready", "        ? GetReady()", "        : GetWaiting());"],
        ["return ready", "    ? cached ?? fallback", "    : value;"],
        ["return CanUse(allowOverride: false) &&", "    CanPay();"],
        ["return Check(a && b) &&", "    IsReady();"],
        ["int value = ready", "    ? Read<Foo, Bar>()", "    : Other();"],
        ["return ready", "    ? Read<Foo, Bar>()", "    : Other();"],
        ["Apply(ready", "    ? Read<Foo, Bar>()", "    : Other());"],
        ["if (fromSlot.ParentBoardId != boardId ||", "    !fromSlot.isSlotUnlocked ||", "    (fromSlot.isSlotFilled && fromSlot.isSlotSingleCoinNumber))", "{", "    continue;", "}"],
        ["else if (first ||", "    second)", "{", "}"],
        ["while (TryRead(out value) &&", "    IsReady(value))", "{", "    Apply(value);", "}"],
        ["do { Apply(); } while (first &&", "    second);"],
        ["bool prepared = TryPrepare(first, second,", "    third);"],
        ["return new SaveBoardChangeProgressSystem(game, meta, staticData, randomProvider, progressProvider,", "    dialogueService, curtainService, introLoadingService);"],
        ["GiveUpLevelSystem system = new(Resolve<GameContext>(), Resolve<MetaContext>(),", "    Resolve<IStaticDataService>(), stateMachine);"],
        ["_system = new ActivateBoosterSystem(game, meta, staticData,", "    dialogueService, progressProvider);"],
        ["return Other(first,", "    second);"],
        ["service.Do(first,", "    () => Finish());"],
        ["dialogue.Play(() =>", "    Apply(first,", "        second));"],
        ['Apply($"{Format(")")}",', '    second);'],
        ["service.Do<Foo<Bar>>(first,", "    second);"],
        ["void SendLevelComplete(int attempt, int seconds, int deals,", "    int moves, int boostersUsed);"],
        ["protected abstract void Apply(int first,", "    int second);"],
        ["private bool TryPrepare(", "    GameEntity entity,", "    Dictionary<int, string> names,", "    out int boardId)", "{", "    boardId = 0;", "    return true;", "}"],
        ["public void Execute(GameEntity entity, int count) { }"],
        ["private void Construct(", "    Service first,", "    Service second) { }"],
        ["[Inject] private void Construct(", "    Service first,", "    Service second) { }"],
        ["        private void Construct(IStaticDataService staticDataService, IExceptionProvider exceptionProvider)", "        {", "        }"],
        ["    protected abstract void Apply(IStaticDataService staticDataService, IExceptionProvider exceptionProvider, IDoTweenService doTweenService);"],
        ["    void SendLevelComplete(int attempt, int seconds, int deals, int moves, int boostersUsed, int gemsSpent, int livesLeft, bool won);"],
        ["        TEntity Raycast<TEntity>(Ray ray, float maxDistance, int layerMask, QueryTriggerInteraction triggerInteraction) where TEntity : class;"],
        ["        public IEnumerator WhenAnotherBoosterButtonIsPressedAndReleasedDuringMagnetTargeting_ThenOnlyTargetingIsCancelled()", "        {", "        }"],
        ["        public static GameEntity CreateBoardWithSlotsAndCoinsForTheLongestPossibleTestScenarioName()", "        {", "        }"],
        ["GameEntity Create(", "    Config config,", "    int count) { return null; }"],
        ["public Dialogue(", "    Service first,", "    Service second) { }"],
        ["delegate void Callback(", "    int first,", "    int second);"],
        ["if (contextAvailable && TryRead(out value)) { Apply(value); }"],
        ["while (TryRead(out value) && IsReady(value)) { Apply(value); }"],
        ["_slots = game.GetGroup(GameMatcher", "    .AllOf(", "        GameMatcher.Slot,", "        GameMatcher.Id));"],
        ["dialogue.Play(onComplete: () =>", "{", "    Apply();", "});"],
        ["Data value = new Data", "{", "    Count = 1,", "    Ready = true", "};"],
        ["List<int> values = new()", "{", "    1,", "    2", "};"],
        ["GameEntity request = CreateEntity.Empty()", "    .AddWorldPosition(position)", "    .AddActivateBoosterRequest(booster);"],
        ["_doTweenService.CreateSequence(ref _sequence)", "    .Append(Body.DOScale(1f, ShowDuration))", "    .SetLoops(-1);"],
        ["Tween tween = DOTween.To(() => alpha, value => alpha = value, 1f, duration)", "    .SetEase(Ease.Linear);"],
        ["Tween tween = DOVirtual.Float(0f, 1f, duration, SetAlpha)", "    .SetEase(Ease.Linear);"],
        ["Tween tween = DOVirtual.Int(0, lastFrame, duration, SetFrame)", "    .SetEase(Ease.Linear);"],
        ["Tween tween = DOTween.ToAlpha(GetColor, SetColor, 1f, duration)", "    .SetEase(Ease.Linear);"],
        ["Tween tween = DOVirtual.Vector3(start, end, duration, SetPosition)", "    .SetEase(Ease.Linear);"],
        ["_progressTween = DOTween", "    .To(() => progress, SetProgress, value, duration)", "    .SetEase(Ease.Linear);"],
        [r'string text = "if (first &&\nsecond)";'],
        ['string text = $"{Format("(")}";', 'Apply(first, second);'],
        ['string text = @"first', 'second";'],
        ['string text = """', 'first', 'second', '""";'],
        ["// if (first &&", "// second) { }"],
    ]
    for sample in allowed:
        assert not list(expression_wrapping(sample, set(range(1, len(sample) + 1)))), sample
    safe_string = ['string text = $"{Format("(")}";', 'Apply(first, second);']
    assert not list(expression_wrapping(safe_string, {2})), "String punctuation must not affect the next changed statement"
    nested_matcher = ["var group = game.GetGroup(GameMatcher", "    .AllOf(GameMatcher.Slot, GetMatcher<Foo<Bar>>(", "        first,", "        second)));"]
    assert list(expression_wrapping(nested_matcher, {3})), "Matcher composition does not exempt ordinary generic calls"
    nested = ["dialogue.Play(() =>", "{", "    Apply(", "        first,", "        second);", "});"]
    assert list(expression_wrapping(nested, {4})), "Structural callbacks do not exempt their ordinary calls"
    nested_tween = ["Tween tween = DOTween.To(() => Read(", "    first,", "    second), SetAlpha, 1f, duration)", "    .SetEase(Ease.Linear);"]
    assert list(expression_wrapping(nested_tween, {2})), "Tween builders do not exempt nested ordinary calls"
    lone_tween = ["_progressTween = DOTween", "    .To(() => progress, SetProgress, value, duration);"]
    assert list(expression_wrapping(lone_tween, {1, 2})), "A tween without settings is one call: DOTween.To(...)"
    print("expression-layout self-test ok")

    matcher = ["_slots = game.GetGroup(GameMatcher", "    .AnyOf(", "        GameMatcher.Animating,", "        GameMatcher.Selected));"]
    assert len(list(anyof_matcher(matcher, {3}, "Assets/Code/SlotSystem.cs"))) == 1
    assert not list(anyof_matcher(matcher, {1}, "Assets/Code/SlotSystem.cs"))
    assert not list(anyof_matcher(matcher, {3}, "Assets/Code/Generated/Game/GameMatcher.cs"))
    assert not list(anyof_matcher([line.replace("AnyOf", "AllOf") for line in matcher], {3}, "Assets/Code/SlotSystem.cs"))
    print("anyof-matcher self-test ok")
    toggles = ["        public void UpdateMagnetFrame(bool shown) =>", "        public void UpdateTrayDim(int slotIndex, bool dimmed) =>",
               "        void UpdateSpawned(bool isSpawned);"]
    assert all(list(update_toggle_name([line], {1}, "Assets/Code/View.cs")) for line in toggles), "Update(bool) toggles a view"
    kept = ["        public void UpdateGems(int gems)", "        public void UpdateLocked(bool locked, string lockedLevelLabel)",
            "        public void ShowMagnetFrame() =>", "        private void Update()", "        public void SetMagnetFrameActive(bool active) =>"]
    assert not any(list(update_toggle_name([line], {1}, "Assets/Code/View.cs")) for line in kept), "Data redraws and Show/Hide stay"
    assert not list(update_toggle_name([toggles[0]], {2}, "Assets/Code/View.cs")), "Untouched lines stay outside the change"
    print("update-toggle self-test ok")
    thresholds = ["        HasMinMergeProgressAfterTutorial = 1,", "        private bool HasMinProgress =>", "        public bool CanStartAtMinLevel;"]
    assert all(list(condition_threshold_name([line], {1}, "Assets/Code/Condition.cs")) for line in thresholds), "A condition is named by its situation"
    situations = ["        HasMissingHeart = 2,", "        private bool IsMaxLevel =>", "        public float MinProgressToForceBuild;",
                  "        public bool HasMinutesLeft;", "        Always = 0,"]
    assert not any(list(condition_threshold_name([line], {1}, "Assets/Code/Condition.cs")) for line in situations), "Situations and thresholds stay"
    assert not list(condition_threshold_name([thresholds[0]], {2}, "Assets/Code/Condition.cs")), "Untouched lines stay outside the change"
    print("condition-threshold-name self-test ok")

    group_usage = ["private readonly IGroup<GameEntity> _boardChangeAnimations;",
                   "private bool HasBoardChange => _boardChangeAnimations.count > 0;",
                   "private bool CanCollect => _boardChangeAnimations.Count == 0;",
                   "foreach (var _ in _boardChangeAnimations) { }"]
    assert not list(ecs_group_usage(group_usage, {2, 3})), "Pure group-existence checks are allowed"
    assert len(list(ecs_group_usage(group_usage, {4}))) == 1, "Group iterators still require domain names"
    print("ecs-group-usage self-test ok")

    booster_use = ["class ActivateBoosterSystem", "{",
                   '    private const string BROOM_ANALYTICS_NAME = "broom";',
                   "    void Use() => _gameAnalyticsSender.SendBoosterUse(BROOM_ANALYTICS_NAME);", "}"]
    assert len(list(analytics_text_constant(booster_use, {3}, "Assets/Code/ActivateBoosterSystem.cs"))) == 1
    assert not list(analytics_text_constant(booster_use, {4}, "Assets/Code/ActivateBoosterSystem.cs")), "Old constants stay outside the change"
    user_card = ["class DevToDevService", "{",
                 '    private const string AD_TRACKER_ID_PROPERTY_NAME = "ad_tracker_id";',
                 "    void Match(string adid) => DTDUserCard.Set(AD_TRACKER_ID_PROPERTY_NAME, adid);", "}"]
    assert len(list(analytics_text_constant(user_card, {3}, "Assets/Code/DevToDevService.cs"))) == 1
    currency = ["class DevToDevAnalyticsSender", "{", '    private const string IAP_GEMS_SOURCE = "iap";',
                "    bool Bought(string source) => source == IAP_GEMS_SOURCE;", "}"]
    assert len(list(analytics_text_constant(currency, {3}, "Assets/Code/Meta/DevToDev/AnalyticsSender/DevToDevAnalyticsSender.cs"))) == 1
    date = ["class AppMetricaAnalyticsSender", "{", '    private const string DATE_FORMAT = "yyyy-MM-dd";',
            "    string Day(DateTime time) => time.ToString(DATE_FORMAT);", "}"]
    assert not list(analytics_text_constant(date, {3}, "Assets/Code/Meta/AppMetrica/AnalyticsSender/AppMetricaAnalyticsSender.cs")), "Format strings are technical"
    fixture = ["class ShopFeatureTests", "{",
               '    private const string SMALL_BUNDLE_ID = "small_bundle";',
               "    void Buy() => store.Buy(SMALL_BUNDLE_ID);",
               "    void Check() => gameAnalyticsSender.Received().SendIAPPurchase(SMALL_BUNDLE_ID);", "}"]
    assert not list(analytics_text_constant(fixture, {3}, "Assets/Code/Tests/EditMode/ShopFeatureTests.cs")), "Test fixtures may name shared data"
    save_key = ["class SaveLoadService", "{", '    private const string PROGRESS_KEY = "CoinMergeProgress";',
                "    void Save(string json) => PlayerPrefs.SetString(PROGRESS_KEY, json);", "}"]
    assert not list(analytics_text_constant(save_key, {3}, "Assets/Code/SaveLoadService.cs")), "Non-analytics constants stay"
    print("analytics-text-constant self-test ok")

    iterators = ["private readonly IGroup<MetaEntity> _levelAttempts;",
                 "private readonly IGroup<MetaEntity> _hearts;",
                 "private readonly IGroup<GameEntity> _slots;",
                 "private readonly IGroup<GameEntity> _heroes;",
                 "foreach (MetaEntity levelProgress in _levelAttempts) { }",
                 "foreach (MetaEntity hearts in _hearts) { }",
                 "foreach (GameEntity fromSlot in _slots)",
                 "foreach (GameEntity toSlot in _slots) { }",
                 "foreach (GameEntity hero in _heroes) { }"]
    found = list(ecs_group_iterators(iterators, set(range(1, len(iterators) + 1))))
    assert [line for line, _ in found] == [5] and "(levelAttempt)" in found[0][1], found
    assert not list(ecs_group_iterators(iterators, {1, 6, 7, 8, 9})), "Matching names, a nested pair and untouched lines pass"
    print("ecs-group-iterators self-test ok")

    records = ["LevelAttemptData levelAttempt = levelProgress.LevelAttempt;",
               "levelAttempt.Deals++;",
               "levelProgress.ReplaceLevelAttempt(levelAttempt);",
               "LevelAttemptData nextAttempt = new() { Number = 2, StartTimeUtc = now };",
               "levelProgress.ReplaceLevelAttempt(nextAttempt);",
               "levelProgress.AddLevelAttempt(new LevelAttemptData { Number = 1, StartTimeUtc = now });",
               "request.AddShopProductPurchasedRequest(new ShopPurchaseData { ProductId = productId, OrderId = orderId });",
               "Vector3 position = coin.WorldPosition;",
               "position.y = 0;",
               "coin.ReplaceWorldPosition(position);",
               "List<int> coins = slot.SlotCoins;",
               "coins.Add(3);",
               "slot.ReplaceSlotCoins(coins);",
               "request.AddUseBroomRequest(new List<BroomMove> { new BroomMove { CoinId = 1, ToSlotId = 2 } });",
               "levelProgress.ReplaceLevelAttemptDeals(levelProgress.LevelAttemptDeals + 1);"]
    found = list(component_record(records, set(range(1, len(records) + 1))))
    assert [line for line, _ in found] == [3, 5, 6, 7], found
    assert [line for line, _ in component_record(records, {2})] == [3], "A changed field line flags its Replace"
    assert not list(component_record(records, set(range(8, len(records) + 1)))), "Vector fields, list changes, list records and one-fact components pass"
    print("component-record self-test ok")

    components = {"Assets/Code/Meta/LevelProgressComponents.cs": ("[Meta] public class LevelProgress : IComponent { }\n"
                                                                    "[Meta] public class LevelAttempt : ISavedComponent { public int Value; }\n"
                                                                    "[Game] public class Slot : IComponent { }\n"
                                                                    "[Game] public class Animating : IComponent { }\n"
                                                                    "[Game] public class Coin : IComponent { }\n"
                                                                    "[Game] public class ParentSlotId : IComponent { public int Value; }\n"
                                                                    "[Meta] public class CoinUnlock : ISavedComponent { }\n"
                                                                    "[Meta] public class MaxUnlockedCoinNumber : ISavedComponent { public int Value; }\n"
                                                                    "[Game] public class Effect : IComponent { }\n"
                                                                    "[Game] public class HealEffect : IComponent { }\n"
                                                                    "[Game] public class EffectValue : IComponent { public float Value; }")}
    system = "Assets/Code/Gameplay/CountSystem.cs"
    def kind(group):
        code = components | {system: group}
        return [message for _, _, message in group_kind_problems(code, {system: {1, 2, 3}})]
    attempt = "_levelAttempts = meta.GetGroup(MetaMatcher.AllOf(MetaMatcher.LevelProgress, MetaMatcher.LevelAttempt));"
    assert "по компоненту данных LevelAttempt" in kind(attempt)[0]
    assert not kind(attempt.replace("_levelAttempts", "_levelProgress")), "A group named after its kind passes"
    assert not kind("_animatingSlots = game.GetGroup(GameMatcher.AllOf(GameMatcher.Slot, GameMatcher.Animating));"), "A state qualifier is a review matter"
    assert "названа по Coin" in kind("_coins = game.GetGroup(GameMatcher.ParentSlotId);")[0], "A kind name needs its marker in the matcher"
    assert "названа по CoinUnlock" in kind("_coinUnlocks = meta.GetGroup(MetaMatcher.MaxUnlockedCoinNumber);")[0]
    assert not kind("_coins = game.GetGroup(GameMatcher.AllOf(GameMatcher.Coin, GameMatcher.ParentSlotId));"), "The kind in AllOf passes"
    assert not kind("_effects = game.GetGroup(GameMatcher.AllOf(GameMatcher.HealEffect, GameMatcher.EffectValue));"), "A narrower kind passes"
    print("group-kind self-test ok")

    record_code = {"Assets/Code/Meta/ShopComponents.cs": ("[Meta] public class ShopProductPurchasedRequest : IComponent { public ShopPurchaseData Value; }\n"
                                                         "[Meta] public class Gems : ISavedComponent { public int Value; }\n"
                                                         "[Game] public class UseBroomRequest : IComponent { public List<BroomMove> Value; }\n"
                                                         "[Game] public class CoinAnimator : IComponent { public CoinAnimator Value; }\n"
                                                         "[Game] public class BoardSlots : IComponent { public BoardSlot[] Value; }"),
                   "Assets/Code/Meta/ShopPurchaseData.cs": "public class ShopPurchaseData\n{\n    public string ProductId;\n    public string OrderId;\n}",
                   "Assets/Code/Gameplay/BroomMove.cs": "public class BroomMove { public int CoinId; public int ToSlotId; }",
                   "Assets/Code/Gameplay/CoinAnimator.cs": "public class CoinAnimator : MonoBehaviour { public float Speed; public float Delay; }"}
    found = list(record_component_problems(record_code, {"Assets/Code/Meta/ShopComponents.cs": {1, 2, 3, 4, 5}}))
    assert [(line, "ShopPurchaseData из 2 полей" in message) for _, line, message in found] == [(1, True)], found
    assert not list(record_component_problems(record_code, {"Assets/Code/Meta/ShopComponents.cs": {2, 3, 4, 5}})), "Values, lists, arrays and views pass"
    print("record-component self-test ok")

    def noneof(code, path):
        return [message for _, _, message in noneof_problems(code, {path: set(range(1, 50))})]

    start = "Assets/Code/Level/Systems/StartAttemptSystem.cs"
    reached = {start: ("_movers = game.GetGroup(GameMatcher.AllOf(GameMatcher.Mover).NoneOf(GameMatcher.Reached));\n"
                       "mover.isReached = true;"),
               "Assets/Code/Armaments/Systems/CleanupReachedSystem.cs": "armament.isReached = false;"}
    assert not noneof(reached, start), "A flag set by the excluding feature is a leaf, even if another feature clears it"
    attempt = {start: ("_levelProgress = meta.GetGroup(MetaMatcher.AllOf(MetaMatcher.LevelProgress).NoneOf(MetaMatcher.LevelAttempt));\n"
                       "levelProgress.AddLevelAttempt(attempt);"),
               "Assets/Code/Meta/LevelProgressComponents.cs": "[Meta] public class LevelAttempt : ISavedComponent { public int Value; }"}
    assert "NoneOf(LevelAttempt)" in noneof(attempt, start)[0], "A data component is entity state, not a done-marker"
    waiting = {start: "_levelProgress = meta.GetGroup(MetaMatcher.AllOf(MetaMatcher.LevelProgress).NoneOf(MetaMatcher.LevelStartRequired));",
               "Assets/Code/Level/Systems/FinishLevelStartSystem.cs": "levelProgress.isLevelStartRequired = false;",
               "Assets/Code/LevelVictory/Systems/WinSystem.cs": "levelProgress.isLevelStartRequired = true;"}
    assert "NoneOf(LevelStartRequired)" in noneof(waiting, start)[0], "Clearing a marker does not make the feature its owner"
    print("noneof-marker self-test ok")

    same_line = ["private LevelAttemptData Attempt => Data.Attempt;",
                 "    public Foo(IBar bar) => _bar = bar;",
                 "    [Inject] private void Construct(IBar bar) => _bar = bar;",
                 "    public static bool operator ==(Coin left, Coin right) => Equals(left, right);",
                 "    public void Apply(int count = 1) => Add(count);"]
    assert len(list(expression_body_line(same_line, set(range(1, len(same_line) + 1))))) == len(same_line)
    assert not list(expression_body_line(same_line, set())), "Only added lines are checked"
    allowed = ["public bool HasCoins =>",
               "    _coins > 0;",
               "private readonly Action _apply = () => Apply();",
               "    PaymentVerification.Valid => \"valid\",",
               "dialogue.Closed += () => OnDialogueClosed(dialogue);",
               "public int Count { get => _count; set => _count = value; }",
               "    private set => _progress.Level = value;",
               "int Local() => 1;"]
    assert not list(expression_body_line(allowed, set(range(1, len(allowed) + 1))))
    print("expression-body-line self-test ok")

    def destructed(read_body, mark_body, systems=("ReadSystem", "MarkSystem"), changed=True):
        feature = "public class GameplayFeature : Feature\n{\n    public GameplayFeature(ISystemFactory systems)\n    {\n" + "".join(
            f"        Add(systems.Create<{system}>());\n" for system in systems) + "    }\n}\n"
        group = "        _requests = game.GetGroup(GameMatcher.AllOf(GameMatcher.Request).NoneOf(GameMatcher.Destructed));\n"
        system = "public class {0} : IExecuteSystem\n{{\n    private readonly IGroup<GameEntity> _requests;\n\n    public {0}(GameContext game)\n    {{\n{1}    }}\n\n{2}\n}}\n"
        code = {"GameplayFeature.cs": feature, "ReadSystem.cs": system.format("ReadSystem", group, read_body),
                "MarkSystem.cs": system.format("MarkSystem", group.replace(".NoneOf(GameMatcher.Destructed)", ""), mark_body)}
        return [message for _, _, message in destructed_filter_problems(code, {"ReadSystem.cs": {7 if changed else 1}})]

    read = "    public void Execute() => Apply(_requests.count);"
    mark = "    public void Execute()\n    {\n        foreach (GameEntity request in _requests.GetEntities(_buffer))\n            request.isDestructed = true;\n    }"
    assert "MarkSystem после ReadSystem" in destructed(read, mark)[0], "A later system's mark is removed by Cleanup"
    assert not destructed(read, mark, ("MarkSystem", "ReadSystem")), "An earlier system's mark reaches the group"
    assert not destructed(read, mark, changed=False), "Untouched filters are not checked"
    removal = mark.replace("            request.isDestructed", "        {\n            request.isRequest = false;\n            request.isDestructed").replace("= true;\n    }", "= true;\n        }\n    }")
    assert "снимает Request" in destructed(read, removal, ("MarkSystem", "ReadSystem"))[0]
    assert not destructed(read, removal.replace("request.isRequest = false;", "if (Done) request.isRequest = false;"), ("MarkSystem", "ReadSystem")), "A conditional removal keeps the path"
    assert "MarkSystem.Cleanup" in destructed(read, mark.replace("Execute()", "Cleanup()"), ("MarkSystem", "ReadSystem"))[0]
    assert not destructed(read, mark.replace("request.isDestructed = true;", "Play(() => request.isDestructed = true);")), "A callback marks outside the ECS loop"
    assert "только гасит" in destructed(mark, mark)[0]
    assert "ReadSystem гасит обходом" in destructed(mark.replace("            request.isDestructed", "        {\n            Apply(request);\n            request.isDestructed")
                                                       .replace("= true;\n    }", "= true;\n        }\n    }"), "", ("ReadSystem",))[0]
    print("destructed-filter self-test ok")

    def timer_up(first, second, component="PauseTimerUp", changed={7}):
        system = "public class {0}System : IExecuteSystem\n{{\n    private readonly IGroup<GameEntity> _timers;\n\n    public {0}System(GameContext game)\n    {{\n        _timers = game.GetGroup(GameMatcher{1});\n    }}\n}}\n"
        code = {"First.cs": system.format("First", first.format(component)), "Second.cs": system.format("Second", second.format(component))}
        return [message for _, _, message in timer_up_problems(code, {"Second.cs": changed})]

    assert "FirstSystem, SecondSystem" in timer_up(".{0}", ".AllOf(GameMatcher.PauseTimer, GameMatcher.{0})")[0]
    assert not timer_up(".AllOf(GameMatcher.PauseTimer).NoneOf(GameMatcher.{0})", ".{0}"), "A tick system that skips finished timers does not wait for them"
    assert not timer_up(".{0}", ".{0}", "PauseRequest"), "A request may block another system"
    assert not timer_up(".{0}", ".{0}", changed={1}), "Untouched systems are not checked"
    print("timer-up self-test ok")

    for base in ("DialogueBase", "Code.Gameplay.Dialogues.UI.DialogueBase", "ScreenBase", "BaseWindow"):
        for callback in ("Awake", "OnEnable", "Start", "Update", "LateUpdate", "FixedUpdate", "OnDisable", "OnDestroy", "OnUpdate"):
            modifier = "protected override" if callback == "OnUpdate" else "private"
            lines = [f"public class VictoryDialogue : {base}", "{", f"    {modifier} void {callback}() {{ }}", "}"]
            assert len(list(dialogue_lifecycle(lines, {3}))) == 1, (base, callback)
            assert not list(dialogue_lifecycle(lines, {4})), "Untouched legacy callbacks do not block a change"
    lines = ["public class VictoryDialogue : DialogueBase", "{", "    private async void OnEnable() { }", "}"]
    assert len(list(dialogue_lifecycle(lines, {3}))) == 1
    lines[2] = "    private System.Collections.IEnumerator Start() { yield break; }"
    assert len(list(dialogue_lifecycle(lines, {3}))) == 1
    for owner in ("public class DialogueBase : MonoBehaviour", "public class SettingsEditor : EditorWindow"):
        lines = [owner, "{", "    private void OnEnable() { }", "}"]
        assert not list(dialogue_lifecycle(lines, {3})), "The rule is scoped to derived game windows"
    for method in ("Initialize", "SubscribeUpdates", "CleanUp"):
        lines = ["public class VictoryDialogue : DialogueBase", "{", f"    protected override void {method}() {{ }}", "}"]
        assert not list(dialogue_lifecycle(lines, {3})), "Base lifecycle extension points are allowed"
    print("dialogue-lifecycle self-test ok")

    for base in ("MonoBehaviour", "UnityEngine.MonoBehaviour"):
        ordered = [f"public class BoardHUD : {base}", "{",
                   "    public int Count => 1;",
                   "    [Inject] private void Construct() { }",
                   "    private void Start() { Initialize(); }",
                   "    private void OnDestroy() { CleanUp(); }",
                   "    public void Initialize() { }",
                   "    private void SubscribeUpdates() { }",
                   "    public void Display() { }",
                   "    public void CleanUp() { }",
                   "    private void UpdateText() { }", "}"]
        assert not list(mono_lifecycle_order(ordered, set(range(1, len(ordered) + 1))))
        wrong = ordered[:]
        wrong.insert(4, wrong.pop(6))
        assert list(mono_lifecycle_order(wrong, {6})), "New Start must precede Initialize"
        assert list(mono_lifecycle_order(wrong, {5})), "New Initialize must follow Unity callbacks"
        assert not list(mono_lifecycle_order(wrong, {2})), "Untouched legacy declarations do not fail"
        wrong[0] = "public class BoardService"
        assert not list(mono_lifecycle_order(wrong, set(range(1, len(wrong) + 1)))), "Services are not Unity objects"
        wrong = ordered[:]
        wrong[5], wrong[6] = wrong[6], wrong[5]
        assert list(mono_lifecycle_order(wrong, {7})), "Unity callbacks precede Initialize"
        setter = ordered[:4] + ["    public void SetSlot(int slot) { }"] + ordered[4:]
        assert not list(mono_lifecycle_order(setter, set(range(1, len(setter) + 1)))), "The creator's Set follows Construct"
        setter[3], setter[4] = setter[4], setter[3]
        assert list(mono_lifecycle_order(setter, {4})), "Construct precedes the creator's Set"
        setter = ordered[:5] + ["    public void SetSlot(int slot) { }"] + ordered[5:]
        assert list(mono_lifecycle_order(setter, {6})), "A Set does not split Unity callbacks"
        setter = ordered[:8] + ["    public void SetSlot(int slot) { }"] + ordered[8:]
        assert not list(mono_lifecycle_order(setter, set(range(1, len(setter) + 1)))), "A Set called during work is a public method"
        wrong = ordered[:]
        wrong[8], wrong[9] = wrong[9], wrong[8]
        assert list(mono_lifecycle_order(wrong, {9})), "CleanUp follows public methods"
        wrong = ordered[:]
        wrong[9], wrong[10] = wrong[10], wrong[9]
        assert list(mono_lifecycle_order(wrong, {10})), "Private methods follow CleanUp"
        without_cleanup = ordered[:8] + [ordered[10], ordered[8]] + ordered[11:]
        assert not list(mono_lifecycle_order(without_cleanup, set(range(1, len(without_cleanup) + 1)))), "Public and private methods are compared only through CleanUp"
        wrong = ordered[:]
        wrong[3], wrong[4] = wrong[4], wrong[3]
        assert list(mono_lifecycle_order(wrong, {5})), "Construct precedes Unity callbacks"
        ordered[4] = "    private void Start(int count) { }"
        assert list(mono_lifecycle_order(ordered, {5})), "An overload with arguments is an own method, not a Unity callback"
        ordered[4] = "    private static void Start() { }"
        assert list(mono_lifecycle_order(ordered, {5})), "Static methods are not Unity callbacks"
    layout = ["public class RectScaleFitter : MonoBehaviour", "{",
              "    private void Reset() { }", "    private void OnValidate() { }",
              "    private void OnTransformParentChanged() { }", "    private void OnRectTransformDimensionsChange() { }",
              "    private void LateUpdate() { Apply(); }", "    private void Apply() { }", "}"]
    assert not list(mono_lifecycle_order(layout, set(range(1, len(layout) + 1)))), "Layout callbacks stay in the Unity block"
    application = ["public class ApplicationProvider : MonoBehaviour", "{",
                   "    private void OnApplicationPause(bool paused) { }",
                   "    private void OnApplicationFocus(bool focused) { }",
                   "    private void OnDestroy() { }",
                   "    public void Initialize() { }", "}"]
    assert not list(mono_lifecycle_order(application, set(range(1, len(application) + 1))))
    disposal = ["public class Board : MonoBehaviour, IDisposable", "{",
                "    private void OnDestroy() { }", "    void IDisposable.Dispose() { }", "}"]
    assert not list(mono_lifecycle_order(disposal, {3, 4})), "Explicit Dispose belongs to the cleanup block"
    disposal[2], disposal[3] = disposal[3], disposal[2]
    assert list(mono_lifecycle_order(disposal, {3, 4})), "Explicit Dispose follows Unity callbacks"
    unknown_callbacks = ["public class BoardHUD : MonoBehaviour", "{",
                         "    private void Construct() { }",
                         "    private void OnCollisionEnter(Collision collision) { }",
                         "    private void OnDrawGizmos() { }",
                         "    private void Start() { Initialize(); }",
                         "    private void OnDestroy() { CleanUp(); }",
                         "    public void Initialize() { }",
                         "    public void CleanUp() { }", "}"]
    assert not list(mono_lifecycle_order(unknown_callbacks, set(range(1, len(unknown_callbacks) + 1)))), "Unknown On-handlers are not evidence of an own method before Unity callbacks"
    contract = ["public abstract class DialogueBase : MonoBehaviour", "{",
                "    [Inject] private void Construct() { }",
                "    private void Start() { Initialize(); SubscribeUpdates(); }",
                "    private void OnDestroy() => CleanUp();",
                "    public void Show() { }",
                "    protected virtual void Initialize() { }",
                "    protected virtual void SubscribeUpdates() { }",
                "    protected abstract void CleanUp();",
                "    protected void SetCloseButtonVisible(bool isVisible) { }", "}"]
    assert not list(mono_lifecycle_order(contract, set(range(1, len(contract) + 1)))), "A base keeps its declared extension points in one contract block"
    contract[6] = "    protected override void Initialize() { }"
    assert list(mono_lifecycle_order(contract, {7})), "Overrides follow the common order"
    print("mono-lifecycle-order self-test ok")

    for base in ("DialogueBase", "Code.Gameplay.Dialogues.UI.DialogueBase", "ScreenBase", "BaseWindow"):
        dialogue = base.endswith("DialogueBase")
        ordered = [f"public class VictoryDialogue : {base}", "{",
                   "    public List<VideoClip> VideoClips => GetClips();",
                   "    [Inject] private void Construct() { }",
                   "    protected override void Initialize() { }",
                   "    protected override void SubscribeUpdates() { }",
                   "    public void DisplayCompletedLevel(int completedLevel) { }",
                   "    protected override void CleanUp() { }",
                   "    private void PlayContent() { }",
                   "    protected override void OnCloseButtonClick() { }", "}"]
        assert not list(dialogue_lifecycle_order(ordered, set(range(1, len(ordered) + 1))))
        wrong = ordered[:]
        wrong.insert(4, wrong.pop(6))
        assert list(dialogue_lifecycle_order(wrong, {5})), "Display must follow initialization"
        assert not list(dialogue_lifecycle_order(wrong, {2})), "Untouched declarations do not fail"
        payload = "    public void SetSlotIdAndPriceGems(int slotId, int priceGems) { }"
        before = ordered[:4] + [payload] + ordered[4:]
        assert not list(dialogue_lifecycle_order(before, set(range(1, len(before) + 1)))), "The creator's Set follows Construct"
        before_construct = ordered[:3] + [payload] + ordered[3:]
        assert list(dialogue_lifecycle_order(before_construct, {4, 5})), "Construct precedes the creator's Set"
        split = ordered[:5] + [payload] + ordered[5:]
        assert list(dialogue_lifecycle_order(split, {6})), "A Set does not split initialization"
        after = ordered[:6] + [payload] + ordered[6:]
        assert not list(dialogue_lifecycle_order(after, {7})), "A Set called during work stays with public methods"
        late = ordered[:8] + [payload] + ordered[8:]
        assert list(dialogue_lifecycle_order(late, {9})), "Setters precede cleanup"
        for method in ("public static void SetItem(int item) { }", "private void SetItem(int item) { }",
                       "public int DisplayItem(int item) { return item; }"):
            before = ordered[:4] + [f"    {method}"] + ordered[4:]
            assert list(dialogue_lifecycle_order(before, {5})), method
        hooks = ordered[:7] + ["    protected virtual void PlayReward() { }", "    protected abstract void ShowReward();"] + ordered[7:]
        assert not list(dialogue_lifecycle_order(hooks, set(range(1, len(hooks) + 1)))), "Declared extension points stay in the contract block"
        if dialogue:
            hide = "    public override void Hide(bool animate) { }"
            assert not list(dialogue_lifecycle_order(ordered[:6] + [hide] + ordered[6:], {7}))
            assert list(dialogue_lifecycle_order(ordered[:8] + [hide] + ordered[8:], {9})), "Hide precedes CleanUp"
        wrong = ordered[:]
        wrong.insert(5, wrong.pop(3))
        assert list(dialogue_lifecycle_order(wrong, set(range(1, len(wrong) + 1)))), "Construct comes before lifecycle"
        wrong = ordered[:]
        wrong.insert(7, "    private void PlayContent() { }")
        assert list(dialogue_lifecycle_order(wrong, {8})), "Helpers follow cleanup"
        wrong = ordered[:]
        wrong[4], wrong[5] = wrong[5], wrong[4]
        assert list(dialogue_lifecycle_order(wrong, {5, 6})), "Initialize precedes SubscribeUpdates"
        contract = ordered[:]
        contract[4] = "    public void Initialize() { }"
        contract[5] = "    void IWindow.SubscribeUpdates() { }"
        contract.insert(6, "    void IPointerDownHandler.OnPointerDown(PointerEventData eventData) { }")
        contract.insert(9, "    void IDisposable.Dispose() { }")
        assert not list(dialogue_lifecycle_order(contract, set(range(1, len(contract) + 1)))), "Interface lifecycle methods stay in the lifecycle block"
        late_contract = contract[:]
        late_contract[6], late_contract[7] = late_contract[7], late_contract[6]
        if dialogue:
            assert list(dialogue_lifecycle_order(late_contract, {7, 8})), "Interface methods precede public API"
        contract.insert(5, "    public void Play(Action onComplete) { }")
        assert list(dialogue_lifecycle_order(contract, {6})), "Play does not split initialization"
        static = ordered[:]
        static.insert(5, "    public static void Initialize() { }")
        assert list(dialogue_lifecycle_order(static, {6})), "Static methods are not lifecycle implementations"
        unrelated = ordered[:]
        unrelated[0] = "public class VictoryDialogue : OtherBase"
        unrelated.insert(4, unrelated.pop(6))
        assert not list(dialogue_lifecycle_order(unrelated, set(range(1, len(unrelated) + 1))))
    print("dialogue-lifecycle-order self-test ok")

    ordered = [
        "public class VictoryDialogue : DialogueBase",
        "{",
        "    protected override void Initialize() { }",
        "    public override void Hide(bool needCloseAnimation, Action onHidden)",
        "    {",
        "        base.Hide(needCloseAnimation, onHidden);",
        "        _titleReveal?.Kill();",
        "    }",
        "    protected override void CleanUp() { }",
        "    private void UpdateTitleReveal(float time) { }",
        "    private void OnVideoFrameReady(VideoPlayer player, long frame) { }",
        "    protected override void OnCloseButtonClick() { }",
        "}",
    ]
    assert not list(dialogue_lifecycle_order(ordered, set(range(1, len(ordered) + 1))))
    assert not list(override_base_first(ordered, set(range(1, len(ordered) + 1))))
    late_hide = ordered[:]
    late_hide[5], late_hide[6] = late_hide[6], late_hide[5]
    assert [number for number, _ in override_base_first(late_hide, {6})] == [7], "Own steps follow base.Hide"
    assert not list(override_base_first(late_hide, {10})), "An untouched override stays out of scope"
    loop_first = late_hide[:5] + ["        foreach (DebugStepper stepper in Steppers())", "            stepper.StopRepeat();"] + late_hide[6:]
    assert list(override_base_first(loop_first, {6})), "Control flow before the base is an own step too"

    def tap(*body):
        return ["    protected override void OnMisstapCatcherButtonClick()", "    {", *("        " + step for step in body), "    }"]

    whole = set(range(1, 20))
    base_tap, sound = "base.OnMisstapCatcherButtonClick();", "AudioService.PlayGlobalSound(AudioService.ButtonClickClip);"
    assert list(override_base_first(tap(sound, base_tap), whole)), "A sound follows the base in any override"
    assert not list(override_base_first(tap(base_tap, sound), whole))
    assert not list(override_base_first(tap("if (!IsClosable)", "    return;", "", base_tap, sound), whole)), "A guard cancels the base as well"
    assert not list(override_base_first(tap("if (!CanClose(this) ||", "    IsBusy)", "{", "    return;", "}", base_tap), whole))
    assert list(override_base_first(tap("if (!IsClosable)", "    return;", sound, base_tap), whole)), "Own steps after the guard still follow the base"
    assert list(override_base_first(tap("if (IsClosable)", "    PlayTap();", base_tap), whole)), "A branch without a return is an own step"
    assert not list(override_base_first(tap("if (IsClosable)", "    " + base_tap, "else", "    PlayTap();"), whole)), "Choosing between own and base"
    assert not list(override_base_first(tap("bool isClosed = " + base_tap, sound), whole)), "The result of the base is read first"
    wrapped = ["    protected override void Rebuild(", "        VertexHelper vertices)", "    {", "        Clear();", "        base.Rebuild(vertices);", "    }"]
    assert list(override_base_first(wrapped, whole)), "Wrapped parameters do not hide the body"
    assert not list(override_base_first(["    protected override void OnAwake() =>", "        base.OnAwake();", "", *tap(base_tap)], whole))
    print("override-base-first self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        owner = "Assets/Code/GameplayFeature.cs"
        shop = "Assets/Code/ShopFeature.cs"
        registration = "Add(systems.Create<SaveProgressOnRequestSystem>());\n"
        git("init", "-q")
        stage(owner, registration)
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
            "commit", "-qm", "Fixture")
        assert not duplicate_save_stage(cwd)
        stage(shop, registration)
        assert len(duplicate_save_stage(cwd)) == 1
        Path(cwd, shop).write_text("")
        assert len(duplicate_save_stage(cwd)) == 1, "Check the index, not the working copy"
        stage(shop, "")
        stage("Assets/Code/Tests/EditMode/ShopFeatureTests.cs", registration)
        stage("Assets/Code/Editor/Example.cs", registration)
        stage("Assets/Code/Example.cs", "// " + registration + "/* " + registration + "*/\n")
        assert not duplicate_save_stage(cwd)
        stage(shop, "Add(systems.Create<\n    SaveProgressOnRequestSystem\n>());\n")
        assert len(duplicate_save_stage(cwd)) == 1
        stage(shop, "Add(new SaveProgressOnRequestSystem(game, saveLoad));\n")
        assert len(duplicate_save_stage(cwd)) == 1
        git("rm", "--", owner)
        assert not duplicate_save_stage(cwd), "Moving the single owner is allowed"
    print("duplicate-save-stage self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def stage(path, source):
            file = Path(cwd, "src/game/Assets/Code", path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            subprocess.run(["git", "add", "--", str(file)], cwd=cwd, check=True, capture_output=True)

        def feature(namespace, name, *created, usings=()):
            lines = [f"using {using};" for using in usings]
            lines += [f"namespace {namespace}", "{", f"    public sealed class {name} : Feature", "    {"]
            lines += [f"        Add(systems.Create<{inner}>());" for inner in created]
            return "\n".join(lines + ["    }", "}", ""])

        subprocess.run(["git", "init", "-q"], cwd=cwd, check=True)
        stage("Meta/Shop/ShopFeature.cs", feature("Code.Meta.Shop", "ShopFeature", "CollectShopProductSystem"))
        stage("Meta/Features/Boosters/BoostersFeature.cs", feature("Code.Meta.Features.Boosters", "BoostersFeature"))
        stage("Gameplay/Features/Boosters/BoostersFeature.cs", feature("Code.Gameplay.Features.Boosters", "BoostersFeature"))
        stage("Common/Destruct/ProcessDestructedFeature.cs", feature("Code.Common.Destruct", "ProcessDestructedFeature"))
        meta = feature("Code.Meta", "MetaFeature", "BoostersFeature", "ShopFeature", "ProcessDestructedFeature",
                       usings=("Code.Common.Destruct", "Code.Meta.Features.Boosters", "Code.Meta.Shop"))
        gameplay_usings = ("Code.Common.Destruct", "Code.Gameplay.Features.Boosters", "Code.Meta.Shop.Systems")
        stage("Meta/MetaFeature.cs", meta)
        stage("Gameplay/GameplayFeature.cs", feature("Code.Gameplay", "GameplayFeature", "BoostersFeature", "ConfirmShopProductSystem",
                                                     "ProcessDestructedFeature", usings=gameplay_usings))
        assert not foreign_domain_feature(cwd), "Own features, a single system of another domain and shared features pass"
        stage("Gameplay/GameplayFeature.cs", feature("Code.Gameplay", "GameplayFeature", "BoostersFeature", "ShopFeature",
                                                     usings=gameplay_usings + ("Code.Meta.Shop",)))
        problems = foreign_domain_feature(cwd)
        assert len(problems) == 1 and "ShopFeature из Meta в корневой фиче Gameplay" in problems[0], problems
        stage("Meta/MetaFeature.cs", meta.replace("Code.Meta.Features.Boosters", "Code.Gameplay.Features.Boosters"))
        assert len(foreign_domain_feature(cwd)) == 2, "The using decides which of two namesakes is created"
    print("foreign-domain-feature self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        loader = "Assets/Code/StaticDataService.cs"
        constants = ("class StaticDataService\n{\n    private const string SHOP_CONFIG_PATH = \"Configs/shop\";\n"
                     "    internal const string ADJUST_CONFIG_PATH = \"Configs/adjust\";\n"
                     "    private AdjustConfig Load() => Load(ADJUST_CONFIG_PATH);\n}\n")
        git("init", "-q")
        stage(loader, constants)
        problems = unread_internal(cwd)
        assert len(problems) == 1 and "ADJUST_CONFIG_PATH" in problems[0], problems
        stage("Assets/Code/Tests/EditMode/AdjustConfigTests.cs", "Resources.Load(StaticDataService.ADJUST_CONFIG_PATH);\n")
        assert not unread_internal(cwd), "A test reader in another file justifies internal"
        stage(loader, constants.replace("internal const", "private const"))
        git("rm", "-qf", "--", "Assets/Code/Tests/EditMode/AdjustConfigTests.cs")
        assert not unread_internal(cwd)
        stage(loader, "class Box\n{\n    internal sealed class Entry { }\n    internal int Count => _items.Count;\n"
                      "    internal void Clear() { }\n}\n")
        assert sorted(problem.split(": internal ")[1].split()[0] for problem in unread_internal(cwd)) == ["Clear", "Count"], \
            "Nested types are not members"
        stage("Assets/Code/Generated/Lookup.cs", "class Lookup\n{\n    internal const int Total = 1;\n}\n")
        assert all("Generated" not in problem for problem in unread_internal(cwd))
        stage("Assets/GoogleMobileAds/Editor/Utils.cs", "class Utils\n{\n    internal const string AndroidPluginsDir = \"Assets\";\n}\n")
        assert all("GoogleMobileAds" not in problem for problem in unread_internal(cwd)), "Vendor SDK code is not ours"
    print("unread-internal self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        curtain = "Assets/Code/Infrastructure/Curtain/CurtainAnimator.cs"
        animator = ("public class CurtainAnimator : MonoBehaviour\n{\n    [SerializeField]\n    private Animator _view;\n"
                    "    private IAudioService _audioService;\n    private FirebaseApp _app;\n    private Task _loading;\n    private bool _isShowing = true;\n\n"
                    "    private void Construct(IAudioService audioService) =>\n        _audioService = audioService;\n\n"
                    "    public void Show()\n    {\n        _app = FirebaseApp.Default;\n        _loading = Load();\n        if (_isShowing)\n"
                    "            _audioService.Play(\"_audioService\");\n    }\n}\n")
        git("init", "-q")
        stage(curtain, animator)
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
            "commit", "-qm", "Fixture")
        silent = animator.replace('_audioService.Play("_audioService");', 'Log("//"); // _audioService /* */')
        stage(curtain, silent)
        problems = unread_private_field(cwd)
        assert len(problems) == 1 and "_audioService" in problems[0] and ":5:" in problems[0], problems
        stage(curtain, silent.replace('Log("//")', 'Log($"Volume: {_audioService.Volume}")'))
        assert not unread_private_field(cwd), "An interpolated string reads the field"
        stage(curtain, silent.replace("public class", "public partial class"))
        assert not unread_private_field(cwd), "Another part of the class may read the field"
        stage(curtain, animator.replace("if (_isShowing)", "if (_isShowing == true)"))
        assert not unread_private_field(cwd), "The field that was unread before this commit is not its problem"
        stage(curtain, animator.replace("_isShowing = true", "_isShowing").replace("if (_isShowing)", "_isShowing = true;"))
        assert len(unread_private_field(cwd)) == 1, "FirebaseApp is held on purpose"
        stage(curtain, silent.replace("    private IAudioService _audioService;\n", "").replace("_audioService = audioService", "Log()"))
        assert not unread_private_field(cwd)
        stage("Assets/Code/Meta/Shop/ShopService.cs", "public class ShopService\n{\n    private readonly IShop _shop;\n    private int _count;\n\n"
              "    public ShopService(IShop shop) =>\n        _shop = shop;\n\n    public void Add() =>\n        Raise(ref _count);\n}\n")
        problems = unread_private_field(cwd)
        assert len(problems) == 1 and "_shop " in problems[0], problems
    print("unread-private-field self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        shop = "src/game/Assets/Code/Meta/Shop/"
        group = "namespace Code.Meta.Shop\n{\n    public enum ShopGroup\n    {\n        Bundles = 0,\n    }\n}\n"
        def commit():
            git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
                "commit", "-qm", "Fixture")

        git("init", "-q")
        stage(shop + "Config/ShopProductData.cs", "public class ShopProductData\n{\n    public ShopGroup Group;\n}\n")
        stage(shop + "Config/ShopConfig.cs", "public class ShopConfig\n{\n    public List<ShopProductData> VisibleProductsOf(ShopGroup group) => null;\n}\n")
        stage(shop + "UI/ShopDialogue.cs", "public class ShopDialogue\n{\n    private void Show() => ShowGroup(ShopGroup.Bundles);\n}\n")
        stage("src/game/Assets/Code/Tests/EditMode/ShopConfigTests.cs", "public class ShopConfigTests\n{\n    private ShopGroup _group;\n}\n")
        stage(shop + "ShopGroup.cs", group)
        problems = enum_owner_folder(cwd)
        assert len(problems) == 1 and problems[0].startswith(shop + "ShopGroup.cs:3:") and shop + "Config/:" in problems[0], problems
        commit()
        stage(shop + "ShopGroup.cs", group.replace("Bundles = 0,", "Bundles = 0,\n        GemsPacks = 1,"))
        assert not enum_owner_folder(cwd), "An old declaration the change does not touch stays"
        git("mv", shop + "ShopGroup.cs", shop + "Config/ShopGroup.cs")
        assert not enum_owner_folder(cwd), "An enum next to its holders passes"
        commit()
        git("mv", shop + "Config/ShopGroup.cs", shop + "ShopGroup.cs")
        assert len(enum_owner_folder(cwd)) == 1, "Moving the enum above its holders is a new declaration there"
        stage(shop + "ShopComponents.cs", "[Meta] public class ShopGroupComponent : IComponent { public ShopGroup Value; }\n")
        assert not enum_owner_folder(cwd), "Holders in different subfolders make the enum module API"
        git("rm", "-qf", "--", shop + "ShopComponents.cs")
        stage("src/game/Assets/Code/Gameplay/Board/BoardHUD.cs", "public class BoardHUD\n{\n    private bool _bundles = Group == ShopGroup.Bundles;\n}\n")
        assert not enum_owner_folder(cwd), "A reader in another module makes the enum module API"
        git("rm", "-qf", "--", "src/game/Assets/Code/Gameplay/Board/BoardHUD.cs")
        stage(shop + "ShopGroup.cs", "public class ShopProductItem\n{\n    public enum ShopGroup { Bundles = 0 }\n}\n")
        assert not enum_owner_folder(cwd), "A nested enum stays with its owner"
        stage(shop + "ShopItemState.cs", "public enum ShopItemState { Locked = 0 }\n")
        stage(shop + "UI/ShopProductItem.cs", "public class ShopProductItem\n{\n    [SerializeField] private ShopItemState _state;\n}\n")
        stage(shop + "Systems/UnlockShopItemSystem.cs", "public class UnlockShopItemSystem\n{\n    private bool Locked => State == ShopItemState.Locked;\n}\n")
        problems = enum_owner_folder(cwd)
        assert len(problems) == 1 and shop + "UI/:" in problems[0], ("Not only config: the enum goes to its holders", problems)
        stage(shop + "UI/ShopProductItem.cs", "public class ShopProductItem\n{\n    private void Show() => Paint(ShopItemState.Locked);\n}\n")
        git("rm", "-qf", "--", shop + "Systems/UnlockShopItemSystem.cs")
        problems = enum_owner_folder(cwd)
        assert len(problems) == 1 and shop + "UI/:" in problems[0], ("Without holders the enum goes to its users", problems)
    print("enum-owner-folder self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        shop = "src/game/Assets/Code/Meta/Shop/"
        git("init", "-q")
        stage(shop + "ShopPurchaseData.cs", "public class ShopPurchaseData { }\npublic enum BoosterType { Broom = 0 }\n")
        stage(shop + "IStaticDataService.cs", "public interface IStaticDataService { }\npublic abstract class DialogueBase { }\n")
        stage(shop + "ISystemFactory.cs", "public interface ISystemFactory { }\n")
        stage(shop + "EntityBehaviour.cs", "public interface IEntityView { }\npublic class EntityBehaviour : MonoBehaviour, IEntityView { }\n")
        stage(shop + "ShopComponents.cs", "public class ShopProductPurchasedRequest : IComponent { public ShopPurchaseData Value; }\n")
        stage("src/game/Assets/Code/Generated/Meta/MetaEntity.cs", "public partial class MetaEntity { }\n")
        stage(shop + "Systems/CollectShopProductSystem.cs", "\n".join([
            "public class CollectShopProductSystem",
            "{",
            "    private readonly ISystemFactory _systems;",
            "    public CollectShopProductSystem(IStaticDataService staticData, IStaticDataService staticDataService) { }",
            "    private void Build(ISystemFactory systems, ISystemFactory creator) { }",
            "    private void Collect(MetaEntity storage, DialogueBase dialogue, BoosterType booster)",
            "    {",
            "        ShopPurchaseData purchase = storage.ShopProductPurchasedRequest;",
            "        ShopPurchaseData purchaseData = storage.ShopProductPurchasedRequest;",
            "        EntityBehaviour view = null;",
            "        EntityBehaviour viewPrefab = null;",
            "        EntityBehaviour prefab = null;",
            "        string text = \"ShopPurchaseData product = \";",
            "        foreach ((BoosterType boosterType, int count) in Boosters) { }",
            "    }",
            "}",
            ""]))
        problems = type_head_word(cwd)
        flagged = sorted(problem.split(": имя ")[1].split()[0] for problem in problems)
        assert flagged == ["booster", "creator", "prefab", "purchase", "staticData"], problems
    print("type-head-word self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        progress = "src/game/Assets/Code/Meta/LevelProgress/LevelProgressComponents.cs"
        entities = "src/game/Assets/Code/Progress/Data/EntitiesData.cs"
        deals = "    [Meta] public class LevelAttemptDeals : ISavedComponent { public int Value; }\n"
        board = '    [JsonProperty("pds")] public List<BoardSlotSnapshot> PreDealBoardSlotSnapshots;\n'
        git("init", "-q")
        stage(progress, deals)
        stage(entities, board)
        assert not saved_data(cwd), "The first commit has nothing to derive from"
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
            "commit", "-qm", "Fixture")
        stage(progress, deals + "    [Meta] public class ObstacleIntroDealt : ISavedComponent { public List<int> Value; }\n")
        found = saved_data(cwd)
        assert len(found) == 1 and "LevelAttemptDeals" in found[0], "The stop shows what is already saved next to the new data"
        approve("saved-data", "ObstacleIntroDealt", "the player sees it and nothing saved tells it", cwd)
        assert not saved_data(cwd), "A recorded reason lets the new data in"
        stage(progress, deals.replace("int", "long") + "    [Meta] public class ObstacleHint : IComponent { }\n")
        assert not saved_data(cwd), "Changing saved data and adding a component outside the save are not new data"
        stage("src/game/Assets/Code/Meta/LevelAttempt/LevelAttemptComponents.cs", deals)
        stage(progress, "")
        assert not saved_data(cwd), "Moving a component keeps the data"
        stage(entities, board.replace("PreDealBoardSlotSnapshots", "BoardBeforeDeal"))
        assert not saved_data(cwd), "The same key under a new name is the same data"
        stage(entities, board + "    [JsonIgnore] public int Shown;\n    public int Count => 1;\n    public void Clear()\n    {\n    }\n")
        assert not saved_data(cwd), "Only what goes to the save counts"
        stage("src/game/Assets/Code/Progress/Data/MoveSnapshot.cs", "    public class MoveSnapshot\n    {\n        public int Coins;\n    }\n")
        assert not saved_data(cwd), "A data class nothing refers to is not in the save yet"
        stage(entities, board + '    [JsonProperty("lds")] public List<int> LastMoveDealSlots = new();\n    public int Moves { get; set; }\n')
        found = saved_data(cwd)
        assert ["LastMoveDealSlots" in found[0], "Moves" in found[1], "PreDealBoardSlotSnapshots" in found[1]] == [True] * 3, found
        found = saved_key(cwd)
        assert len(found) == 1 and "«lmds»" in found[0], "A key that skips a word is unreadable, a field without a key is saved under its own name"
        stage(entities, board + '    [JsonProperty("lmds")] public List<int> LastMoveDealSlots;\n    [JsonProperty("lmsls")] public List<int> LastMoveSlots;\n')
        assert saved_key(cwd) and "«lms»" in saved_key(cwd)[0], "A letter that belongs to no word is not allowed"
        stage(entities, board + '    [JsonProperty("lms")] public int LastMoveSlot;\n    [JsonProperty("lmst")] public int LastMoveStart;\n')
        assert not saved_key(cwd), "Every word gives its first letter, a clashing key takes the next one"
        stage(entities, board.replace("PreDealBoardSlotSnapshots", "BoardBeforeDeal"))
        assert not saved_key(cwd), "The key that is already in the save stays"
        stage(entities, "")
        stage("src/game/Assets/Code/Progress/Data/BoardData.cs", board)
        assert not saved_key(cwd), "A moved field keeps its key"
    print("saved-data self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, *fields):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("\n".join(["public class " + file.stem, "{", *(f"    private {field};" for field in fields), "}", ""]))
            git("add", "--", path)

        hud = "src/game/Assets/Code/Gameplay/Level/Behaviours/LevelHUD.cs"
        git("init", "-q")
        stage(hud, "const float APPEAR_DURATION = 0.25f")
        assert not new_constant(cwd), "The first commit has nothing to compare with"
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
            "commit", "-qm", "Fixture")
        stage(hud, "const float APPEAR_DURATION = 0.3f", "const float APPEAR_DELAY = 0.3f", 'const string TITLE = "Shop"',
              "static readonly Vector3 AppearOffset = new(0f, 200f, 0f)")
        found = new_constant(cwd)
        names = [problem.split("новая константа ")[1].split(":")[0] for problem in found]
        assert names == ["APPEAR_DELAY", "TITLE", "AppearOffset"], names
        approve("constants", "APPEAR_DELAY", "the platform sets it", cwd)
        stage(hud, "const float APPEAR_DURATION = 0.3f", "const float APPEAR_DELAY = 0.3f")
        assert not new_constant(cwd), "A recorded reason lets the constant in"
        stage(hud, "const float SECONDS_IN_MINUTE = 60f", "const int NO_SLOT_INDEX = -1", "const float FULL_PERCENT = 100f",
              'const string SHOP_CONFIG_PATH = "Configs/shop"', 'const string PROGRESS_KEY = "Progress"',
              'static readonly int Appear = Animator.StringToHash("Appear")', "static readonly RaycastHit[] Hits = new RaycastHit[8]")
        assert not new_constant(cwd), "What nobody edits passes"
        stage("src/game/Assets/Code/Gameplay/Level/Behaviours/LevelHUDAnimator.cs", "const float APPEAR_DURATION = 0.25f")
        stage("src/game/Assets/Code/Tests/PlayMode/LevelHUDTests.cs", "const float TIMEOUT_SECONDS = 4f")
        assert not new_constant(cwd), "A moved constant and a test are not new constants of the game"
    print("new-constant self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        project = "src/game/"
        manifest = project + "Assets/Firebase/Editor/FirebaseAnalytics_version-13.2.0_manifest.txt"
        editor_library = project + "Assets/Firebase/Plugins/x86_64/FirebaseCppApp-13_2_0.bundle"
        git("init", "-q")
        Path(cwd, ".gitignore").write_text("*.pdb\n")
        stage(project + "Packages/manifest.json", '{"dependencies": {"com.google.external-dependency-manager": "1.2.186"}}')
        stage(manifest, "Assets/Firebase/Plugins/Firebase.App.dll\nAssets/Firebase/Plugins/Firebase.App.pdb\n"
                        "Assets/ExternalDependencyManager/Editor/Google.VersionHandler.dll\n"
                        "Assets/Firebase/Plugins/x86_64/FirebaseCppApp-13_2_0.bundle\n")
        stage(project + "Assets/Firebase/Plugins/Firebase.App.dll", "")
        assert vendor_package_files(cwd) == [f"{editor_library}: нет файла из списка пакета {manifest}: ставь пакет целиком "
                                             f"из официального дистрибутива, большие бинарники — через LFS"]
        stage(editor_library, "")
        assert not vendor_package_files(cwd), "Ignored symbols and the Assets copy of UPM EDM are not required"
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
            "commit", "-qm", "Fixture")
        git("rm", "-q", "--", editor_library)
        assert len(vendor_package_files(cwd)) == 1, "Removing a listed file touches the package"
        git("reset", "-q", "--", editor_library)
        stage(project + "Assets/Code/Example.cs", "")
        assert not vendor_package_files(cwd), "Commits outside the package are not checked"
        git("rm", "-q", "--cached", "--", editor_library)
        assert len(vendor_package_files(cwd)) == 1
        stage(project + "Assets/Plugins/Firebase/Plugins/x86_64/FirebaseCppApp-13_2_0.bundle", "")
        assert not vendor_package_files(cwd), "A package moved under Assets/Plugins keeps its files"
    print("vendor-package-files self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        settings = "src/game/ProjectSettings/ProjectSettings.asset"
        android, ios = "src/game/Assets/google-services.json", "src/game/Assets/GoogleService-Info.plist"

        def identifiers(name):
            return f"PlayerSettings:\n  applicationIdentifier:\n    Android: {name}\n    iPhone: {name}.ios\n  buildNumber:\n"

        def client(name):
            return json.dumps({"client": [{"client_info": {"android_client_info": {"package_name": name}}}]})

        git("init", "-q")
        stage(settings, identifiers("com.studio.game"))
        stage(android, client("com.studio.other"))
        assert foreign_app_config(cwd) == [f"{android}: файл приложения com.studio.other, а у проекта com.studio.game: "
                                           f"ключи и файлы из кабинетов добавляй при регистрации этого приложения, чужие убери"]
        stage(android, client("com.studio.game"))
        stage(ios, "<dict>\n\t<key>BUNDLE_ID</key>\n\t<string>com.studio.other</string>\n</dict>\n")
        assert [problem.split(":")[0] for problem in foreign_app_config(cwd)] == [ios]
        stage(ios, "<dict>\n\t<key>BUNDLE_ID</key>\n\t<string>com.studio.game.ios</string>\n</dict>\n")
        assert not foreign_app_config(cwd), "Files of this application pass"
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
            "commit", "-qm", "Fixture")
        stage("src/game/Assets/Code/Example.cs", "")
        assert not foreign_app_config(cwd), "Commits outside the settings and the files are not checked"
        stage(settings, identifiers("com.studio.renamed"))
        assert len(foreign_app_config(cwd)) == 2, "Changing the identifiers checks the files left in the project"
        git("rm", "-q", "--", android, ios)
        assert not foreign_app_config(cwd), "Removing the files of the old application is allowed"
    print("foreign-app-config self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        def audio_meta(preload):
            return (f"fileFormatVersion: 2\nAudioImporter:\n  defaultSettings:\n    loadType: 0\n    preloadAudioData: {preload}\n"
                    f"  platformSettingOverrides: {{}}\n")

        voice = "src/game/Assets/ResourcesStatic/UI/Mascot/mascot_wave.wav.meta"
        git("init", "-q")
        stage(voice, audio_meta(1))
        stage("src/game/Assets/Plugins/Vendor/Sounds/click.wav.meta", audio_meta(1))
        stage("src/game/Assets/ResourcesStatic/UI/Shop/icon.png.meta", "fileFormatVersion: 2\nTextureImporter:\n  preloadAudioData: 1\n")
        assert [problem.split(":")[0] for problem in audio_preload(cwd)] == [voice], "Only project sounds with preload are caught"
        stage(voice, audio_meta(0))
        assert not audio_preload(cwd), "A sound without preload passes"
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
            "commit", "-qm", "Fixture")
        Path(cwd, voice).write_text(audio_meta(0) + "  userData: \n")
        git("add", "--", voice)
        assert not audio_preload(cwd), "Untouched preload lines are not checked"
    print("audio-preload self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        def clips_config(*clips):
            fields = "".join(f"        public AudioClip {clip};\n" for clip in clips)
            return ("using System.Collections.Generic;\nusing UnityEngine;\n\nnamespace Code.Gameplay.Audio.Config\n{\n"
                    "    public class AudioClipsConfig : ScriptableObject\n    {\n"
                    f"        public List<AudioClip> FlyInClips;\n{fields}    }}\n}}\n")

        def audio_service(*clips):
            calls = "".join(f"            {clip}.LoadAudioData();\n" for clip in clips)
            return ("namespace Code.Gameplay.Audio.Service\n{\n    public class AudioService\n    {\n"
                    "        public void PreloadLobbySounds()\n        {\n"
                    "            foreach (AudioClip clip in FlyInClips)\n                clip.LoadAudioData();\n\n"
                    f"{calls}        }}\n    }}\n}}\n")

        config = "src/game/Assets/Code/Gameplay/Audio/Config/AudioClipsConfig.cs"
        service = "src/game/Assets/Code/Gameplay/Audio/Service/AudioService.cs"
        git("init", "-q")
        stage(config, clips_config("HitClip", "MergeClip"))
        stage(service, audio_service("HitClip"))
        stage("src/game/Assets/Plugins/Curtain/Editor/CurtainDefinition.cs",
              "public class CurtainDefinition : ScriptableObject\n{\n    public AudioClip ClickSound;\n}\n")
        assert [problem.split(":")[1] for problem in audio_prewarm(cwd)] == ["10"], "Only the config clip without prewarm is caught"
        stage(service, audio_service("HitClip", "MergeClip"))
        assert not audio_prewarm(cwd), "Clips prewarmed by name or in a loop pass"
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
            "commit", "-qm", "Fixture")
        stage(service, audio_service("HitClip"))
        assert not audio_prewarm(cwd), "Untouched clip fields are not checked"
    print("audio-prewarm self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        def scene(tag, name="'[EditorTools]'"):
            return (f"%YAML 1.1\n--- !u!1 &1078410660\nGameObject:\n  m_Name: {name}\n  m_TagString: {tag}\n"
                    f"  m_IsActive: 1\n--- !u!1 &10906720\nGameObject:\n  m_Name: Canvas\n  m_TagString: Untagged\n")

        lobby = "src/game/Assets/_Scenes/Lobby.unity"
        git("init", "-q")
        stage(lobby, scene("Untagged"))
        assert [problem.split(":")[0] for problem in editor_root_tag(cwd)] == [lobby], "A new editor root without the tag is caught"
        stage(lobby, scene("EditorOnly"))
        assert not editor_root_tag(cwd), "An editor root tagged EditorOnly passes"
        stage(lobby, scene("Untagged", "Board"))
        assert not editor_root_tag(cwd), "Other objects keep their tags"
        stage(lobby, scene("Untagged"))
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
            "commit", "-qm", "Fixture")
        assert not editor_root_tag(cwd), "Scenes outside the commit are not checked"
        stage(lobby, scene("Untagged").replace("m_Name: Canvas", "m_Name: Layout"))
        assert len(editor_root_tag(cwd)) == 1, "A layout added under an old untagged root is caught"
        stage(lobby, scene("EditorOnly").replace("m_Name: Canvas", "m_Name: Layout"))
        assert not editor_root_tag(cwd), "Tagging the old root passes"
    print("editor-root-tag self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

        def commit(message):
            git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
                "commit", "-qm", message)

        def stage(path, source):
            Path(cwd, path).write_text(source)
            git("add", "--", path)

        restored, edited = "Restored.cs", "Edited.cs"
        before = "class Example {\n    private int Value() =>\n        1 +\n        2;\n}\n"
        after = "class Example {\n    private int Value() =>\n        3;\n}\n"
        git("init", "-q")
        for path in (restored, edited):
            stage(path, before)
        commit("Base")
        default = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/origin/main", default)
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        git("checkout", "-qb", "stack-base")
        stage(restored, after)
        commit("Stack base")
        stacked_base = git("rev-parse", "HEAD")
        git("checkout", "-qb", "task")
        stage(edited, after)
        commit("Task")
        stage(restored, before)
        stage(edited, before.replace("2;", "3;"))

        real_run = subprocess.run
        pr = {"baseRefOid": default, "headRefName": "task", "state": "OPEN"}

        def with_pr(args, **kwargs):
            if args[0] == "gh":
                return subprocess.CompletedProcess(args, 0, json.dumps(pr), "")
            return real_run(args, **kwargs)

        with patch.object(subprocess, "run", side_effect=with_pr):
            assert restored_pr_base_paths(cwd, [restored, edited]) == {restored}
            assert any(problem.startswith(edited + ":") for problem in violations(cwd))
            assert not any(problem.startswith(restored + ":") for problem in violations(cwd))
            pr["baseRefOid"] = stacked_base
            assert not restored_pr_base_paths(cwd, [restored, edited])
            assert any(problem.startswith(restored + ":") for problem in violations(cwd))

        with patch.object(subprocess, "run", side_effect=with_pr) as command:
            violations(cwd)
        asked = Counter(tuple(call.args[0]) for call in command.call_args_list)
        assert max(asked.values()) == 1, f"One check asks git each question once: {asked.most_common(3)}"
    print("exact-pr-base-restoration self-test ok")

    def touched(sample):
        return set(range(1, len(sample) + 1))

    fits = ["            if (slot.Id == target.Id ||",
            "                slot.ParentBoardId != target.ParentBoardId ||",
            "                !slot.isSlotUnlocked)",
            "            {", "                continue;", "            }"]
    assert len(list(needless_wrap(fits, touched(fits)))) == 1, "A wrapped condition that fits the 120 guide is joined"
    assert not list(needless_wrap(fits, {5})), "Untouched conditions stay"
    tolerated_condition = ["            if (sourceSlot.Id == target.Id ||",
                           "                sourceSlot.ParentBoardId != target.ParentBoardId ||",
                           "                !sourceSlot.isSlotUnlocked)", "            {", "                continue;", "            }"]
    assert not list(needless_wrap(tolerated_condition, touched(tolerated_condition))), "A condition of 121–140 may stay wrapped"
    long_condition = ["                if (fromSlot.ParentBoardId != boardId ||", "                    !fromSlot.isSlotUnlocked ||",
                      "                    (fromSlot.isSlotFilled && fromSlot.isSlotSingleCoinNumber))", "                {",
                      "                    continue;", "                }"]
    assert not list(needless_wrap(long_condition, touched(long_condition))), "A condition over 140 is wrapped by connectives"
    call = ["            _introLoadingService.SetProgress(IntroLoadingStage.SceneInitialization,", "                progress);"]
    assert len(list(needless_wrap(call, touched(call)))) == 1, "A wrapped call that fits the 120 guide is joined"
    tolerated = ["            _introLoadingService.SetProgress(IntroLoadingStage.SceneInitialization,",
                 "                (float)completedSteps / INITIALIZATION_STEPS_COUNT);"]
    assert not list(needless_wrap(tolerated, touched(tolerated))), "Between 120 and 140 one line is allowed, not required"
    column = ["                _heartsUIService.Update(", "                    hearts.Hearts,", "                    _heartsConfig.MaxHearts,",
              "                    TimeLeftToFullRestore(hearts));"]
    assert len(list(needless_wrap(column, touched(column)))) == 1, "Arguments one per line that fit the guide are joined"
    tail = ["                    bool hasExtraTray = storage.TryBuyBoosterIfNeeded(BoosterType.ExtraTray, extraTray.PriceGems,",
            "                        extraTray.PurchaseCount, out bool bought);"]
    assert not list(needless_wrap(tail, touched(tail))), "A compact tail over 140 stays"
    text_argument = ["            EditorUtility.DisplayDialog(\"Invalid Folder\", \"Select a folder inside this Unity project's Assets directory.\",",
                     "                \"OK\", \"Cancel\", \"Never ask again in this editor session\");"]
    assert not list(needless_wrap(text_argument, touched(text_argument))), "Text literals count by their length"
    structural = [
        ["            return lowerCoin != null &&", "                   lowerCoin.CoinNumber == coin.CoinNumber;"],
        ["            int hiddenCoins = isHidden", "                ? coinsToDeal - openTopCoins", "                : 0;"],
        ["            CreateEntity.Empty()", "                .isSaveProgressRequest = true;"],
        ["            _group = game.GetGroup(GameMatcher", "                .AllOf(GameMatcher.Slot));"],
        ["            if (ready)", "                return;"],
        ["            foreach (GameEntity slot in _slots)", "                slot.isSlotFilled = false;"],
        ["        [Header(\"Sounds\")]", "        [SerializeField] private AudioClip _clip;"],
        ["        bool TryGetPraiseBefore(int step,", "            out LocalizedString praise);"],
        ["            dialogue.Closed += () =>", "                OnDialogueClosed(dialogue);"],
        ["            if (slotSnapshot.Obstacles is { Count: 0 })", "                slotSnapshot.Obstacles = null;"],
        ["            string message = \"first part\" +", "                \"second part\";"],
        ["            string text = @\"first", "second\";"],
    ]
    for sample in structural:
        assert not list(needless_wrap(sample, touched(sample))), sample
    relay = ["                    bool hasReroll = storage.TryBuyBoosterIfNeeded(BoosterType.Reroll, reroll.PriceGems,",
             "                        reroll.PurchaseCount, out bool bought);", "                    if (!hasReroll)", "                        return false;"]
    assert any("hasReroll" in message for _, message in needless_wrap(relay, touched(relay))), "A bool relayed to the next if goes into the condition"
    used_twice = relay + ["                    Log(hasReroll);"]
    assert not any("hasReroll" in message for _, message in needless_wrap(used_twice, touched(used_twice))), "A bool read again is a name"
    long_relay = ["                bool magnetStillHits = TryPlanMagnetMove(request.UseMagnetRequest, coinUnlock.MaxUnlockedCoinNumber,",
                  "                    out GameEntity target, out List<GameEntity> movingCoins);", "                if (!magnetStillHits)",
                  "                    continue;"]
    assert any("сократи вызов" in message for _, message in needless_wrap(long_relay, touched(long_relay))), "A relayed call over 140 is shortened"
    predicate = ["                bool sameRequest = request.isEnabled && request.creationIndex == creationIndex && request.hasBoosterMascotPlaying &&",
                 "                    request.BoosterMascotPlaying == BoosterType.Magnet;", "                if (sameRequest)", "                    continue;"]
    assert not list(needless_wrap(predicate, touched(predicate))), "A wrapped predicate over 140 is not a relayed call"
    print("needless-wrap self-test ok")

    injected = ["public class BoosterMascotDialogue : DialogueBase", "{", "    [Inject]", "    private void Construct(ILogger logger) { }", "",
                "    private VideoClip VideoOf(BoosterType boosterType) =>", "        boosterType switch",
                "        {", "            _ => throw new ArgumentOutOfRangeException(nameof(boosterType), boosterType, null)", "        };", "}"]
    assert [number for number, _ in direct_throws(injected, touched(injected))] == [9], "A class with [Inject] throws through the provider"
    assert not list(direct_throws(injected, {1, 2})), "Untouched throws stay"
    system = ["public class MergeCoinsSystem : IExecuteSystem", "{", "    public MergeCoinsSystem(GameContext game, IAudioService audioService) { }",
              "    private void Fail() =>", "        throw new InvalidOperationException(\"Coin unlock progress was not initialized.\");", "}"]
    assert [number for number, _ in direct_throws(system, touched(system))] == [5], "A system with services throws through the provider"
    no_container = [
        ["public static class BoosterInventoryExtensions", "{", "    public static void Spend(this MetaEntity storage, IAudioService audio) =>",
         "        throw new ArgumentOutOfRangeException(nameof(storage));", "}"],
        ["public class BoostersConfig : ScriptableObject", "{", "    public BoosterData GetBooster(BoosterType booster) =>",
         "        throw new InvalidOperationException($\"Booster data for {booster} was not found.\");", "}"],
        ["public class SlotSnapshot", "{", "    public SlotSnapshot(IReadOnlyList<int> coins) =>",
         "        throw new ArgumentException(\"At least one coin is required.\", nameof(coins));", "}"],
        ["public class LoadingService", "{", "    [Inject]", "    private void Construct(ILogger logger) { }",
         "    private void Cancel() =>", "        throw new OperationCanceledException();", "}"],
    ]
    for sample in no_container:
        assert not list(direct_throws(sample, touched(sample))), sample[0]
    print("direct-throw self-test ok")

    wrapper = ["public class LobbyEnterState", "{", "    public void Enter()", "    {", "        InitializeAudio();", "    }", "",
               "    private void InitializeAudio()", "    {", "        _audioService.PreloadLobbySounds();", "    }", "}"]
    path = "Assets/Code/Infrastructure/States/LobbyEnterState.cs"
    assert len(list(one_line_wrapper(wrapper, {8, 9, 10, 11}, path))) == 1, "A one-line method with one call is written in place"
    assert len(list(one_line_wrapper(wrapper, {5}, path))) == 1, "A new call to a one-line method is caught"
    assert not list(one_line_wrapper(wrapper, {3}, path)), "Untouched wrappers stay"
    expression = wrapper[:7] + ["    private void InitializeAudio() =>", "        _audioService.PreloadLobbySounds();", "}"]
    assert len(list(one_line_wrapper(expression, touched(expression), path))) == 1, "Expression bodies count as one line"
    allowed = [
        wrapper[:4] + ["        InitializeAudio();", "        InitializeAudio();"] + wrapper[5:],
        wrapper[:4] + ["        _button.onClick.AddListener(InitializeAudio);"] + wrapper[5:],
        wrapper[:9] + ["        CreateEntity.Empty()", "            .isSaveProgressRequest = true;"] + wrapper[10:],
        wrapper[:7] + ["    private bool IsReady()", "    {", "        return _audioService.IsReady();", "    }", "}"],
    ]
    for sample in allowed:
        assert not list(one_line_wrapper(sample, touched(sample), path)), sample
    assert not list(one_line_wrapper(wrapper, touched(wrapper), "Assets/Code/Infrastructure/Installers/BootstrapInstaller.cs")), "Installer bindings"
    assert not list(one_line_wrapper(wrapper, touched(wrapper), "Assets/Code/Tests/PlayMode/LobbyTests.cs")), "Tests"
    print("one-line-wrapper self-test ok")

    def marking_system(execute, helper):
        return ["public class MarkBoardNoMovesSystem : IExecuteSystem", "{", *execute, "", *helper, "}"]

    hidden = ["    public void Execute()", "    {", "        foreach (GameEntity board in _boards.GetEntities(_buffer))",
              "            board.isBoardNoMoves = HasNoMoves(board.Id);", "    }"]
    search = ["    private bool HasNoMoves(int boardId)", "    {", "        foreach (GameEntity slot in _slots)", "        {",
              "            if (slot.ParentBoardId == boardId)", "                return false;", "        }", "", "        return true;", "    }"]
    system_path = "Assets/Code/Board/Systems/MarkBoardNoMovesSystem.cs"
    source = marking_system(hidden, search)
    everything = set(range(1, len(source) + 1))
    assert [number for number, _ in hidden_system_work(source, everything, system_path)] == [3], "The whole work in a helper"
    assert [number for number, _ in hidden_system_work(source, {13}, system_path)] == [3], "A change inside the helper"
    assert not list(hidden_system_work(source, {1}, system_path)), "Untouched code stays"
    assert not list(hidden_system_work(source, everything, "Assets/Code/Board/BoardFactory.cs")), "Only systems"
    arrow = marking_system(["    public void Execute() =>", "        HasNoMoves(_boardId);"], search)
    assert len(list(hidden_system_work(arrow, set(range(1, len(arrow) + 1)), system_path))) == 1, "An expression body hides it too"
    guarded = [*hidden[:3], "        {", "            if (board.isBoardLeaving)", "                continue;", ""]
    compound = ["    private bool HasNoMoves(int boardId) =>", "        _slots.count == boardId ||", "        _boards.count > 0;"]
    for execute, helper, why in (
            ([*guarded, "            board.isBoardNoMoves = HasNoMoves(board.Id);", "        }", "    }"], search, "Skipping an entity is not a step"),
            ([*guarded, "            board.isBoardNoMoves = HasNoMoves(board.Id);", "        }", "    }"], compound, "A compound condition is a decision"),
            ([*guarded, "            bool noMoves = HasNoMoves(board.Id);", "            _boardService.UpdateNoMoves(noMoves);", "        }", "    }"],
             search, "The next line only passes the result on"),
            ([*hidden[:3], "        {", "            if (HasNoMoves(board.Id))", "            {", "                CreateEntity.Empty()",
              "                    .isSaveProgressRequest = true;", "            }", "        }", "    }"], search, "The work is in the condition")):
        caught = marking_system(execute, helper)
        assert len(list(hidden_system_work(caught, set(range(1, len(caught) + 1)), system_path))) == 1, why
    for execute, helper, why in (
            ([*hidden[:4], "", "        HasNoMoves(0);", "    }"], search, "Several steps"),
            ([*guarded, "            bool noMoves = HasNoMoves(board.Id);", "            _boardService.UpdateSpawned(true);", "        }", "    }"],
             search, "Another step stands nearby"),
            ([*hidden[:3], "        {", "            if (HasNoMoves(board.Id))", "                _boardService.ShowHint();", "            else",
              "                _boardService.HideHint();", "        }", "    }"], search, "The fork is visible"),
            (hidden, ["    private bool HasNoMoves(int boardId) =>", "        _slots.count == boardId;"], "A calculation without selections"),
            (hidden, ["    private bool HasNoMoves(int boardId)", "    {", "        return _slots", "            .Boards()", "            .Contains(boardId);", "    }"], "A chain")):
        silent = marking_system(execute, helper)
        assert not list(hidden_system_work(silent, set(range(1, len(silent) + 1)), system_path)), why
    print("hidden-system-work self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        def system(lines):
            body = "\n".join(f"        Step{index}();" for index in range(lines))
            return f"public class BuySlotSystem\n{{\n    public void Execute()\n    {{\n{body}\n    }}\n}}\n"

        buy = "Assets/Code/Interact/Systems/BuySlotSystem.cs"
        deal = "Assets/Code/Deal/Systems/DealCoinsSystem.cs"
        git("init", "-q")
        stage(buy, system(30))
        stage(deal, system(43))
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid", "commit", "-qm", "Fixture")
        stage(buy, system(31))
        assert len(execute_length(cwd)) == 1, "Execute grown over 30"
        stage(buy, system(30))
        stage(deal, system(43).replace("Step0", "Renamed"))
        assert not execute_length(cwd), "An old long Execute the change does not grow stays"
        stage(deal, system(42))
        assert not execute_length(cwd), "Shortening a long Execute passes"
        stage(deal, system(44))
        assert len(execute_length(cwd)) == 1, "Growing a long Execute fails"
        stage(deal, system(43))
        stage("Assets/Code/Board/Systems/NewSystem.cs", system(31))
        assert len(execute_length(cwd)) == 1, "A new Execute over 30"
        stage("Assets/Code/Board/Systems/NewSystem.cs", system(30))
        stage("Assets/Code/Tests/PlayMode/FakeSystem.cs", system(40))
        assert not execute_length(cwd), "Tests stay out"
    print("execute-length self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            git("add", "--", path)

        emit = "Assets/Code/Simulation/Systems/EmitTickSystem.cs"
        timer = "Assets/Code/Infrastructure/TimerExecuteSystem.cs"
        git("init", "-q")
        stage(timer, "public abstract class TimerExecuteSystem : IExecuteSystem\n{\n}\n")
        stage(emit, "public class EmitTickSystem : TimerExecuteSystem\n{\n}\n")
        stage("Assets/Code/View.cs", "public class View : MonoBehaviour\n{\n}\n")
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid", "commit", "-qm", "Fixture")
        stage(emit, "public class EmitTickSystem : IExecuteSystem\n{\n}\n")
        problems = dropped_base_class(cwd)
        assert len(problems) == 1 and "EmitTickSystem больше не наследует TimerExecuteSystem" in problems[0], problems
        stage(emit, "public class EmitTickSystem\n{\n}\n")
        assert len(dropped_base_class(cwd)) == 1, "A class left without any base is caught too"
        stage("Assets/Code/Infrastructure/PauseTimerSystem.cs", "public abstract class PauseTimerSystem : TimerExecuteSystem\n{\n}\n")
        stage(emit, "public class EmitTickSystem : PauseTimerSystem\n{\n}\n")
        assert not dropped_base_class(cwd), "An heir of the former base passes"
        stage(emit, "public class EmitTickSystem : TimerExecuteSystem, ICleanupSystem\n{\n}\n")
        stage("Assets/Code/View.cs", "public class View\n{\n}\n")
        assert not dropped_base_class(cwd), "An added interface and an engine base stay out"
        stage(timer, "public abstract class IntervalExecuteSystem : IExecuteSystem\n{\n}\n")
        stage("Assets/Code/Infrastructure/PauseTimerSystem.cs", "public abstract class PauseTimerSystem : IntervalExecuteSystem\n{\n}\n")
        stage(emit, "public class EmitTickSystem : IntervalExecuteSystem\n{\n}\n")
        assert not dropped_base_class(cwd), "A renamed base passes"
    print("dropped-base-class self-test ok")

    with tempfile.TemporaryDirectory() as cwd:
        def stage(path, source):
            file = Path(cwd, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source)
            subprocess.run(["git", "add", "--", path], cwd=cwd, check=True, capture_output=True)

        subprocess.run(["git", "init", "-q"], cwd=cwd, check=True, capture_output=True)
        stage("Assets/Code/Meta/ActualizeProgressState.cs", "public class ActualizeProgressState\n{\n    _feature = _systems.Create<ActualizationFeature>();\n}\n")
        stage("Assets/Code/Meta/MetaFeature.cs", "public class MetaFeature : Feature\n{\n    Add(systems.Create<EmitTickSystem>(1f));\n    Add(systems.Create<SimulationFeature>());\n}\n")
        stage("Assets/Code/Meta/CoinsFeature.cs", "public class CoinsFeature : Feature\n{\n    Add(systems.Create<RefreshCoinsSystem>());\n}\n")
        stage("Assets/Code/Meta/EmitTickSystem.cs", "using Code.Meta.HeartsFeature;\npublic class EmitTickSystem\n{\n    // HeartsFeature\n    string _name = \"HeartsFeature\";\n}\n")
        stage("Assets/Code/Tests/EditMode/HeartsSystem.cs", "public class HeartsSystem\n{\n    _feature = systems.Create<HeartsFeature>();\n}\n")
        assert not feature_owner(cwd), "States, feature lists, tests, comments and usings pass"
        stage("Assets/Code/Meta/ActualizeProgressSystem.cs", "public class ActualizeProgressSystem\n{\n    private readonly ActualizationFeature _feature;\n    _feature = systems.Create<ActualizationFeature>();\n    _feature.Execute();\n}\n")
        problems = feature_owner(cwd)
        assert len(problems) == 2 and all("внутри системы" in problem for problem in problems), problems
        stage("Assets/Code/Meta/SimulationService.cs", "public class SimulationService\n{\n    private MetaFeature _feature;\n    _feature = new MetaFeature(systems);\n}\n")
        problems = feature_owner(cwd)
        assert len(problems) == 3 and "MetaFeature хранится в сервисе" in problems[-1], problems
        stage("Assets/Code/Meta/SimulationService.cs", "public class SimulationService\n{\n    public void Initialize(MetaFeature feature)\n    {\n        SimulationFeature simulationFeature = _systems.Create<SimulationFeature>();\n    }\n}\n")
        assert len(feature_owner(cwd)) == 2, "A service may create a feature for one run"
        stage("Assets/Code/Meta/SimulationRunner.cs", "public class SimulationRunner\n{\n    _feature = new MetaFeature(systems);\n}\n")
        problems = feature_owner(cwd)
        assert len(problems) == 3 and "MetaFeature создаётся вне состояния игры" in problems[-1], problems
        stage("Assets/Code/Meta/ActualizationFeature.cs", "public class ActualizationFeature : Feature\n{\n    public override void Execute()\n    {\n        base.Execute();\n    }\n}\n")
        problems = feature_owner(cwd)
        assert len(problems) == 4 and any("у фичи своё тело Execute" in problem for problem in problems), problems
        stage("Assets/Code/Meta/ActualizationFeature.cs", "public class ActualizationFeature : Feature\n{\n    Add(systems.Create<SimulationFeature>());\n}\n")
        problems = feature_owner(cwd)
        assert len(problems) == 4 and any("это SimulationFeature: обёртка лишняя" in problem for problem in problems), problems
    print("feature-owner self-test ok")

    component_lines = ["[Game, Meta] public class Gems : ISavedComponent { public int Value; }",
                       "[Game] public class DebugGems : IComponent { public int Value; }",
                       "[Game, Meta] public class Id : IComponent { [PrimaryEntityIndex] public int Value; }",
                       "[Game, Input, Meta] public class Destructed : IComponent { }",
                       "[Game, Event(EventTarget.Self)] public class Animating : IComponent { }",
                       "[Meta, ComponentName(\"Game\")] public class Hearts : ISavedComponent { public int Value; }",
                       "[Game][Meta] public class Hearts : IComponent { }"]
    flagged = [number for number, _ in component_context(component_lines, set(range(1, len(component_lines) + 1)))]
    assert flagged == [1, 7], flagged
    print("component-context self-test ok")

    purchase_lines = ["public class BuyHeartsSystem : IExecuteSystem",
                      "private bool TryBuyExtraTrayIfNeeded(MetaEntity storage)",
                      "if (!storage.TryPurchaseBoosterIfNeeded(boosterType, out bool bought))",
                      "foreach (GameEntity buyAction in _buyActions)",
                      "public int BoughtCount => _boughtCount;",
                      "DTDAccrualType accrualType = source == \"iap\" ? DTDAccrualType.Bought : DTDAccrualType.Earned;",
                      "_dialogueService.Open<BuyTrayDialogue>(DialogueOpenMode.PushHidePrevious);",
                      "string eventName = \"buy_tray\"; // buy",
                      "if (!TryPurchaseTray(storage, trayUnlock))",
                      "return bought;",
                      "private readonly IGroup<GameEntity> _buyActions;"]
    every_line = set(range(1, len(purchase_lines) + 1))
    flagged = [number for number, _ in purchase_word(purchase_lines, every_line, "src/game/Assets/Code/Meta/Shop/PurchaseSystem.cs")]
    assert flagged == [1, 2, 3, 4, 5, 11], flagged
    assert not list(purchase_word(purchase_lines, every_line, "src/game/Assets/Plugins/Store/Store.cs")), "SDK code stays out"
    print("purchase-word self-test ok")

    progress_lines = ["[JsonProperty(\"t\")] public bool TurnedOn = true;",
                      "public int Launches { get; set; } = 1;",
                      "public string Language = \"en\";",
                      "[JsonProperty(\"bss\")] public List<BoardSlotSnapshot> LevelStartBoardSlotSnapshots = new();",
                      "public EntitiesData EntitiesData = new EntitiesData();",
                      "public bool IsFull => Count == Capacity;",
                      "public const int NO_CAPACITY = -1;",
                      "public List<int> LastMoveDealSlots = null;",
                      "public void Add(int count = 1)"]
    every_line = set(range(1, len(progress_lines) + 1))
    flagged = [number for number, _ in progress_data_default(progress_lines, every_line, "src/game/Assets/Code/Progress/Data/ProgressData.cs")]
    assert flagged == [1, 2, 3], flagged
    assert not list(progress_data_default(progress_lines, every_line, "src/game/Assets/Code/Gameplay/Deal/DealConfig.cs")), "only progress data"
    print("progress-data-default self-test ok")

    animator_path = "src/game/Assets/Code/Gameplay/Coins/CoinAnimator.cs"
    fractions = ["float swingDuration = ShakeDuration * 0.375f;",
                 ".Append(transform.DOMove(target, ShakeDuration * .25f))",
                 ".Insert(delay + 0.5f * MoveDuration, scale)",
                 ".Append(transform.DOMove(target, ShakeOutDuration).SetEase(ShakeEase))",
                 "float delay = order * MoveDelayBetweenCoins;",
                 "float total = MoveDuration * 2;",
                 "string text = \"Duration * 0.5f\";"]
    flagged = [number for number, _ in duration_fraction(fractions, set(range(1, len(fractions) + 1)), animator_path)]
    assert flagged == [1, 2, 3], flagged
    assert not list(duration_fraction(fractions, {1}, "src/game/Assets/Code/Tests/PlayMode/CoinTests.cs")), "Tests stay out"
    emits = ["private void EmitSlotAnimationFinished(int slotId)",
             "private static void EmitMissClick(int interactTicket)",
             "public EmitTickSystem(IStaticDataService staticData, ITimeProvider time)",
             "EmitMissClick(interactTicket);",
             "private void CreateSlotAnimationFinishedRequest(int slotId)"]
    flagged = [number for number, _ in emit_method_name(emits, set(range(1, len(emits) + 1)), animator_path)]
    assert flagged == [1, 2], flagged
    print("duration-fraction and emit-method self-test ok")
    timers = ["DOVirtual.DelayedCall(FrameHideDelay, HideFrame);",
              ".SetDelay(TitleRevealDelay)",
              "return DOTween.Sequence()",
              "    .Sequence()",
              "DOVirtual",
              "    .DelayedCall(delay, Restore);",
              "_doTweenService.CreateSequence(ref _sequence)",
              ".AppendInterval(FrameHideDelay)",
              "string text = \"DOVirtual.DelayedCall(1f)\";",
              ".Append(DOVirtual.Float(0f, duration, duration, UpdateTitleReveal))"]
    flagged = [number for number, _ in tween_timer(timers, set(range(1, len(timers) + 1)), animator_path)]
    assert flagged == [1, 2, 3, 4, 6], flagged
    service = ["public class DoTweenService : IDoTweenService", "    sequence = DOTween.Sequence();"]
    assert not list(tween_timer(service, {2}, "src/game/Assets/Code/Gameplay/DoTween/DoTweenService.cs")), "service stays out"
    assert not list(tween_timer(timers, {1}, "src/game/Assets/Code/Tests/PlayMode/CoinTests.cs")), "Tests stay out"
    print("tween-timer self-test ok")
    lifetime = [".SetLink(gameObject);",
                "CoinItem.transform.DOComplete();",
                "_hand.DOKill();",
                "_doTweenService.Kill(ref _sequence);",
                "string text = \".SetLink(gameObject)\";",
                "_doTweenService.CreateSequence(ref _landingSequence)"]
    flagged = [number for number, _ in tween_lifetime_call(lifetime, set(range(1, len(lifetime) + 1)), animator_path)]
    assert flagged == [1, 2, 3], flagged
    assert not list(tween_lifetime_call(lifetime, {1}, "src/game/Assets/Code/Tests/PlayMode/CoinTests.cs")), "Tests stay out"
    print("tween-lifetime self-test ok")
    manual = ["_progressTween.ManualUpdate(deltaTime, deltaTime);",
              "    .SetUpdate(UpdateType.Manual);",
              "    .SetEase(Ease.Linear);",
              "string text = \".ManualUpdate(1f, 1f)\";",
              "    .SetUpdate(UpdateType.Normal, true);"]
    flagged = [number for number, _ in tween_manual_update(manual, set(range(1, len(manual) + 1)), animator_path)]
    assert flagged == [1, 2], flagged
    assert not list(tween_manual_update(manual, {1}, "src/game/Assets/Code/Tests/PlayMode/BoardTests.cs")), "Tests stay out"
    print("tween-manual-update self-test ok")
    sources = ["[field: SerializeField] private AudioSource VoiceSource { get; set; }",
               "[SerializeField] private AudioSource _voiceSource;",
               "public AudioSource VoiceSource;",
               "private AudioSource _voiceSource;",
               "public AudioSource PlayGlobalSound(AudioClip clip)",
               "[field: SerializeField] private VideoPlayer Player { get; set; }"]
    flagged = [number for number, _ in view_audio_source(sources, set(range(1, len(sources) + 1)), animator_path)]
    assert flagged == [1, 2, 3], flagged
    assert not list(view_audio_source(sources, {1}, "src/game/Assets/Code/Tests/PlayMode/MascotTests.cs")), "Tests stay out"
    print("view-audio-source self-test ok")
    plugin = ["public class CurtainProgressFill : MonoBehaviour",
              "public interface IIntroCurtainService",
              "public class NativeIntroCurtainService : IIntroCurtainService"]
    runtime_path = "src/game/Assets/Plugins/CurtainForge/Runtime/CurtainProgressFill.cs"
    flagged = [number for number, _ in curtain_plugin_component(plugin, {1, 2, 3}, runtime_path)]
    assert flagged == [1], flagged
    project_path = "src/game/Assets/Code/Infrastructure/Curtain/Intro/CurtainIntroAnimator.cs"
    assert not list(curtain_plugin_component(plugin, {1}, project_path)), "project code stays out"
    print("curtain-plugin-component self-test ok")
    paths = ['private const string TERMS_PAGE = "Assets/ResourcesRaw/Sprites/cont - terms/";',
             'public string IOSBundlePath = "Assets/Plugins/CurtainForge/Native/iOS/CurtainIntro.bundle~";',
             'string[] found = AssetDatabase.FindAssets("t:CurtainDefinition");']
    editor_path = "src/game/Assets/Plugins/CurtainForge/Editor/Export/CurtainForgeBatch.cs"
    flagged = [number for number, _ in curtain_plugin_asset_path(paths, {1, 2, 3}, editor_path)]
    assert flagged == [1], flagged
    assert not list(curtain_plugin_asset_path(paths, {1}, "src/game/Assets/Code/Editor/BoardExport.cs")), "project code stays out"
    print("curtain-plugin-asset-path self-test ok")
    inserts = ["    .InsertCallback(delay + DealDuration, PlayHiddenCoinsCoverSway)",
               "    .AppendCallback(HiddenCoinsCoverAnimator.PlaySway)",
               "_confettiSequence.InsertCallback(delay, blastParticle.Play);",
               "string text = \".InsertCallback(1f, Play)\";"]
    flagged = [number for number, _ in tween_insert_callback(inserts, set(range(1, len(inserts) + 1)), animator_path)]
    assert flagged == [1], flagged
    assert not list(tween_insert_callback(inserts, {1}, "src/game/Assets/Code/Tests/PlayMode/CoinTests.cs")), "Tests stay out"
    print("tween-insert-callback self-test ok")
    fields = ["private readonly Dictionary<int, int> _hiddenGroupArrivals = new();",
              "private readonly HashSet<int> _shownIds = new();",
              "private readonly List<GameEntity> _dealtCoinBuffer = new(64);",
              "private Dictionary<int, int> CaptureResinNeighbors(int fromSlotId, int toSlotId)",
              "    Dictionary<int, int> previousNeighbors = new();",
              "private static readonly Dictionary<ObstacleType, int> _limits;"]
    system_path = "src/game/Assets/Code/Gameplay/Features/Deal/Systems/ApplyDealArrivalSystem.cs"
    flagged = [number for number, _ in system_collection_field(fields, set(range(1, len(fields) + 1)), system_path)]
    assert flagged == [1, 2, 6], flagged
    service_path = "src/game/Assets/Code/Gameplay/Features/Deal/Service/DealService.cs"
    assert not list(system_collection_field(fields, {1}, service_path)), "only systems"
    print("system-collection-field self-test ok")
    windows = ["private readonly IDialogueFactory _dialogueFactory;",
               "public MagnetHintUIService(IDialogueFactory dialogueFactory) =>",
               "private readonly IDialogueService _dialogueService;",
               "private readonly IHandHintFactory _handHintFactory;",
               "string text = \"IDialogueFactory\";"]
    bypass_path = "src/game/Assets/Code/Gameplay/Features/Boosters/Service/MagnetHintUIService.cs"
    flagged = [number for number, _ in window_factory_bypass(windows, set(range(1, len(windows) + 1)), bypass_path)]
    assert flagged == [1, 2], flagged
    for owner_path in ("Gameplay/Dialogues/Service/DialogueService.cs", "Infrastructure/Installers/UIInitializer.cs",
                       "Tests/PlayMode/MagnetHintTests.cs"):
        assert not list(window_factory_bypass(windows, {1}, "src/game/Assets/Code/" + owner_path)), owner_path
    print("window-factory-bypass self-test ok")
    closing = ["if (_dialogueService.OpenDialogue is MagnetHintDialogue)",
               "if (_dialogueService.OpenDialogue is not MagnetHintDialogue { Shown: true })",
               "if (dialogue.GetType() == typeof(MagnetHintDialogue))",
               "_dialogueService.Close(_dialogueService.OpenDialogue, checkForPossibility: true);",
               "_dialogueService.Open<LevelVictoryDialogue>();",
               "string text = \"this is MagnetHintDialogue\";"]
    handler_path = "src/game/Assets/Code/Infrastructure/BackButton/BackButtonHandler.cs"
    every = set(range(1, len(closing) + 1))
    flagged = [number for number, _ in window_type_in_infrastructure(closing, every, handler_path)]
    assert flagged == [1, 2, 3], flagged
    system_path = "src/game/Assets/Code/Gameplay/Features/Interact/Systems/DetectBoardClickSystem.cs"
    assert not list(window_type_in_infrastructure(closing, every, system_path)), "only infrastructure"
    print("window-type-in-infrastructure self-test ok")
    foreign = ["_dialogueService.Close(_dialogueService.OpenDialogue);",
               "if (_dialogueService.OpenDialogue is ShopDialogue shopDialogue)",
               "    _dialogueService.Close(shopDialogue);",
               "ShopDialogue queuedDialogue = _dialogueService.GetQueuedDialogue<ShopDialogue>();",
               "_dialogueService.Close(queuedDialogue);",
               "_dialogueService.OpenDialogue.Close();",
               "DialogueService.Close(this);",
               "LoadingDialogue dialogue = _dialogueService.Open<LoadingDialogue>();",
               "_dialogueService.Close(dialogue);",
               "_dialogueService.Close(_loadingDialogue);",
               "_dialogueService.CloseAllDialogues();",
               "(_dialogueService.IsQueueEmpty || _dialogueService.OpenDialogue is MagnetHintDialogue { Shown: true })"]
    every = set(range(1, len(foreign) + 1))
    shop_path = "src/game/Assets/Code/Meta/Shop/Systems/CollectShopProductSystem.cs"
    flagged = [number for number, _ in foreign_window_close(foreign, every, shop_path)]
    assert flagged == [1, 3, 5, 6], flagged
    assert not list(foreign_window_close(foreign, every, handler_path)), "the back button closes any window"
    print("foreign-window-close self-test ok")
    flow = ["private bool CanShowDialogue => _curtainService.IsHidden;",
            "_dialogueService.IsDialogueTypeQueued<BoardCompleteDialogue>();",
            "PurchaseCompleteDialogue dialogue = _dialogueService.Open<PurchaseCompleteDialogue>(DialogueOpenMode.PushKeepPrevious);",
            "_lobbyFlowStateMachine.Enter<PlayRewardsAnimationState>();"]
    assert [number for number, _ in flow_window_in_system(flow, {4}, shop_path)] == [2, 3], "the window belongs to the flow"
    assert not list(flow_window_in_system(flow[:3] + ["_stateMachine.Enter<RestartLevelState>();"], {1, 2, 3, 4}, shop_path))
    assert not list(flow_window_in_system(flow, {1, 2, 3, 4}, "src/game/Assets/Code/Meta/Lobby/States/FlowStates/DisplayState.cs"))
    assert not list(flow_window_in_system(["_lobbyFlowStateMachine.Enter<DisplayBoardCompleteDialogueState>();"], {1}, shop_path))
    print("flow-window-in-system self-test ok")
    sources = ["private CancellationTokenSource _animationCancellation;", "private CancellationTokenSource _cts;",
               "private CancellationTokenSource _animationCts;", "using CancellationTokenSource cts = new CancellationTokenSource();",
               "CancellationTokenSource source = CancellationTokenSource.CreateLinkedTokenSource(token);",
               "_cts = new CancellationTokenSource();", "private readonly List<CancellationTokenSource> _sources = new();"]
    flagged = [number for number, _ in cancellation_source_name(sources, set(range(1, len(sources) + 1)))]
    assert flagged == [1, 5], flagged
    print("cancellation-source-name self-test ok")
    flight = ["public class RewardFlight : MonoBehaviour", "{", "    [field: SerializeField] public float NextFlightDelay { get; private set; }",
              "    public bool CanPlay(Dictionary<RewardType, int> rewards) =>", "        rewards.ContainsKey(Type);",
              "    public Sequence Play(float flightDelay, Camera camera)", "    {", "    }",
              "    private Sequence PlayItemFlight(TrailRenderer item, Vector2 landingPoint, float flightDelay)", "    {", "    }", "}"]
    every = set(range(1, len(flight) + 1))
    flight_path = "src/game/Assets/Code/Gameplay/CollectedReward/Behaviours/RewardFlight.cs"
    assert [number for number, _ in playing_behaviour_name(flight, every, flight_path)] == [1], "a class that only plays is an animator"
    assert not list(playing_behaviour_name(flight, every - {1}, flight_path)), "an old class is judged when it is renamed or created"
    assert not list(playing_behaviour_name([flight[0].replace("RewardFlight", "RewardItemsAnimator")] + flight[1:], every, flight_path))
    counter = flight[:11] + ["    public void UpdateCount(int count)", "    {", "    }", "}"]
    assert not list(playing_behaviour_name(counter, set(range(1, len(counter) + 1)), flight_path)), "a view that also shows data keeps its name"
    assert not list(playing_behaviour_name(flight[:3] + ["    public void Initialize()", "    {", "    }", "}"], every, flight_path))
    rewards = flight[:11] + ["    public Dictionary<RewardType, int> GetRewards() =>", "        _rewards;", "}"]
    assert not list(playing_behaviour_name(rewards, set(range(1, len(rewards) + 1)), flight_path)), "a method with a generic result is seen"
    button = flight[:11] + ["    public event Action Clicked;", "}"]
    assert not list(playing_behaviour_name(button, set(range(1, len(button) + 1)), flight_path)), "a view that reports events keeps its name"
    constructed = flight[:11] + ["    public void Construct(IAudioService audioService)", "    {", "    }", "}"]
    assert list(playing_behaviour_name(constructed, set(range(1, len(constructed) + 1)), flight_path)), "Construct does not change the role"
    assert not list(playing_behaviour_name(flight, every, "src/game/Assets/Code/Tests/PlayMode/RewardFlight.cs")), "Tests stay out"
    print("playing-behaviour-name self-test ok")
    arms = ["    ObstacleType.Stone => (StoneName, StoneDescription, StoneMark, null, null),",
            "    ObstacleType.Resin => (ResinName, ResinDescription, ResinMark),",
            "    _ => throw new ArgumentOutOfRangeException(nameof(type), type, null)",
            "    ObstacleType.Stone => (StoneName, \"null\"),",
            "    ObstacleType.HiddenColor => (HiddenColorName, HiddenColorDescription, string.Empty),",
            "    ObstacleType.Resin => (ResinName, \"\"),",
            "    ObstacleType.Stone => (StoneName, \"O\"),",
            "    _ => string.Empty",
            "    ObstacleType.Resin when mark == null => (ResinName, ResinMark),"]
    dialogue_path = "src/game/Assets/Code/Gameplay/Features/Obstacles/UI/ObstacleIntroDialogue.cs"
    flagged = [number for number, _ in switch_arm_empty(arms, set(range(1, len(arms) + 1)), dialogue_path)]
    assert flagged == [1, 5, 6], flagged
    assert not list(switch_arm_empty(arms, {1}, "src/game/Assets/Code/Tests/EditMode/DialogueTests.cs")), "Tests stay out"
    print("switch-arm-empty self-test ok")
    chains = ["_doTweenService.CreateSequence(ref _sequence)",
              "    .AppendInterval(FrameHideDelay)",
              "    .AppendCallback(PlayHideFrame);",
              "_doTweenService.CreateSequence(ref _sequence)",
              "    .Append(move)",
              "    .AppendCallback(() => PlayDeselectSound(hasSound))",
              "    .OnComplete(Finish);",
              "_doTweenService.CreateSequence(ref _sequence)",
              "    .AppendInterval(delay)",
              "    .AppendCallback(() => PlayMoveSound(order, hasSound))",
              "    .Append(move);",
              "return _doTweenService.CreateSequence()",
              "    .AppendCallback(() =>",
              "    {",
              "        Show();",
              "    })",
              "    .AppendInterval(delay)",
              "    .AppendCallback(Land);",
              "_doTweenService.CreateSequence()",
              "    .AppendInterval(source.clip.length)",
              "    .AppendCallback(() =>",
              "    {",
              "        Remove(source);",
              "    });",
              "_confettiSequence.AppendCallback(Blast);",
              "string text = \".AppendCallback(X);\";"]
    flagged = [number for number, _ in tween_final_callback(chains, set(range(1, len(chains) + 1)), animator_path)]
    assert flagged == [3, 6, 21], flagged
    assert not list(tween_final_callback(chains, {3}, "src/game/Assets/Code/Tests/PlayMode/CoinTests.cs")), "Tests stay out"
    indexed = ["board.BoardSlots[slot.SlotIndex].ShowMergeFrame();",
               "BoardSlot boardSlot = board.BoardSlots[slot.SlotIndex];",
               "boardSlot.ShowMergeFrame();",
               "spawnPoints[slotIndex] = SlotAuthorings[slotIndex].Cells.ToArray();",
               "return board.BoardSlots[slot.SlotIndex].transform.position;",
               "string text = \"a[b.c].D()\";",
               "_items[request.Index] .Hide();",
               "obstaclesConfig.IntroLevels[ObstacleType.Stone].Should().Be(17);"]
    flagged = [number for number, _ in indexed_element_call(indexed, set(range(1, len(indexed) + 1)), animator_path)]
    assert flagged == [1, 7], flagged
    print("tween-final-callback and indexed-element-call self-test ok")

    creators = """private static void CreateMoveAction(int fromSlotId, int ticket)
{
    CreateEntity.Empty()
        .AddInteractTicket(ticket)
        .AddFromSlotId(fromSlotId)
        .isMoveCoinsAction = true;
}
private static void CreateMoveCoinsAction(int ticket) =>
    CreateEntity.Empty().AddInteractTicket(ticket).isMoveCoinsAction = true;
private bool TryRequestTargetingCancellation()
{
    if (_targetingInteracts.count == 0)
        return false;

    CreateEntity.Empty()
        .isCancelBoosterTargetingRequest = true;

    return true;
}
private bool TryCreateCancelBoosterTargetingRequest()
{
    if (_targetingInteracts.count == 0)
        return false;

    CreateEntity.Empty().isCancelBoosterTargetingRequest = true;
    return true;
}
private void RequestItemPurchase() =>
    CreateMetaEntity.Empty().AddShopItemId(_shopItemId).With(x => x.isPurchaseRequest = true);
private static void CreateMissClick(int ticket)
{
    CreateEntity.Empty()
        .AddInteractTicket(ticket)
        .isMissClick = true;
}
private static void CreateInteractTicket(int ticket) =>
    CreateEntity.Empty().AddInteractTicket(ticket).isMissClick = true;
private void SelectSlot(GameEntity interact, GameEntity click)
{
    CreateEntity.Empty().AddFromSlotId(click.SlotClick).isSelectSlotAction = true;
    interact.AddFromSlotId(click.SlotClick);
}
private void OnPurchaseButtonClick()
{
    CreateEntity.Empty().AddFromSlotId(_slotId).isPurchaseSlotAction = true;
}
public void Execute()
{
    CreateMetaEntity.Empty().isTick = true;
}""".split("\n")
    every_line = set(range(1, len(creators) + 1))
    system_path = "src/game/Assets/Code/Gameplay/Features/Interact/Systems/HandleBoardClickSystem.cs"
    flagged = [number for number, _ in entity_creation_name(creators, every_line, system_path)]
    assert flagged == [1, 10, 28, 36], flagged
    assert not list(entity_creation_name(creators, {12}, "src/game/Assets/Code/Tests/PlayMode/InteractTests.cs")), "Tests stay out"
    assert not list(entity_creation_name(creators, {8, 9}, system_path)), "Untouched methods stay"
    print("entity-creation-name self-test ok")

    hud = ["            foreach (MetaEntity levelProgress in _levelProgress)",
           "                if (levelProgress.TutorialStep >= _tutorialConfig.HUD.HiddenUntilStep && !levelProgress.isTutorialTrayOpening)"]
    assert [number for number, _ in inline_member_condition(hud, {2})] == [2], "A compound condition with a config threshold gets a name"
    assert not list(inline_member_condition(hud, {1})), "Untouched conditions stay"
    readable = ("if (levelProgress.TutorialStep < _tutorialConfig.CompletedStep)",
                "if (sourceSlot.Id == action.FromSlotId && sourceSlot.SlotIndex == _progressionConfig.SlotIndexOfTray(tray))",
                "if (board.isBoardActive && _progressionConfig.TryGet<LevelData>(level, out LevelData data))")
    assert not any(list(inline_member_condition([line], {1})) for line in readable), "A single check, equalities and calls stay in place"

    reroll = ["if (request.isUseRerollRequest && slotSnapshots == null)", "    continue;", "",
              "if (request.isUseRerollRequest && !TrySpendReroll())", "    continue;"]
    assert [number for number, _ in split_guard(reroll, {4})] == [4], "Guards sharing an && operand and the exit are one check"
    assert not list(split_guard(reroll, set())), "Untouched guards stay"
    assert not list(split_guard(reroll[:4] + ["    break;"], {4})), "Different exits are different checks"
    assert not list(split_guard(reroll[:3] + ["Read();"] + reroll[3:], set(range(1, 7)))), "A statement between guards splits them"
    assert not list(split_guard(["if (a && b || c)", "    return;", "if (a && d)", "    return;"], {1, 3})), "A top-level || is no && chain"
    stages = ["if (!coin.hasCoinObstacleType || coin.CoinObstacleType != obstacle)", "    continue;", "",
              "if (obstacle == ObstacleType.Resin && !coin.isResinCoin)", "    continue;", "",
              "if (obstacle == ObstacleType.HiddenColor && ContinuesHiddenGroup(coin))", "    continue;"]
    assert not list(split_guard(stages, set(range(1, 9)))), "Guards without a shared operand are separate stages"
    print("split-guard self-test ok")

    countdown = ["_remainingCoinsChanges--;", "", "if (_remainingCoinsChanges > 0)", "    return;"]
    assert [number for number, _ in header_after_assignment(countdown, {1, 2, 3})] == [3], "A decrement read by the next header is one thought"
    assert not list(header_after_assignment(countdown[:1] + countdown[2:], {1, 2})), "Header right after the assignment stays"
    assert not list(header_after_assignment(countdown, set())), "Untouched lines stay"
    assert not list(header_after_assignment(["gameObject.SetActive(true);", "", "if (_remainingCoinsChanges == 0)"], {1, 2, 3})), \
        "Header that does not read the previous result keeps the blank line"
    raycast = ["int hitCount = Physics2D.Raycast(", "    worldPosition, direction, filter, Hits);", "", "for (int i = 0; i < hitCount; i++)"]
    assert [number for number, _ in header_after_assignment(raycast, {1})] == [4], "A wrapped declaration is one statement"
    assert [number for number, _ in header_after_assignment(["List<GameEntity> coins = CoinsOf(tray);", "", "foreach (GameEntity coin in coins)"],
                                                            {1})] == [3], "Generic declaration read by foreach"
    assert not list(header_after_assignment(["foreach (GameEntity coin in coins)", "    total += coin.Value;", "", "if (total > 0)"],
                                            {1, 2, 3, 4})), "Assignment inside a braceless body is not the previous statement"
    assert not list(header_after_assignment(["coin.isMerged = true;", "", "if (merged)"], {1, 2, 3})), "Different names are different thoughts"
    assert not list(header_after_assignment(["bool same = a == b;", "", "if (other.same)"], {1, 2, 3})), "A member of another object is another value"
    print("header-after-assignment self-test ok")

    texts = ['RemainingCoinsText.text = string.Format(REMAINING_COINS_FORMAT, count);', 'ProgressText.text = $"{percent}%";',
             'CountText.text = $"{count}";', 'RemainingCoinsText.text = string.Format(RemainingCoinsFormat, count);',
             'LevelText.text = string.Format(LevelFormatLocalizedString, level);', 'TimerText.SetText($"{minutes:00}:{seconds:00}");']
    hud = "Assets/Code/Gameplay/Features/Level/Behaviours/LevelHUD.cs"
    assert [number for number, _ in text_template(texts, set(range(1, 7)), hud)] == [1, 2, 6], "Constant and interpolated templates go to a field"
    assert not list(text_template(texts, {3, 4, 5}, hud)), "A bare value, a field and a LocalizedString stay"
    assert not list(text_template(texts, {1, 2}, "Assets/Code/Tests/PlayMode/LevelTests.cs")), "Tests are not player text"
    assert not list(text_template(texts, {2}, "Assets/ResourcesRaw/Epic Toon FX/Demo/Scripts/Projectile.cs")), "Imported assets are not project code"
    numbers = ['GemsText.text = content.Gems.ToString(GEMS_FORMAT, CultureInfo.InvariantCulture);', 'GemsText.text = gems.ToString("N0");',
               'GemsText.text = string.Format(CultureInfo.InvariantCulture, GemsFormat, content.Gems);', 'LevelText.text = level.ToString();',
               'GemsText.text = gems.ToString(CultureInfo.InvariantCulture);', 'HeartsText.text = "Full";', 'HeartsText.text = "-";',
               'HeartsText.text = HeartsFullLocalizedString;', 'private const string BOOSTERS_FORMAT = "x{0}";',
               'private const string GEMS_FORMAT = "N0";', '[field: SerializeField] private TMP_Text GemsText { get; set; }']
    shop = "Assets/Code/Meta/Shop/UI/ShopGemsItem.cs"
    assert [number for number, _ in text_template(numbers, set(range(1, 12)), shop)] == [1, 2, 6, 9, 10], "Number formats and words leave the code"
    assert not list(text_template(numbers, {6, 9}, "Assets/Code/Gameplay/Features/Level/UI/DebugDialogue.cs")), "Debug windows are not translated"
    assert not list(text_template(numbers[:10], {9, 10}, "Assets/Code/Infrastructure/Log/Service/Logger.cs")), "Log formats stay constants"
    print("text-template self-test ok")
    transforms = ["[Game] public class BoardDealButton : IComponent { public Transform Value; }",
                  "[Game] public class SlotCellSpawnPointsComponent : IComponent { public UnityEngine.Transform[] Value; }",
                  "[Game] public class BoardDealButtonOffset : IComponent { public Vector3 Value; }",
                  "[Game] public class TransformRef : IComponent { public Transform Value; }",
                  "[Game] public class BoardCoinShadowComponent : IComponent { public BoardCoinShadow Value; }",
                  "[Game] public class BoardDealButtonPoint : IComponent { public Transform Value; }",
                  "[Game] public class TransformComponent : IComponent { public Transform Value; }"]
    assert [number for number, _ in component_transform(transforms, set(range(1, 8)))] == [1], "A Transform component names a point or the entity's own view"
    print("component-transform self-test ok")

    def box(kind, payload):
        return (8 + len(payload)).to_bytes(4, "big") + kind + payload

    def track_header(width, height, version=0):
        return box(b"tkhd", bytes([version]) + bytes(3) + bytes(32 if version else 20) + bytes(52)
                   + (width << 16).to_bytes(4, "big") + (height << 16).to_bytes(4, "big"))

    movie = box(b"mdat", b"tkhd" + bytes(96)) + box(b"moov", box(b"trak", track_header(2304, 864)) + box(b"trak", track_header(0, 0)))
    assert video_frame_size(movie) == (2304, 864), "The largest track header is the frame, tkhd bytes inside mdat are not a header"
    assert video_frame_size(box(b"moov", box(b"trak", track_header(1920, 720, version=1)))) == (1920, 720), "Version 1 header"
    assert video_frame_size(b"version https://git-lfs.github.com/spec/v1") == (0, 0), "A file without boxes has no frame"
    assert video_frame_size(box(b"moov", box(b"trak", b"\0\0\0\x08tkhd"))) == (0, 0), "A cut track header reads as no frame"
    print("video-size self-test ok")

    guids = {name: guid for guid, name in UI_SCRIPTS.items()}
    guids.update(Text="f4688fdb7df04437aeb418b961361dc5", Toggle="abcabcabcabcabcabcabcabcabcabc12")

    def ui_prefab(nodes, instances=(), boxes=None):
        # nodes: (go, name, father, [(class, raycast, target)], tag); fileID трансформа — go + "1", компонентов — go + "2"…
        # boxes: go -> (x, ширина) узла от середины родителя
        parts = ["%YAML 1.1\n"]
        for go, name, father, components, tag in nodes:
            children = [child for child, _, parent, _, _ in nodes if parent == go]
            parts.append(f"--- !u!1 &{go}\nGameObject:\n  m_Component:\n  - component: {{fileID: {go}1}}\n"
                         + "".join(f"  - component: {{fileID: {go}{index + 2}}}\n" for index in range(len(components)))
                         + f"  m_Name: {name}\n  m_TagString: {tag}\n")
            parts.append(f"--- !u!224 &{go}1\nRectTransform:\n  m_GameObject: {{fileID: {go}}}\n  m_Children:"
                         + ("".join(f"\n  - {{fileID: {child}1}}" for child in children) if children else " []")
                         + f"\n  m_Father: {{fileID: {father + '1' if father else 0}}}\n"
                         + ("  m_AnchorMin: {{x: 0.5, y: 0.5}}\n  m_AnchorMax: {{x: 0.5, y: 0.5}}\n  m_AnchoredPosition: {{x: {}, y: 0}}\n"
                            "  m_SizeDelta: {{x: {}, y: 100}}\n  m_Pivot: {{x: 0.5, y: 0.5}}\n".format(*boxes[go]) if go in (boxes or {}) else ""))
            for index, (cls, raycast, target, *extra) in enumerate(components):
                parts.append(f"--- !u!114 &{go}{index + 2}\nMonoBehaviour:\n  m_GameObject: {{fileID: {go}}}\n  m_Enabled: 1\n"
                             f"  m_Script: {{fileID: 11500000, guid: {guids[cls]}, type: 3}}\n  m_RaycastTarget: {raycast}\n"
                             f"  m_TargetGraphic: {{fileID: {target}}}\n" + "".join(extra))
        for fid, parent, name in instances:
            parts.append(f"--- !u!1001 &{fid}\nPrefabInstance:\n  m_Modification:\n    serializedVersion: 3\n"
                         f"    m_TransformParent: {{fileID: {parent}1}}\n    m_Modifications:\n"
                         f"    - target: {{fileID: 555, guid: 0123, type: 3}}\n      propertyPath: m_Name\n      value: {name}\n"
                         f"      objectReference: {{fileID: 0}}\n")
        return "".join(parts)

    image, text_on, text_off = ("Image", 0, 0), ("Text", 1, 0), ("Text", 0, 0)
    base = [("10", "Test_dialogue", None, [], "Untagged"), ("11", "Legacy", "10", [image], "Untagged"),
            ("12", "Old_image", "10", [image], "Untagged"), ("13", "Old_text", "12", [text_off], "Untagged"),
            ("14", "Play_button", "10", [("Image", 1, 0), ("Button", 0, "142")], "Untagged"),
            ("15", "Name_text", "14", [text_on], "Untagged")]
    added = [("16", "Title", "10", [text_off], "Untagged"), ("17", "Close_image", "10", [image, ("Button", 0, "172")], "Untagged"),
             ("18", "Icon_image", "10", [image], "Untagged"), ("19", "Count_text", "18", [text_off], "Untagged"),
             ("20", "Gem_image", "10", [image], "Untagged"), ("21", "Gem_image", "10", [image], "Untagged"),
             ("22", "[EditorTools]", "10", [], "EditorOnly"), ("23", "cont - figma", "22", [("Image", 1, 0)], "Untagged"),
             ("24", "Header_text", "10", [text_on], "Untagged"), ("25", "Toggle_container", "10", [image, ("Toggle", 0, 0)], "Untagged"),
             ("26", "New_text", "12", [text_off], "Untagged")]
    renamed = [base[0], ("11", "Legacy2", "10", [image], "Untagged")] + base[2:]
    previous = ui_prefab(base, [("90", "14", "Row_item")])
    current = ui_prefab(renamed + added, [("90", "14", "Row_item"), ("91", "10", "Row_item (1)")])
    scripts = {guids["Toggle"]: "Toggle"}
    path = "src/game/Assets/UI/Test_dialogue.prefab"
    flagged = [message.split(": ")[0].rsplit("/", 1)[-1] for _, message in ui_hierarchy_problems(current, [previous], scripts)]
    assert sorted(flagged) == sorted(["Legacy2", "Old_image", "Title", "Close_image", "Icon_image", "Header_text",
                                      "Toggle_container", "Gem_image", "Row_item (1)"]), flagged
    assert not ui_hierarchy_problems(previous, [previous], scripts), "Untouched legacy nodes are left to the audit"
    assert sorted(message.split(": ")[0].rsplit("/", 1)[-1] for _, message in ui_hierarchy_problems(previous, [], scripts)) \
        == ["Legacy", "Name_text", "Old_image"], "A new file is checked whole, the prefab root keeps the file name"
    window = [("40", "Shop_dialogue", None, [], "Untagged"),
              ("41", "MisstapCatcher_button", "40", [("Image", 1, 0), ("Button", 0, "412")], "Untagged"),
              ("42", "Content_container", "40", [], "Untagged"), ("43", "Background_image", "42", [image], "Untagged"),
              ("44", "Content_scroll", "42", [("ScrollRect", 0, 0)], "Untagged"),
              ("45", "Viewport_container", "44", [("Image", 1, 0), ("Mask", 0, 0)], "Untagged"),
              ("46", "Items_container", "45", [], "Untagged"), ("47", "Row_item", "46", [image], "Untagged")]
    assert sorted(message.split(": ")[0].rsplit("/", 1)[-1] for _, message in ui_hierarchy_problems(ui_prefab(window), [], {})) \
        == ["Background_image", "Items_container"], "A see-through panel and a scroll without a content catcher are flagged"
    fixed = window[:3] + [("43", "Background_image", "42", [("Image", 1, 0)], "Untagged")] + window[4:6] \
        + [("46", "Content_container", "45", [("Image", 1, 0)], "Untagged"), window[7]]
    assert not ui_hierarchy_problems(ui_prefab(fixed), [], {}), "A panel that takes taps and a scroll content catcher pass"
    assert not ui_hierarchy_problems(ui_prefab(window), [ui_prefab(window)], {}), "An untouched legacy window is left to the audit"

    def purchase_button(transition, target):
        # 51 — кнопка с прозрачным приёмником тапа, 52 — обводка, 53 — тело
        picture = ("Image", 0, 0, "  m_Sprite: {fileID: 21300000, guid: 0123, type: 3}\n")
        return ui_prefab([("50", "Offer_dialogue", None, [], "Untagged"),
                          ("51", "Purchase_button", "50", [("Image", 1, 0, "  m_Color: {r: 1, g: 1, b: 1, a: 0}\n"),
                                                           ("Button", 0, target, f"  m_Transition: {transition}\n")], "Untagged"),
                          ("52", "Background_image", "51", [picture], "Untagged"), ("53", "Body_image", "51", [picture], "Untagged")])

    silent = [(transition, target) for transition in (0, 1, 2, 3) for target in ("512", "522", "532")
              if ui_hierarchy_problems(purchase_button(transition, target), [], {})]
    assert silent == [(0, "512"), (0, "522"), (0, "532"), (1, "512"), (1, "522"), (2, "512"), (2, "522")], silent
    assert not ui_hierarchy_problems(purchase_button(1, "522"), [purchase_button(1, "522")], {}), "An untouched button is left to the audit"
    assert ui_hierarchy_problems(purchase_button(1, "522"), [purchase_button(1, "532")], {}), "A moved target is checked"

    def plaque(align, icon=(-124, 97), label=(108, 336), group=(), width=600):
        # 60 — плашка, 61 — иконка, 62 — название
        return ui_prefab([("60", "Name_container", None, [image, *group], "Untagged"), ("61", "Icon_image", "60", [image], "Untagged"),
                          ("62", "Name_text", "60", [("Text", 0, 0, align)], "Untagged")], boxes={"60": (0, width), "61": icon, "62": label})

    left, center = "  m_HorizontalAlignment: 1\n", "  m_HorizontalAlignment: 2\n"
    assert [message.split(": ")[0] for _, message in ui_hierarchy_problems(plaque(left), [], {})] == ["Name_container"], \
        "A centered icon with a label pinned to the edge of its field moves with every translation"
    assert ui_hierarchy_problems(plaque("    m_Alignment: 3\n"), [], {}), "A legacy Text keeps its alignment as one of nine numbers"
    assert not ui_hierarchy_problems(plaque(left, group=[("LayoutGroup", 0, 0)]), [], {}), "A pair inside a layout group passes"
    assert not ui_hierarchy_problems(plaque(center, icon=(-94, 94), label=(29, 120), width=282), [], {}), "A counter with a gem on the pill edge passes"
    assert not ui_hierarchy_problems(plaque(left, icon=(-310, 60), label=(-74, 380), width=744), [], {}), "A settings row at the left edge passes"
    assert not ui_hierarchy_problems(plaque(left, icon=(336, 103), label=(-206, 312), width=860), [], {}), "A check mark at the far edge passes"
    assert not ui_hierarchy_problems(plaque(left), [plaque(left)], {}), "An untouched legacy pair is left to the audit"
    assert ui_hierarchy_problems(plaque(left), [plaque(left, label=(110, 336))], {}), "A moved label is checked"
    prefab_root_canvas = ui_prefab([("30", "Curtain", None, [], "Untagged"), ("31", "Cloud1", "30", [image], "Untagged")])
    assert [message.split(": ")[0] for _, message in ui_hierarchy_problems(prefab_root_canvas, [], {})] == ["Curtain/Cloud1"]

    with tempfile.TemporaryDirectory() as cwd:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def stage(file, source):
            Path(cwd, file).parent.mkdir(parents=True, exist_ok=True)
            Path(cwd, file).write_text(source)
            git("add", "--", file)

        git("init", "-q")
        stage("src/game/Assets/Code/Settings/Toggle.cs.meta", f"fileFormatVersion: 2\nguid: {guids['Toggle']}\n")
        stage(path, previous)
        git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
            "commit", "-qm", "Fixture")
        assert not ui_hierarchy(cwd), "A commit without prefab changes passes"
        stage(path, current)
        assert len(ui_hierarchy(cwd)) == 9 and any("Toggle_container" in problem for problem in ui_hierarchy(cwd)), \
            "Staged prefab changes are checked, the project Toggle class counts as a toggle"
        stage("src/game/Assets/Plugins/Vendor/Panel.prefab", previous)
        assert len(ui_hierarchy(cwd)) == 9, "Vendor prefabs under Plugins are not checked"
    print("ui-hierarchy self-test ok")

    with tempfile.TemporaryDirectory() as folder:
        def git(*args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

        def write(path, source):
            Path(folder, path).parent.mkdir(parents=True, exist_ok=True)
            Path(folder, path).write_text(source)

        def stage(path, source):
            write(f"game/src/game/{path}", source)
            git("add", "--", f"src/game/{path}")

        def commit():
            git("-c", "core.hooksPath=/dev/null", "-c", "user.name=Hook test", "-c", "user.email=hook@example.invalid",
                "commit", "-qm", "Fixture")

        cwd = f"{folder}/game"
        push = "Assets/Code/Infrastructure/Push/Service/PushService.cs"
        service = ("using Vendor.Push;\n\nnamespace Code.Infrastructure.Push.Service\n{\n    public class PushService\n    {\n"
                   "        public void Schedule() =>\n            VendorPush.Send(\"title\");\n\n"
                   "        public void Cancel() =>\n            VendorPush.CancelAll();\n    }\n}\n")
        for project in ("game", "other"):
            write(f"{project}/src/{project}/ProjectSettings/ProjectVersion.txt", "m_EditorVersion: 6000.4.6f1\n")
        write(f"other/src/other/{push}", service)
        write("other/src/other/Assets/Code/Infrastructure/Push/Permission/PushPermission.cs", "using Vendor.Push;\n")
        for module in ("Boot", "Shop", "Board"):
            write(f"other/src/other/Assets/Code/Meta/{module}/{module}.cs", "using Vendor.Tween;\n")
        git("init", "-q")
        stage("Assets/Code/Boot.cs", "using UnityEngine;\n\nnamespace Code\n{\n}\n")
        commit()
        own = "Assets/Code/Meta/Notifications/NotificationCenter.cs"
        stage(own, "using Vendor.Push;\n\nnamespace Code.Meta.Notifications\n{\n}\n")
        problems = sibling_module(cwd)
        assert len(problems) == 1 and "в проекте other на нём уже есть модуль Code/Infrastructure/Push" in problems[0], problems
        stage(push, service.replace("title", "text"))
        assert not sibling_module(cwd), "Carrying the module file lets the project files that use it pass"
        stage(push, "using Vendor.Push;\n\nnamespace Code.Infrastructure.Push.Service\n{\n    public class PushService\n"
                    "    {\n        public void Show(string text) =>\n            Center.Notify(text);\n    }\n}\n")
        assert len(sibling_module(cwd)) == 2, "A file written anew under the same name does not carry the module"
        git("rm", "-q", "-f", "--", f"src/game/{push}", f"src/game/{own}")
        stage("Assets/Code/Meta/Menu.cs", "using Vendor.Tween;\nusing Newtonsoft.Json;\n")
        stage("Assets/Code/Tests/EditMode/PushTests.cs", "using Vendor.Push;\n")
        assert not sibling_module(cwd), "A library spread over modules, JSON and tests are not integrations"
        stage(own, "using Vendor.Push;\n")
        commit()
        stage("Assets/Code/Meta/Notifications/NotificationPanel.cs", "using Vendor.Push;\n")
        assert not sibling_module(cwd), "The SDK is already used in the project"
    print("sibling-module self-test ok")

    cutscene = """public class SlotCutscene : MonoBehaviour
{
    public void Initialize()
    {
        ShowClouds();
        SetUpVideo();
    }

    public void CleanUp()
    {
        Player.frameReady -= OnFrameReady;
        Player.Stop();
    }

    private void SetUpVideo()
    {
        Player.targetTexture = _texture;
        Player.frameReady += OnFrameReady;
    }

    private void OnFrameReady(VideoPlayer player, long frame)
    {
        Player.frameReady -= OnFrameReady;
        Image.enabled = true;
    }
}
"""
    pair_path = "src/game/Assets/Code/Cutscenes/SlotCutscene.cs"
    whole = set(range(1, 40))
    assert [number for number, _ in split_lifecycle_pair(cutscene.split("\n"), whole, pair_path)] == [15]
    assert not list(split_lifecycle_pair(cutscene.split("\n"), {5}, pair_path)), "Untouched helpers are left to the audit"
    inlined = cutscene.replace("        SetUpVideo();\n", "        Player.frameReady += OnFrameReady;\n")
    assert not list(split_lifecycle_pair(inlined.split("\n"), whole, pair_path)), "Both halves written in place pass"
    paired = cutscene.replace("        Player.frameReady -= OnFrameReady;\n        Player.Stop();\n    }\n",
                              "        CleanUpVideo();\n    }\n\n    private void CleanUpVideo()\n    {\n"
                              "        Player.frameReady -= OnFrameReady;\n        Player.Stop();\n    }\n", 1)
    assert not list(split_lifecycle_pair(paired.split("\n"), whole, pair_path)), "Both halves in helpers read as a pair"
    print("split-lifecycle-pair self-test ok")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--self-test":
        self_test()
    elif len(sys.argv) > 2 and sys.argv[1] == "--approve-word":
        approve_words(sys.argv[2:], os.getcwd())
    elif len(sys.argv) == 4 and sys.argv[1] == "--approve-saved":
        approve("saved-data", sys.argv[2], sys.argv[3], os.getcwd())
    elif len(sys.argv) == 4 and sys.argv[1] == "--approve-const":
        approve("constants", sys.argv[2], sys.argv[3], os.getcwd())
    elif len(sys.argv) == 4 and sys.argv[1] == "--approve-base":
        approve("base-classes", sys.argv[2], sys.argv[3], os.getcwd())
    else:
        print("\n".join(violations(sys.argv[1] if len(sys.argv) > 1 else ".")))
