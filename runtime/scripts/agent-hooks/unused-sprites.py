#!/usr/bin/env python3
# Спрайты выгрузки Figma в ResourcesRaw/Sprites без входящих ссылок по GUID и сколько дней они лежат в git.
# Запуск из папки репозитория: unused-sprites.py [--days N], по умолчанию — лежащие дольше 14 дней.
# Ссылки ищутся во всех текстовых файлах, кроме .meta и атласов: атлас пакует папку, но спрайт не показывает.
# Возраст — дни с коммита, который последним добавил файл по этому пути; перенос папки считается добавлением.
# Список — вопрос владельцу: удалять только после его «да» (UI_HIERARCHY_GUIDELINES.md, «Атласы спрайтов»).
# Запуск отмечает сверку в .git проекта: через две недели audit_due.py напомнит о следующей.
import os
import re
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import audit_due

SPRITES = re.compile(r"(^|/)ResourcesRaw/Sprites/.+\.(png|psd|tga|jpe?g)$", re.I)
GUID = re.compile(r"^guid: ([0-9a-f]{32})", re.M)
TOKEN = re.compile(rb"[0-9a-f]{32}")
SKIPPED = (".meta", ".spriteatlas", ".spriteatlasv2")
BINARY = (".png", ".jpg", ".jpeg", ".tga", ".psd", ".tif", ".tiff", ".exr", ".hdr", ".fbx", ".obj", ".blend",
          ".wav", ".mp3", ".ogg", ".aif", ".aiff", ".mp4", ".mov", ".webm", ".ttf", ".otf", ".dll", ".so", ".a",
          ".aar", ".jar", ".dylib", ".bytes", ".zip", ".pdf", ".bank")
DAY = 86400
DEFAULT_DAYS = 14


def git(root, args):
    return subprocess.run(["git"] + args, cwd=root, capture_output=True, text=True, check=True).stdout


def sprites(root):
    found = {}
    for path in git(root, ["ls-files", "-z"]).split("\0"):
        if not SPRITES.search(path):
            continue
        try:
            meta = open(os.path.join(root, path + ".meta"), encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        guid = GUID.search(meta)
        if guid:
            found[guid.group(1)] = path
    return found


def referenced(root):
    found = set()
    for path in git(root, ["ls-files", "-z"]).split("\0"):
        lower = path.lower()
        if not path or lower.endswith(SKIPPED) or lower.endswith(BINARY):
            continue
        try:
            data = open(os.path.join(root, path), "rb").read()
        except OSError:
            continue
        if b"\0" not in data[:8000]:
            found.update(TOKEN.findall(data))
    return {token.decode() for token in found}


def added_at(root):
    added = {}
    stamp = None
    log = git(root, ["-c", "core.quotePath=false", "log", "--no-renames", "--diff-filter=A", "--name-only", "--format=@%ct", "--",
                     ":(glob)**/ResourcesRaw/Sprites/**"])
    for line in log.splitlines():
        if line.startswith("@"):
            stamp = int(line[1:])
        elif line and line not in added:
            added[line] = stamp
    return added


def image_size(path):
    try:
        with open(path, "rb") as image:
            head = image.read(24)
    except OSError:
        return ""
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        return ""
    return "%dx%d" % struct.unpack(">II", head[16:24])


def unused(root, days, now):
    found = sprites(root)
    used = referenced(root)
    added = added_at(root)
    rows = []
    for guid, path in found.items():
        if guid in used:
            continue
        stamp = added.get(path)
        age = int((now - stamp) // DAY) if stamp else 0
        if age >= days:
            rows.append((path, age))
    return sorted(rows)


def report(root, days):
    rows = unused(root, days, time.time())
    if not rows:
        print("Спрайтов без ссылок старше %d дн. нет." % days)
        return
    folders = {}
    for path, age in rows:
        folders.setdefault(os.path.dirname(path), []).append((path, age))
    for folder, items in folders.items():
        print("%s — %d без ссылок" % (folder, len(items)))
        for path, age in items:
            size = image_size(os.path.join(root, path))
            print("  %4d дн.  %-9s  %s" % (age, size, os.path.basename(path)))
    print("Итого %d спрайтов в %d папках. Список — вопрос владельцу, удалять после его «да»." % (len(rows), len(folders)))


def self_test():
    with tempfile.TemporaryDirectory() as root:
        def write(path, text):
            os.makedirs(os.path.dirname(os.path.join(root, path)), exist_ok=True)
            open(os.path.join(root, path), "w").write(text)

        def commit(seconds_ago):
            stamp = "@%d +0000" % (time.time() - seconds_ago)
            environment = dict(os.environ, GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
            subprocess.run(["git", "add", "-A"], cwd=root, check=True)
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "t"],
                           cwd=root, check=True, env=environment)

        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        folder = "Assets/ResourcesRaw/Sprites/Win/"
        for name, guid in (("used", "a" * 32), ("unused", "b" * 32), ("in atlas only", "c" * 32)):
            write(folder + name + ".png", "png")
            write(folder + name + ".png.meta", "fileFormatVersion: 2\nguid: %s\n" % guid)
        write(folder + "Win.spriteatlasv2", "- {fileID: 2800000, guid: %s, type: 3}\n" % ("c" * 32))
        write("Assets/Win.prefab", "m_Sprite: {fileID: 21300000, guid: %s, type: 3}\n" % ("a" * 32))
        commit(30 * DAY)
        write(folder + "fresh.png", "png")
        write(folder + "fresh.png.meta", "guid: %s\n" % ("d" * 32))
        commit(DAY)
        now = time.time()
        assert unused(root, DEFAULT_DAYS, now) == [(folder + "in atlas only.png", 30), (folder + "unused.png", 30)]
        assert [path for path, _ in unused(root, 0, now)] == [
            folder + "fresh.png", folder + "in atlas only.png", folder + "unused.png"]
    print("unused-sprites self-test ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        self_test()
    else:
        days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else DEFAULT_DAYS
        root = git(os.getcwd(), ["rev-parse", "--show-toplevel"]).strip()
        report(root, days)
        audit_due.mark_sprites_checked(root)
