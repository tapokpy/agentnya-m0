"""Ссылки на образ агента: один формат для update.sh и сайдкара панели (R10).

Полная неизменяемая ссылка: ``<repo>:<tag>@sha256:<64 hex>``.
Голый тег, ``latest`` и ссылка без digest недопустимы: их нельзя откатить
к тому же содержимому, поэтому такой state — понятный отказ, а не догадка.

Использование в shell::

    python3 image_ref.py check 'hermes-agent:2026.12.05-1010@sha256:...'
    python3 image_ref.py make hermes-agent 2026.12.05-1010 sha256:...
    python3 image_ref.py id  '<та же ссылка>'    # sha256:<64 hex> — чем запускать
    python3 image_ref.py run '<та же ссылка>'    # repo@sha256:<64 hex>
"""
from __future__ import annotations

import re

REPO = r"[a-z0-9][a-z0-9._/-]*"
TAG = r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}"
DIGEST = r"sha256:[0-9a-f]{64}"
FULL = re.compile(rf"^(?P<repo>{REPO}):(?P<tag>{TAG})@(?P<digest>{DIGEST})$")
BAD_TAGS = {"latest", "main", "master", "stable", "dev"}


class RefError(ValueError):
    """Ссылка недопустима; текст пригоден для человека."""


def parse(ref: str) -> dict:
    """Разобрать полную ссылку. Бросает RefError с понятной причиной."""
    text = (ref or "").strip()
    if not text:
        raise RefError("пустая ссылка на образ")
    if "@" not in text:
        raise RefError("нет digest: нужен вид hermes-agent:<тег>@sha256:<64 hex>, "
                       "иначе откат не сможет вернуть то же содержимое")
    m = FULL.match(text)
    if not m:
        if re.fullmatch(rf"{REPO}:(?P<t>{TAG})@sha256:[0-9a-f]{{1,63}}", text):
            raise RefError("digest неполный: ожидается 64 шестнадцатеричных символа")
        raise RefError("недопустимая ссылка на образ: " + text[:120])
    tag = m.group("tag")
    if tag in BAD_TAGS:
        raise RefError(f"тег {tag} не является неизменяемым: нужен тег сборки с digest")
    return {"repo": m.group("repo"), "tag": tag, "digest": m.group("digest"),
            "ref": text}


def make(repo: str, tag: str, digest: str) -> str:
    """Собрать ссылку и сразу проверить её."""
    digest = (digest or "").strip()
    if not digest.startswith("sha256:"):
        digest = "sha256:" + digest
    ref = f"{repo}:{tag}@{digest}"
    parse(ref)
    return ref


def image_name(ref: str) -> str:
    """``repo:tag`` без digest. Тег изменяем: для запуска берите `image_id`."""
    p = parse(ref)
    return f"{p['repo']}:{p['tag']}"


def image_id(ref: str) -> str:
    """Закреплённый идентификатор образа (``sha256:<64 hex>``).

    Для локально собранного образа это ``docker image inspect -f '{{.Id}}'`` —
    ровно то, чем docker адресует содержимое независимо от тега.
    """
    return parse(ref)["digest"]


def run_ref(ref: str) -> str:
    """Ссылка для запуска: ``repo@sha256:<...>``. Тег в неё не входит, поэтому
    перезапись тега не меняет то, что запустится."""
    p = parse(ref)
    return f"{p['repo']}@{p['digest']}"


def main(argv: list[str]) -> int:
    import sys
    if len(argv) >= 2 and argv[1] == "check":
        try:
            parse(argv[2] if len(argv) > 2 else "")
        except RefError as exc:
            print(f"ОТКАЗ: {exc}")
            return 1
        return 0
    if len(argv) >= 5 and argv[1] == "make":
        try:
            print(make(argv[2], argv[3], argv[4]))
        except RefError as exc:
            print(f"ОТКАЗ: {exc}")
            return 1
        return 0
    if len(argv) >= 3 and argv[1] == "id":
        try:
            print(image_id(argv[2]))
        except RefError as exc:
            print(f"ОТКАЗ: {exc}")
            return 1
        return 0
    if len(argv) >= 3 and argv[1] == "run":
        try:
            print(run_ref(argv[2]))
        except RefError as exc:
            print(f"ОТКАЗ: {exc}")
            return 1
        return 0
    if len(argv) >= 3 and argv[1] == "name":
        try:
            print(image_name(argv[2]))
        except RefError as exc:
            print(f"ОТКАЗ: {exc}")
            return 1
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    import sys
    raise SystemExit(main(sys.argv))
