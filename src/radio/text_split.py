"""Нарезка длинного текста на фразы для пофразового синтеза.

Смысл модуля - начать озвучку после готовности ПЕРВОЙ фразы, а не всего
объявления. Режем по границам предложений (``. ! ? …`` и переводам строк),
слишком короткие огрызки склеиваем со следующей фразой, а фразу длиннее
``limit`` делим по запятым/точкам с запятой/двоеточиям, затем по пробелам.

Пунктуация при нарезке не теряется (кроме нормализации пробелов): знаки
остаются в конце своей фразы, запятая - слева от места разреза.
"""

from __future__ import annotations

import re
from typing import List

#: Нормализация пробелов внутри фразы.
_WS_RE = re.compile(r"\s+")

#: Граница предложения: серия знаков ``. ! ? …`` и закрывающие кавычки/скобки.
_BOUNDARY_RE = re.compile(r"[.!?…]+[\"'»”’)\]]*")

#: Кусок длинной фразы: до разделителя включительно либо остаток без него.
_CLAUSE_RE = re.compile(r"[^,;:]*[,;:]+|[^,;:]+")

#: Минимальная длина «огрызка», который стоит склеить со следующей фразой.
MIN_FRAGMENT_LEN = 25

#: Разделители, по которым режем слишком длинную фразу в первую очередь.
_CLAUSE_DELIMITERS = ",;:"


def _split_sentences_in_line(line: str) -> List[str]:
    """Делит одну строку по концам предложений, сохраняя знаки в фразе."""
    chunks: List[str] = []
    position = 0
    for match in _BOUNDARY_RE.finditer(line):
        end = match.end()
        # Точка внутри числа («3.5») - не граница предложения.
        if match.group() == ".":
            before = line[match.start() - 1] if match.start() > 0 else ""
            after = line[end] if end < len(line) else ""
            if before.isdigit() and after.isdigit():
                continue
        chunk = line[position:end].strip()
        if chunk:
            chunks.append(chunk)
        position = end
    tail = line[position:].strip()
    if tail:
        chunks.append(tail)
    return chunks


def _merge_short(sentences: List[str], limit: int) -> List[str]:
    """Склеивает огрызки (< :data:`MIN_FRAGMENT_LEN`) со СЛЕДУЮЩЕЙ фразой."""
    merged: List[str] = []
    pending: str = ""
    for sentence in sentences:
        if not pending:
            pending = sentence
            continue
        candidate = f"{pending} {sentence}"
        if len(pending) < MIN_FRAGMENT_LEN and len(candidate) <= limit:
            pending = candidate
        else:
            merged.append(pending)
            pending = sentence
    if pending:
        merged.append(pending)
    return merged


def _split_words(text: str, limit: int) -> List[str]:
    """Делит текст по пробелам; слово длиннее ``limit`` режет жёстко."""
    pieces: List[str] = []
    current = ""

    def hard_cut(word: str) -> str:
        """Кладёт в ``pieces`` полные куски слова, возвращает остаток."""
        while len(word) > limit:
            pieces.append(word[:limit])
            word = word[limit:]
        return word

    for word in text.split(" "):
        if not word:
            continue
        if not current:
            current = hard_cut(word)
            continue
        candidate = f"{current} {word}"
        if len(candidate) <= limit:
            current = candidate
        else:
            pieces.append(current)
            current = hard_cut(word)
    if current:
        pieces.append(current)
    return pieces


def _split_long(sentence: str, limit: int) -> List[str]:
    """Режет фразу длиннее ``limit`` по `` , ; : `` затем по пробелам."""
    clauses = [
        _WS_RE.sub(" ", clause).strip()
        for clause in _CLAUSE_RE.findall(sentence)
        if clause.strip()
    ]
    chunks: List[str] = []
    current = ""
    for clause in clauses:
        if len(clause) <= limit:
            candidate = f"{current} {clause}" if current else clause
            if len(candidate) <= limit:
                current = candidate
            else:
                if current:
                    chunks.append(current)
                current = clause
            continue
        # Кусок сам длиннее лимита: добиваем текущий и режем по словам.
        if current:
            chunks.append(current)
            current = ""
        pieces = _split_words(clause, limit)
        if pieces:
            chunks.extend(pieces[:-1])
            current = pieces[-1]
    if current:
        chunks.append(current)
    return chunks


def split_sentences(text: str, limit: int = 200) -> List[str]:
    """Делит текст на фразы для пофразового синтеза.

    :param text: исходный текст объявления.
    :param limit: желаемая максимальная длина фразы в символах.
    :returns: список непустых фраз; пустой ввод → ``[]``.

    Границы: концы предложений (``. ! ? …``) и переводы строк. Короткие
    огрызки склеиваются со следующей фразой (если вместе ≤ ``limit``).
    Слишком длинная фраза режется по запятым/точкам с запятой/двоеточиям,
    затем по пробелам; слова не разрываются, кроме слова длиннее ``limit``.
    """
    if text is None:
        return []
    limit = max(1, int(limit))
    sentences: List[str] = []
    for line in str(text).splitlines():
        cleaned = _WS_RE.sub(" ", line).strip()
        if cleaned:
            sentences.extend(_split_sentences_in_line(cleaned))
    if not sentences:
        return []

    result: List[str] = []
    for sentence in _merge_short(sentences, limit):
        if len(sentence) <= limit:
            result.append(sentence)
        else:
            result.extend(_split_long(sentence, limit))
    return result
