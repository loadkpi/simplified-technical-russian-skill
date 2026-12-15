#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Линтер упрощённого технического русского языка (УТР).

Проверяет русский текст по машинно-проверяемой части правил
ГОСТ Р 58049-2017, раздел 8.2.

Зависимостей нет. Нужен Python 3.7 и новее.

Примеры:
    python3 utr_lint.py README.md
    python3 utr_lint.py --mode code src/service.py
    python3 utr_lint.py --format json --fail-on error docs/
    python3 utr_lint.py --lexicon glossary.json docs/
    echo "Текст для проверки" | python3 utr_lint.py -

Линтер работает на эвристиках без морфологического анализатора.
Он даёт ложные срабатывания. Вывод — подсказка, а не приговор.
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import stat
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

VERSION = "1.2.4"

SEVERITY_ORDER = {"info": 0, "warning": 1, "error": 2}
SEVERITY_RU = {"info": "подсказка", "warning": "предупреждение", "error": "ошибка"}


# --------------------------------------------------------------------------
# Модель находки
# --------------------------------------------------------------------------


@dataclass
class Finding:
    path: str
    line: Optional[int]
    rule: str
    severity: str
    clause: str
    message: str
    fragment: str = ""
    suggestion: str = ""

    def as_dict(self) -> dict:
        return {
            "path": self.path,
            "line": self.line,
            "rule": self.rule,
            "severity": self.severity,
            "clause": self.clause,
            "message": self.message,
            "fragment": self.fragment,
            "suggestion": self.suggestion,
        }


RULES = [
    ("STR001", "error", "8.2.5.1", "Предложение длиннее допустимой длины"),
    ("STR002", "warning", "8.2.6.2", "Абзац длиннее шести предложений"),
    ("STR003", "info", "8.2.6.2", "Абзацы из одного предложения встречаются слишком часто"),
    ("STR010", "warning", "8.2.3.11", "Причастие"),
    ("STR011", "warning", "8.2.3.11", "Деепричастие"),
    ("STR012", "warning", "8.2.3.13", "Страдательный залог"),
    ("STR013", "warning", "8.2.3.11", "Составное сказуемое или связка"),
    ("STR020", "info", "8.2.3.10", "Цепочка из трёх и более существительных"),
    ("STR030", "error", "8.2.3.9", "Повелительное наклонение единственного числа"),
    ("STR031", "warning", "8.2.5.2", "Более одной команды в предложении"),
    ("STR040", "warning", "8.2.3.5", "Метафора, сравнение, сленг или жаргон"),
    ("STR041", "warning", "8.2.3.6", "Иностранное слово при наличии русского эквивалента"),
    ("STR042", "warning", "8.2.3.10", "Канцелярит или номинативная конструкция"),
    ("STR043", "info", "8.2.3.2", "Неопределённое или оценочное слово"),
    ("STR050", "info", "8.2.3.16", "Перечисление внутри предложения вместо списка"),
    ("STR051", "info", "8.2.3.18", "Слово-указатель элемента интерфейса"),
    ("STR060", "warning", "8.2.3.7", "Синоним вместо канонического термина глоссария"),
    ("STR061", "info", "8.2.3.8", "Сокращение без расшифровки при первом употреблении"),
    ("STR101", "warning", "адаптация навыка", "Изменился состав технических литералов"),
    ("STR102", "warning", "адаптация навыка", "Изменился состав чисел"),
    ("STR103", "warning", "адаптация навыка", "Изменилась единица измерения при числе"),
    ("STR110", "warning", "адаптация навыка", "Изменилось число маркеров отрицания"),
    ("STR111", "warning", "адаптация навыка", "Изменилось число маркеров обязанности"),
    ("STR112", "warning", "адаптация навыка", "Изменилось число маркеров разрешения"),
    ("STR113", "warning", "адаптация навыка", "Изменилось число маркеров рекомендации"),
    ("STR114", "warning", "адаптация навыка", "Изменилось число маркеров условия"),
    ("STR115", "warning", "адаптация навыка", "Изменилось число ограничений «только»"),
    ("STR116", "warning", "адаптация навыка", "Изменилось число исключений"),
    ("STR117", "warning", "адаптация навыка", "Изменилось число маркеров одновременности"),
    ("STR118", "warning", "адаптация навыка", "Изменилась числовая граница"),
    ("STR120", "warning", "адаптация навыка", "Изменился объект ограничения «только»"),
]


# --------------------------------------------------------------------------
# Разбор текста на предложения и абзацы
# --------------------------------------------------------------------------

CYRILLIC = re.compile(r"[а-яёА-ЯЁ]")
PUNCT = " \t\r\n.,;:!?()[]{}«»\"'`—–-…*_|"

PROTECTED = [
    r"т\.\s*д\.",
    r"т\.\s*п\.",
    r"т\.\s*е\.",
    r"т\.\s*ч\.",
    r"\bдр\.",
    r"\bпр\.",
    r"\bсм\.",
    r"\bрис\.",
    r"\bтабл\.",
    r"\bстр\.",
    r"\bразд\.",
    r"\bприл\.",
    r"\bпп?\.",
    r"\bгл\.",
    r"\bгг?\.",
    r"\bвв?\.",
    r"\bим\.",
    r"\bизд\.",
    r"\bмлн\.",
    r"\bмлрд\.",
    r"\bтыс\.",
    r"\bруб\.",
    r"\bсек\.",
    r"\bмин\.",
    r"\d\.\d",
    r"\.[A-Za-z]{1,5}\b",
]
PROTECTED_RE = re.compile("|".join(PROTECTED))
DOT_MARK = "\x00"

SENTENCE_SPLIT = re.compile(r"(?<=[.!?…])[ \t]+(?=[«\"“(\[A-ZА-ЯЁ0-9])")
BRACKET_RE = re.compile(r"\(([^()]*)\)")
QUOTED_RE = re.compile(r"«[^»]*»|“[^”]*”|\"[^\"]{0,80}\"")
THOUSANDS_RE = re.compile(r"(?<=\d)[   ](?=\d{3}\b)")


def protect_dots(text: str) -> str:
    return PROTECTED_RE.sub(lambda m: m.group(0).replace(".", DOT_MARK), text)


def restore_dots(text: str) -> str:
    return text.replace(DOT_MARK, ".")


def split_sentences(text: str) -> List[Tuple[int, str]]:
    """Возвращает список пар (смещение, предложение)."""
    guarded = protect_dots(text)
    result = []
    start = 0
    for match in SENTENCE_SPLIT.finditer(guarded):
        chunk = guarded[start : match.start()]
        if chunk.strip():
            result.append((start, restore_dots(chunk).strip()))
        start = match.end()
    tail = guarded[start:]
    if tail.strip():
        result.append((start, restore_dots(tail).strip()))
    return result


def count_words(sentence: str) -> int:
    """Считает слова по допущениям примечания к пункту 8.2.5.1."""
    text = QUOTED_RE.sub(" ЦИТАТА ", sentence)
    text = BRACKET_RE.sub(" ", text)  # текст в скобках — отдельное предложение
    text = THOUSANDS_RE.sub("", text)
    tokens = [t.strip(PUNCT) for t in text.split()]
    return len([t for t in tokens if t])


def bracket_parts(sentence: str) -> List[str]:
    return [m.group(1).strip() for m in BRACKET_RE.finditer(sentence) if m.group(1).strip()]


def words_of(text: str) -> List[str]:
    return [w for w in re.findall(r"[а-яёА-ЯЁ]+(?:-[а-яёА-ЯЁ]+)?", text)]


# --------------------------------------------------------------------------
# Словари правил
# --------------------------------------------------------------------------


def stem(word: str, extra: int = 3) -> str:
    return r"\b" + word + r"[а-яё]{0,%d}\b" % extra


def exact(*forms: str) -> str:
    return r"\b(?:" + "|".join(forms) + r")\b"


# Канцелярит и номинативные конструкции (8.2.3.10, 8.2.3.11)
CLERICAL = [
    (stem("осуществля"), "выполнять, делать или прямой глагол"),
    (stem("осуществл", 5), "выполнить, сделать"),
    (exact("производится", "производятся", "производился"), "выполняют"),
    (stem("являет", 2), "быть или убрать связку"),
    (exact("являются", "являлся", "являлись", "являться"), "быть или убрать связку"),
    (exact("представляет собой", "представляют собой"), "это, быть"),
    (exact("данный", "данного", "данному", "данным", "данном", "данная", "данной", "данную", "данное"), "этот"),
    (exact("вышеуказанн\\w*", "нижеследующ\\w*", "вышеописанн\\w*"), "этот, следующий"),
    (exact("в случае если", "в том случае если", "в том случае когда"), "если"),
    (exact("с целью", "в целях"), "чтобы, для"),
    (exact("в качестве"), "как"),
    (exact("при помощи", "посредством"), "через, с помощью"),
    (exact("в связи с тем что", "ввиду того что", "по причине того что"), "потому что, так как"),
    (exact("на предмет"), "для, чтобы"),
    (exact("в настоящее время", "на текущий момент", "на данный момент"), "сейчас или убрать"),
    (exact("имеет место"), "есть, происходит"),
    (exact("необходимо отметить", "стоит отметить", "важно понимать", "следует учитывать"), "убрать, дать факт"),
    (exact("в рамках данной задачи", "в рамках данного проекта"), "в этой задаче"),
    (exact("по сути", "фактически", "собственно говоря"), "убрать"),
    (r"\bдля\s+(?:получения|создания|выполнения|обновления|удаления|проверки)\b", "чтобы получить, чтобы создать"),
    (r"\b(?:производить|выполнять|осуществлять)\s+[а-яё]+(?:ние|ку|цию)\b", "заменить парой один глагол"),
]

# Иностранные слова при наличии русских эквивалентов (8.2.3.6)
FOREIGN = [
    (stem("функционал"), "функции, возможности"),
    (stem("перформанс"), "быстродействие"),
    (stem("юзер"), "пользователь"),
    (stem("девайс"), "устройство"),
    (stem("ивент"), "событие"),
    (stem("экшен"), "действие"),
    (stem("апдейт"), "обновление"),
    (stem("дедлайн"), "срок"),
    (stem("эстимейт"), "оценка"),
    (stem("скоуп"), "объём, границы"),
    (stem("воркфлоу", 0), "процесс, порядок работ"),
    (stem("челлендж"), "сложность, задача"),
    (stem("секьюрити", 0), "безопасность"),
    (stem("ворнинг"), "предупреждение"),
    (stem("имплементац"), "реализация"),
    (stem("депрекейт"), "устаревший, нерекомендуемый"),
    (exact("фича", "фичи", "фичу", "фичей", "фичах", "фичами"), "функция, возможность"),
    (exact("таска", "таски", "таску", "таской", "тасок", "тасках"), "задача"),
    (exact("кейс", "кейса", "кейсу", "кейсы", "кейсов", "кейсе"), "случай, пример"),
    (exact("митинг", "митинга", "митинге", "митинги", "колл", "колла", "колле"), "встреча, созвон"),
    (stem("консистентност", 0), "согласованность"),
]

# Сленг и жаргон (8.2.3.5)
SLANG = [
    (stem("задеплой"), "развернуть"),
    (stem("деплой"), "развёртывание"),
    (stem("пофикс"), "исправить"),
    (stem("зафикс"), "исправить"),
    (stem("фикс", 2), "исправление"),
    (stem("апрув"), "согласовать"),
    (stem("заапрув"), "согласовать"),
    (stem("отревью"), "проверить, просмотреть"),
    (stem("смёрдж"), "слить, объединить"),
    (stem("смердж"), "слить, объединить"),
    (stem("закоммит"), "зафиксировать изменения"),
    (stem("зафейл"), "завершиться с ошибкой"),
    (stem("выкат"), "опубликовать, развернуть"),
    (stem("раскат"), "развернуть"),
    (stem("затюн"), "настроить"),
    (stem("костыл"), "временное решение"),
    (exact("велосипед", "велосипеды", "велосипеда"), "собственная реализация"),
    (exact("грабли", "граблях", "граблей"), "известная ошибка"),
    (exact("баг", "бага", "багу", "баги", "багов", "багах"), "ошибка, дефект"),
    (exact("прод", "прода", "проде", "проду", "продакшен", "продакшене"), "промышленная среда"),
    (exact("стейдж", "стейджа", "стейдже"), "тестовая среда"),
    (r"\bподнять\s+(?:сервис|под|инстанс|базу)\b", "запустить"),
    (r"\b(?:упал|упала|отвалил\w*|лежит)\b", "стал недоступен, завершился с ошибкой"),
]

# Метафоры и сравнения (8.2.3.5)
METAPHOR = [
    (exact("узкое место", "узким местом", "узкого места"), "ограничение быстродействия. Назовите ресурс"),
    (exact("под капотом"), "внутри реализации"),
    (exact("из коробки"), "без дополнительной настройки"),
    (exact("на лету"), "во время работы, без остановки"),
    (exact("боевой сервер", "боевом сервере", "боевая среда"), "промышленная среда"),
    (exact("бесшовно", "бесшовный", "бесшовное"), "без прерывания работы"),
    (exact("прозрачно для пользователя"), "без действий пользователя"),
    (r"\bчёрн\w+\s+магия\b|\bмагия\b|\bмагическ\w+\b", "неявное поведение"),
    (r"\bумн\w+\s+(?:кэш|алгоритм|логик\w+)\b", "назовите правило работы"),
    (r"\bкак\s+спагетти\b", "высокая связность модулей"),
]

# Неопределённость и оценочность (8.2.3.2, 8.2.5.4)
VAGUE = [
    (exact("быстро", "медленно", "долго"), "назовите время"),
    (exact("много", "мало", "немного", "некоторое количество"), "назовите число"),
    (exact("скоро", "позже", "через некоторое время"), "назовите срок"),
    (exact("как правило", "обычно", "зачастую"), "назовите условие"),
    (exact("вроде бы", "похоже", "кажется", "по идее"), "утверждайте факт или назовите проверку"),
    (exact("просто", "легко", "очевидно", "элементарно"), "уберите оценку сложности"),
    (exact("практически всегда", "почти всегда"), "назовите долю случаев"),
    (exact("и так далее", "и тому подобное"), "дайте полный список или правило отбора"),
    (exact("что-то пошло не так"), "назовите отказавший компонент и код ошибки"),
    (exact("довольно", "достаточно неплохо", "весьма"), "уберите или назовите величину"),
]

UI_WORDS = [
    (exact("кнопка", "кнопку", "кнопки", "кнопке", "кнопкой"), "назовите цель действия"),
    (exact("ссылка", "ссылку", "ссылки", "ссылке", "ссылкой"), "назовите цель действия"),
]


def compile_lexicon(pairs: Sequence[Tuple[str, str]], rule: str, clause: str, severity: str):
    out = []
    for pattern, replacement in pairs:
        out.append((re.compile(pattern, re.IGNORECASE), replacement, rule, clause, severity))
    return out


LEXICON = []
LEXICON += compile_lexicon(CLERICAL, "STR042", "8.2.3.10", "warning")
LEXICON += compile_lexicon(FOREIGN, "STR041", "8.2.3.6", "warning")
LEXICON += compile_lexicon(SLANG, "STR040", "8.2.3.5", "warning")
LEXICON += compile_lexicon(METAPHOR, "STR040", "8.2.3.5", "warning")
LEXICON += compile_lexicon(VAGUE, "STR043", "8.2.3.2", "info")
UI_LEXICON = compile_lexicon(UI_WORDS, "STR051", "8.2.3.18", "info")


# --------------------------------------------------------------------------
# Морфологические эвристики
# --------------------------------------------------------------------------

PARTICIPLE_ACTIVE = re.compile(
    r"\b[а-яё]{3,}(?:ущ|ющ|ащ|ящ|вш)(?:ий|ая|ее|ие|его|ему|им|ими|их|ую|юю|ей|ем|ом|ого|ых|ым)\b",
    re.IGNORECASE,
)
PARTICIPLE_PASSIVE = re.compile(
    r"\b[а-яё]{3,}(?:нн|енн|анн|янн|ённ)(?:ый|ая|ое|ые|ого|ому|ым|ых|ыми|ую|ом|ей)\b",
    re.IGNORECASE,
)
PARTICIPLE_STOP = {
    "длинный", "странный", "современный", "временный", "постоянный", "обыкновенный",
    "ценный", "истинный", "военный", "деревянный", "оловянный", "стеклянный",
    "единственный", "естественный", "ответственный", "существенный", "общественный",
    "государственный", "качественный", "количественный", "искусственный",
    "внутренний", "торжественный", "мгновенный", "законный", "равный", "главный",
    "нижний", "лучший", "хороший", "больший", "меньший", "старший", "младший",
    "будущий", "настоящий", "общий", "текущий", "следующий", "соответствующий",
}
# Прилагательные и существительные с -нн-, которые не являются причастиями.
PARTICIPLE_STOP_STEMS = (
    "переменн", "современн", "длинн", "странн", "ценн", "оконн", "временн",
    "постоянн", "единственн", "естественн", "ответственн", "существенн",
    "общественн", "государственн", "качественн", "количественн", "искусственн",
    "военн", "деревянн", "стеклянн", "оловянн", "истинн", "законн", "мгновенн",
    "торжественн", "внутренн", "письменн", "численн", "обыкновенн", "священн",
    "множественн", "неопределённ", "неопределенн", "маркированн", "подлежащ",
    "настоящ", "текущ", "следующ", "соответствующ", "будущ", "общ",
    "лучш", "хорош", "больш", "меньш", "старш", "младш", "нижн", "внешн",
    "иностранн", "государственн", "естественн", "машинн", "художественн",
    "одновременн", "распространённ", "распространенн", "упрощённ", "упрощенн",
)


def is_participle_stop(word: str) -> bool:
    low = word.lower()
    return low in PARTICIPLE_STOP or low.startswith(PARTICIPLE_STOP_STEMS)

GERUND_RE = re.compile(r"\b[а-яё]{3,}(?:ывая|ивая|уя|вши|вшись)\b|\b[а-яё]{2,}(?<!л)(?:ясь|ась)\b", re.IGNORECASE)
GERUND_WORDS = {
    "имея", "зная", "делая", "являясь", "исходя", "начиная", "включая",
    "считая", "получая", "создавая", "обрабатывая", "обеспечивая", "позволяя",
    "проверяя", "выполняя", "применяя", "используя", "учитывая", "основываясь",
}
GERUND_STOP = {"статуя", "струя", "сбруя", "аллилуя", "туя"}

REFLEXIVE_PASSIVE = re.compile(r"\b[а-яё]{4,}(?:ется|ются|ится|атся|ятся)\b", re.IGNORECASE)
REFLEXIVE_STOP = {
    "нравится", "боится", "смеётся", "смеется", "остаётся", "остается",
    "относится", "стремится", "случается", "оказывается", "получается",
    "является", "являются",  # обрабатывает STR013
}

SHORT_PASSIVE = re.compile(
    r"\b[а-яё]{4,}(?:ен|ена|ено|ены|ён|ан|ана|ано|аны|ята|ято|яты|ыт|ыта|ыто|ыты)\b",
    re.IGNORECASE,
)
# Краткие прилагательные и существительные с теми же окончаниями.
SHORT_PASSIVE_STOP = {
    "обязателен", "доступен", "важен", "нужен", "полезен", "возможен",
    "способен", "уверен", "силен", "силён", "свободен", "ясен", "сложен",
    "должен", "значителен", "эффективен", "опасен", "правилен", "виден",
    "стакан", "карман", "вулкан", "капитан", "барабан", "ветеран", "чемодан",
    "страна", "страны", "цена", "цены", "сцена", "сцены", "смена", "смены",
    "стена", "стены", "пена", "арена", "антенна", "замена", "замены", "измена",
    "сирена", "вена", "колена", "племена", "времена", "имена", "семена",
    "знамена", "планы", "органы", "экраны", "карманы", "романы", "туманы",
    "океаны", "вулканы", "капитаны", "раны", "охрана", "охраны", "поляна",
    "мембрана", "обмана", "корыто", "долото", "болото", "полено", "колено",
    "звено", "письмена", "заняты", "война", "весна", "десна",
}
BE_PASSIVE = re.compile(
    r"\b(?:был|была|было|были|будет|будут|быть)\s+[а-яё]{4,}(?:ен|ена|ено|ены|ан|ана|ано|аны|т|та|то|ты)\b",
    re.IGNORECASE,
)

COMPOUND_PREDICATE = re.compile(
    r"\b(?:является|являются|являлся|являлась|являлись|представляет собой|представляют собой)\b",
    re.IGNORECASE,
)

IMPERATIVE_SG = {
    "нажми", "открой", "закрой", "введи", "выбери", "проверь", "установи",
    "запусти", "добавь", "удали", "сохрани", "посмотри", "сделай", "укажи",
    "замени", "настрой", "перейди", "скопируй", "вставь", "включи", "выключи",
    "отправь", "создай", "напиши", "прочитай", "читай", "смотри", "жми",
    "кликни", "обнови", "измени", "задай", "возьми", "поставь", "убери",
    "останови", "перезапусти", "подожди", "попробуй", "убедись", "учти",
    "заполни", "отключи", "подключи", "собери", "разверни", "откати", "жди",
}
IMPERATIVE_PL = re.compile(r"\b[а-яё]{3,}(?:йте|ите|ьте)\b", re.IGNORECASE)
IMPERATIVE_PL_STOP = {"лимите", "магните", "аппетите", "паразите", "граните"}

ADJ_END = re.compile(
    r"(?:ый|ий|ой|ая|яя|ое|ее|ые|ие|ого|его|ому|ему|ым|им|ыми|ими|ых|их|ую|юю)$",
    re.IGNORECASE,
)
VERB_END = re.compile(
    r"(?:ть|ться|ет|ёт|ут|ют|ит|ат|ят|ем|ешь|ишь|ал|ял|ил|ел|ла|ло|ли|лась|лись)$",
    re.IGNORECASE,
)
FUNCTION_WORDS = {
    "в", "во", "на", "с", "со", "к", "ко", "по", "из", "от", "до", "за", "над",
    "под", "при", "про", "для", "без", "через", "между", "перед", "около",
    "и", "или", "а", "но", "да", "если", "что", "чтобы", "как", "когда", "то",
    "не", "ни", "же", "ли", "бы", "уже", "ещё", "еще", "только", "также",
    "этот", "эта", "это", "эти", "тот", "та", "те", "он", "она", "они", "оно",
    "его", "её", "их", "все", "всё", "весь", "вся", "там", "тут", "здесь",
    "после", "перед", "вместо", "кроме", "вдоль", "против", "более", "менее",
}
ADVERB_STOP = {
    "быстро", "медленно", "точно", "далеко", "близко", "рано", "поздно",
    "хорошо", "плохо", "нужно", "можно", "надо", "должно", "равно", "давно",
    "просто", "сложно", "верно", "неверно", "часто", "редко", "сразу", "затем",
}

SEMICOLON_LIST = re.compile(r";")


# --------------------------------------------------------------------------
# Подготовка исходных файлов
# --------------------------------------------------------------------------

LINE_COMMENT = {
    ".py": ["#"], ".sh": ["#"], ".bash": ["#"], ".zsh": ["#"], ".rb": ["#"],
    ".pl": ["#"], ".tf": ["#"], ".toml": ["#"], ".ini": ["#", ";"], ".conf": ["#"],
    ".yml": ["#"], ".yaml": ["#"], ".r": ["#"], ".jl": ["#"],
    ".js": ["//"], ".ts": ["//"], ".tsx": ["//"], ".jsx": ["//"], ".mjs": ["//"],
    ".go": ["//"], ".java": ["//"], ".c": ["//"], ".h": ["//"], ".cpp": ["//"],
    ".hpp": ["//"], ".cs": ["//"], ".rs": ["//"], ".kt": ["//"], ".swift": ["//"],
    ".scala": ["//"], ".php": ["//", "#"], ".css": [], ".scss": ["//"],
    ".sql": ["--"], ".lua": ["--"], ".hs": ["--"],
}
BLOCK_COMMENT = {
    ".js": ("/*", "*/"), ".ts": ("/*", "*/"), ".tsx": ("/*", "*/"),
    ".jsx": ("/*", "*/"), ".mjs": ("/*", "*/"), ".go": ("/*", "*/"),
    ".java": ("/*", "*/"), ".c": ("/*", "*/"), ".h": ("/*", "*/"),
    ".cpp": ("/*", "*/"), ".hpp": ("/*", "*/"), ".cs": ("/*", "*/"),
    ".rs": ("/*", "*/"), ".kt": ("/*", "*/"), ".swift": ("/*", "*/"),
    ".scala": ("/*", "*/"), ".php": ("/*", "*/"), ".css": ("/*", "*/"),
    ".scss": ("/*", "*/"), ".sql": ("/*", "*/"), ".html": ("<!--", "-->"),
    ".xml": ("<!--", "-->"), ".vue": ("<!--", "-->"),
}
SOURCE_EXT = set(LINE_COMMENT) | set(BLOCK_COMMENT)
TEXT_EXT = {".md", ".markdown", ".txt", ".rst", ".adoc", ""}


def extract_comments(lines: List[str], ext: str) -> List[Tuple[int, str]]:
    """Достаёт текст комментариев. Разбор упрощённый: строки в кавычках не отслеживает."""
    out: List[Tuple[int, str]] = []
    markers = LINE_COMMENT.get(ext, ["#"])
    block = BLOCK_COMMENT.get(ext)
    in_block = False
    in_doc = None  # тройные кавычки Python
    for number, raw in enumerate(lines, start=1):
        line = raw
        if in_doc is not None:
            end = line.find(in_doc)
            if end >= 0:
                out.append((number, line[:end]))
                in_doc = None
            else:
                out.append((number, line))
            continue
        if in_block and block:
            end = line.find(block[1])
            if end >= 0:
                out.append((number, line[:end]))
                line = line[end + len(block[1]) :]
                in_block = False
            else:
                out.append((number, line))
                continue
        if ext == ".py":
            for quote in ('"""', "'''"):
                pos = line.find(quote)
                if pos >= 0 and line.count(quote) == 1:
                    out.append((number, line[pos + 3 :]))
                    in_doc = quote
                    break
                if pos >= 0 and line.count(quote) >= 2:
                    parts = line.split(quote)
                    if len(parts) >= 3:
                        out.append((number, parts[1]))
            if in_doc is not None:
                continue
        if block:
            start = line.find(block[0])
            if start >= 0:
                end = line.find(block[1], start + len(block[0]))
                if end >= 0:
                    out.append((number, line[start + len(block[0]) : end]))
                    line = line[end + len(block[1]) :]
                else:
                    out.append((number, line[start + len(block[0]) :]))
                    in_block = True
                    continue
        for marker in markers:
            pos = line.find(marker)
            if pos >= 0 and line[:pos].count('"') % 2 == 0 and line[:pos].count("'") % 2 == 0:
                out.append((number, line[pos + len(marker) :]))
                break
    return [(n, t) for n, t in out if CYRILLIC.search(t)]


FENCE_RE = re.compile(r"^\s*(```|~~~)")
INLINE_CODE_RE = re.compile(r"`[^`]*`")
URL_RE = re.compile(r"https?://\S+")
HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
LIST_MARKER_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
TABLE_RE = re.compile(r"^\s*\|")
TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$")


def strip_html_comments(line: str) -> str:
    """Убирает комментарии <!-- ... --> без шаблона с .*? (он квадратичен)."""
    if "<!--" not in line:
        return line
    parts = []
    position = 0
    while True:
        start = line.find("<!--", position)
        if start < 0:
            break
        end = line.find("-->", start + 4)
        if end < 0:
            break
        parts.append(line[position:start])
        parts.append(" ")
        position = end + 3
    parts.append(line[position:])
    return "".join(parts)


def strip_links(line: str) -> str:
    """Заменяет [текст](адрес) на текст без шаблона с [^\]]* (он квадратичен)."""
    if "](" not in line:
        return line
    parts = []
    position = 0
    while True:
        start = line.find("[", position)
        if start < 0:
            break
        close = line.find("]", start + 1)
        if close < 0:
            break
        if not line.startswith("(", close + 1):
            position = close + 1
            continue
        end = line.find(")", close + 2)
        if end < 0:
            break
        parts.append(line[position:start])
        parts.append(line[start + 1:close])
        position = end + 1
    parts.append(line[position:])
    return "".join(parts)


def frontmatter_end(lines: List[str]) -> int:
    """Номер строки закрывающего маркера frontmatter или 0.

    Первая `---` без ключей внутри — горизонтальная линия Markdown, а не
    заголовок: иначе весь текст после неё молча выпадал из проверки.
    """
    if not lines or lines[0].strip() != "---":
        return 0
    for index in range(1, min(len(lines), 200)):
        if lines[index].strip() in ("---", "..."):
            return index + 1 if any(":" in row for row in lines[1:index]) else 0
    return 0


def prepare_markdown(lines: List[str]) -> List[Tuple[int, str, bool]]:
    """Возвращает список (номер строки, текст, это_проза).

    Код, таблицы и служебные строки помечены как не-проза: для них
    проверяют только лексику, но не длину предложений.
    """
    out: List[Tuple[int, str, bool]] = []
    in_fence = False
    front_end = frontmatter_end(lines)
    for number, raw in enumerate(lines, start=1):
        line = raw.rstrip("\n")
        if front_end and number <= front_end:
            out.append((number, "", False))
            continue
        if FENCE_RE.match(line):
            in_fence = not in_fence
            out.append((number, "", False))
            continue
        if in_fence:
            out.append((number, "", False))
            continue
        prose = True
        if TABLE_RE.match(line) or TABLE_SEP_RE.match(line):
            prose = False
        if LIST_MARKER_RE.match(line) or HEADING_RE.match(line):
            # Пункт списка и заголовок начинают новый блок.
            out.append((number, "", False))
        text = strip_html_comments(line)
        text = strip_links(text)
        text = URL_RE.sub("ССЫЛКАКОД", text)
        text = INLINE_CODE_RE.sub("КОД", text)
        text = HEADING_RE.sub("", text)
        text = LIST_MARKER_RE.sub("", text)
        text = text.replace("|", " ")
        out.append((number, text, prose))
    return out


# --------------------------------------------------------------------------
# Глоссарий проекта
# --------------------------------------------------------------------------


class GlossaryError(ValueError):
    """Ошибка конфигурации глоссария: сообщение без traceback."""


@dataclass
class Glossary:
    terms: Dict[str, List[str]] = field(default_factory=dict)
    abbreviations: Dict[str, str] = field(default_factory=dict)
    banned: Dict[str, str] = field(default_factory=dict)
    allow: List[str] = field(default_factory=list)

    @staticmethod
    def load(path: str) -> "Glossary":
        """Читает глоссарий. Ошибка конфигурации: GlossaryError, файла: OSError."""
        with open(path, encoding="utf-8", errors="replace") as handle:
            try:
                data = json.load(handle)
            except ValueError as error:
                raise GlossaryError("это не JSON: %s" % error) from error
        if not isinstance(data, dict):
            raise GlossaryError("ожидается объект JSON, получено: %s" % type(data).__name__)

        def clean(name: str) -> dict:
            section = data.get(name)
            if section is None:
                return {}
            if not isinstance(section, dict):
                raise GlossaryError("раздел «%s» должен быть объектом JSON" % name)
            return {str(k): v for k, v in section.items() if not str(k).startswith("$")}

        terms = {}
        for canonical, synonyms in clean("terms").items():
            values = [synonyms] if isinstance(synonyms, str) else synonyms
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise GlossaryError("синонимы термина «%s»: ожидается строка или список строк"
                                    % canonical)
            terms[canonical] = [v for v in values if v.strip()]

        abbreviations = {}
        for short, full in clean("abbreviations").items():
            if not isinstance(full, str):
                raise GlossaryError("расшифровка «%s» должна быть строкой" % short)
            abbreviations[short] = full

        banned = {}
        for word, replacement in clean("banned").items():
            if not isinstance(replacement, str):
                raise GlossaryError("замена для «%s» должна быть строкой" % word)
            banned[word] = replacement

        allow_section = data.get("allow") or {}
        if not isinstance(allow_section, dict):
            raise GlossaryError("раздел «allow» должен быть объектом JSON")
        words = allow_section.get("words", [])
        if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
            raise GlossaryError("allow.words: ожидается список строк")
        allow = [w.lower() for w in words if w.strip()]
        return Glossary(terms=terms, abbreviations=abbreviations, banned=banned, allow=allow)

    def extra_lexicon(self):
        out = []
        for canonical, synonyms in self.terms.items():
            for synonym in synonyms:
                out.append(
                    (
                        re.compile(stem(re.escape(synonym.lower()), 3), re.IGNORECASE),
                        "канонический термин «%s»" % canonical,
                        "STR060",
                        "8.2.3.7",
                        "warning",
                    )
                )
        for word, replacement in self.banned.items():
            out.append(
                (
                    re.compile(stem(re.escape(word.lower()), 3), re.IGNORECASE),
                    replacement,
                    "STR041",
                    "8.2.3.6",
                    "warning",
                )
            )
        return out


# --------------------------------------------------------------------------
# Проверки
# --------------------------------------------------------------------------


# Allow-список глоссария относится к лексике, но не к длине предложения и абзаца.
ALLOWABLE_RULES = frozenset({"STR040", "STR041", "STR042", "STR043", "STR051", "STR060"})


class Linter:
    def __init__(self, mode: str = "docs", max_words: int = 20, max_sentences: int = 6,
                 glossary: Optional[Glossary] = None):
        self.mode = mode
        self.max_words = max_words
        self.max_sentences = max_sentences
        self.glossary = glossary or Glossary()
        self.lexicon = list(LEXICON) + self.glossary.extra_lexicon()
        if mode == "docs":
            self.lexicon += UI_LEXICON
        self.lexicon_prefilter = (
            re.compile("|".join("(?:%s)" % pattern.pattern for pattern, _, _, _, _ in self.lexicon),
                       re.IGNORECASE)
            if self.lexicon else None
        )
        self.allow_re = (
            re.compile(r"\b(?:%s)\b" % "|".join(re.escape(w) for w in self.glossary.allow))
            if self.glossary.allow else None
        )

    # -- вспомогательное ---------------------------------------------------

    def allowed(self, rule: str, fragment: str) -> bool:
        if rule not in ALLOWABLE_RULES or self.allow_re is None:
            return False
        return bool(self.allow_re.search(fragment.lower()))

    def add(self, out: List[Finding], path: str, line: int, rule: str, severity: str,
            clause: str, message: str, fragment: str = "", suggestion: str = "") -> None:
        if fragment and self.allowed(rule, fragment):
            return
        out.append(Finding(path, line, rule, severity, clause, message, fragment.strip(), suggestion))

    # -- правила уровня предложения ---------------------------------------

    def check_sentence(self, out: List[Finding], path: str, line: int, sentence: str) -> None:
        if not CYRILLIC.search(sentence):
            return
        low = sentence.lower().replace("ё", "ё")

        length = count_words(sentence)
        if length > self.max_words:
            self.add(out, path, line, "STR001", "error", "8.2.5.1",
                     "Предложение содержит %d слов при пределе %d. Разбейте его." % (length, self.max_words),
                     shorten(sentence))
        for part in bracket_parts(sentence):
            part_length = count_words(part)
            if part_length > self.max_words:
                self.add(out, path, line, "STR001", "error", "8.2.5.1",
                         "Текст в скобках считают отдельным предложением: %d слов." % part_length,
                         shorten(part))

        for regex in (PARTICIPLE_ACTIVE, PARTICIPLE_PASSIVE):
            for match in regex.finditer(sentence):
                if is_participle_stop(match.group(0)):
                    continue
                self.add(out, path, line, "STR010", "warning", "8.2.3.11",
                         "Причастие «%s». Замените придаточным или отдельным предложением." % match.group(0),
                         match.group(0))

        for match in GERUND_RE.finditer(sentence):
            word = match.group(0).lower()
            if word in GERUND_STOP:
                continue
            self.add(out, path, line, "STR011", "warning", "8.2.3.11",
                     "Деепричастие «%s». Разбейте предложение." % match.group(0), match.group(0))
        for word in words_of(low):
            if word in GERUND_WORDS:
                self.add(out, path, line, "STR011", "warning", "8.2.3.11",
                         "Деепричастие «%s». Разбейте предложение." % word, word)

        for match in REFLEXIVE_PASSIVE.finditer(sentence):
            if match.group(0).lower() in REFLEXIVE_STOP:
                continue
            self.add(out, path, line, "STR012", "warning", "8.2.3.13",
                     "Возможен страдательный залог: «%s». Примените действительный залог." % match.group(0),
                     match.group(0))
        if self.mode != "report":
            # В отчёте краткое причастие сообщает результат: «Кэш переписан».
            # Пункт 8.2.3.13 ограничен инструкциями, отчёт под него не подпадает.
            for match in SHORT_PASSIVE.finditer(sentence):
                if match.group(0).lower() in SHORT_PASSIVE_STOP:
                    continue
                self.add(out, path, line, "STR012", "warning", "8.2.3.13",
                         "Возможно краткое страдательное причастие: «%s»." % match.group(0),
                         match.group(0))
        for match in BE_PASSIVE.finditer(sentence):
            self.add(out, path, line, "STR012", "warning", "8.2.3.13",
                     "Страдательный залог: «%s»." % match.group(0), match.group(0))

        for match in COMPOUND_PREDICATE.finditer(sentence):
            self.add(out, path, line, "STR013", "warning", "8.2.3.11",
                     "Связка «%s». Уберите её или замените глаголом." % match.group(0), match.group(0))

        self.check_noun_chain(out, path, line, sentence)
        self.check_imperative(out, path, line, sentence)

        if len(SEMICOLON_LIST.findall(sentence)) >= 2:
            self.add(out, path, line, "STR050", "info", "8.2.3.16",
                     "Перечисление внутри предложения. Оформите вертикальным маркированным списком.",
                     shorten(sentence))

        if self.lexicon_prefilter is None or self.lexicon_prefilter.search(sentence):
            # Один общий шаблон отсекает предложения без единого совпадения.
            for pattern, replacement, rule, clause, severity in self.lexicon:
                match = pattern.search(sentence)
                if match:
                    self.add(out, path, line, rule, severity, clause,
                             "«%s» → %s" % (match.group(0), replacement), match.group(0), replacement)

    def check_noun_chain(self, out: List[Finding], path: str, line: int, sentence: str) -> None:
        run: List[str] = []
        for token in re.findall(r"[а-яёА-ЯЁ]+", sentence):
            low = token.lower()
            base = re.sub(r"(?:ся|сь)$", "", low)
            nounish = (
                len(low) >= 4
                and low not in FUNCTION_WORDS
                and low not in ADVERB_STOP
                and not ADJ_END.search(low)
                and not VERB_END.search(base)
            )
            if nounish:
                run.append(token)
                continue
            if len(run) >= 3:
                self.add(out, path, line, "STR020", "info", "8.2.3.10",
                         "Возможна цепочка существительных: «%s». Примените глагол или сокращение."
                         % " ".join(run), " ".join(run))
            run = []
        if len(run) >= 3:
            self.add(out, path, line, "STR020", "info", "8.2.3.10",
                     "Возможна цепочка существительных: «%s». Примените глагол или сокращение."
                     % " ".join(run), " ".join(run))

    def check_imperative(self, out: List[Finding], path: str, line: int, sentence: str) -> None:
        tokens = re.findall(r"[а-яёА-ЯЁ]+", sentence)
        for index, token in enumerate(tokens):
            if token.lower() in IMPERATIVE_SG and index <= 2:
                self.add(out, path, line, "STR030", "error", "8.2.3.9",
                         "Повелительное наклонение единственного числа: «%s». Примените множественное число."
                         % token, token)
                break
        plural = [m.group(0) for m in IMPERATIVE_PL.finditer(sentence)
                  if m.group(0).lower() not in IMPERATIVE_PL_STOP]
        if len(plural) >= 2 and " или " not in sentence.lower():
            self.add(out, path, line, "STR031", "warning", "8.2.5.2",
                     "В предложении несколько команд: %s. Разделите предложения."
                     % ", ".join("«%s»" % p for p in plural), shorten(sentence))

    # -- правила уровня абзаца и документа ---------------------------------

    def check_document(self, path: str, units: List[Tuple[int, str, bool]],
                       break_lines: bool = False) -> List[Finding]:
        out: List[Finding] = []
        paragraphs: List[Tuple[int, str, List[Tuple[int, int]]]] = []
        buffer: List[Tuple[int, str]] = []
        previous_line = None
        for number, text, prose in units:
            gap = previous_line is not None and number > previous_line + 1
            if text.strip() and prose and not gap:
                buffer.append((number, text))
                previous_line = number
                continue
            if buffer:
                paragraphs.append(build_block(buffer, break_lines))
                buffer = []
            if text.strip() and prose:
                buffer.append((number, text))
                previous_line = number
                continue
            previous_line = number if text.strip() else previous_line
            if text.strip() and not prose:
                for _, sentence in split_sentences(text):
                    self.check_lexicon_only(out, path, number, sentence)
        if buffer:
            paragraphs.append(build_block(buffer, break_lines))

        single_sentence = 0
        for line, paragraph, offsets in paragraphs:
            sentences = split_sentences(paragraph)
            for offset, sentence in sentences:
                self.check_sentence(out, path, line_at(offsets, offset, line), sentence)
            if self.mode != "chat" and len(sentences) > self.max_sentences:
                self.add(out, path, line, "STR002", "warning", "8.2.6.2",
                         "Абзац содержит %d предложений при пределе %d. Разделите абзац."
                         % (len(sentences), self.max_sentences), shorten(paragraph))
            if len(sentences) == 1:
                single_sentence += 1
        if self.mode == "docs" and len(paragraphs) >= 10:
            allowed = max(1, len(paragraphs) // 10)
            if single_sentence > allowed:
                self.add(out, path, paragraphs[0][0], "STR003", "info", "8.2.6.2",
                         "Абзацев из одного предложения: %d при норме %d на %d абзацев."
                         % (single_sentence, allowed, len(paragraphs)))
        out.extend(self.check_abbreviations(path, units))
        return out

    def check_lexicon_only(self, out: List[Finding], path: str, line: int, sentence: str) -> None:
        if not CYRILLIC.search(sentence):
            return
        if self.lexicon_prefilter is not None and not self.lexicon_prefilter.search(sentence):
            return
        for pattern, replacement, rule, clause, severity in self.lexicon:
            match = pattern.search(sentence)
            if match:
                self.add(out, path, line, rule, severity, clause,
                         "«%s» → %s" % (match.group(0), replacement), match.group(0), replacement)

    def check_abbreviations(self, path: str, units: List[Tuple[int, str, bool]]) -> List[Finding]:
        out: List[Finding] = []
        if not self.glossary.abbreviations:
            return out
        starts: List[Tuple[int, int]] = []
        position = 0
        for number, text, _ in units:
            starts.append((position, number))
            position += len(text) + 1
        joined = "\n".join(text for _, text, _ in units)
        for abbreviation, full in self.glossary.abbreviations.items():
            match = re.search(r"\b%s\b" % re.escape(abbreviation), joined)
            if not match:
                continue
            head = joined[: match.start()]
            first_word = full.split()[0] if full.split() else full
            if first_word.lower() in head.lower():
                continue
            line = line_at(starts, match.start(), starts[0][1] if starts else 1)
            self.add(out, path, line, "STR061", "info", "8.2.3.8",
                     "Сокращение «%s» встречается без расшифровки. Приведите полную форму: %s."
                     % (abbreviation, full), abbreviation)
        return out


def build_block(items: List[Tuple[int, str]], break_lines: bool):
    """Склеивает строки абзаца и запоминает смещение каждой строки.

    В режиме комментариев строка без конечного знака препинания перед строкой
    с прописной буквы считается концом предложения.
    """
    text = ""
    offsets: List[Tuple[int, int]] = []
    for number, raw in items:
        chunk = raw.strip()
        if not chunk:
            continue
        if text:
            if break_lines and text[-1] not in ".!?:;,-—" and chunk[:1].isupper():
                text += ". "
            else:
                text += " "
        offsets.append((len(text), number))
        text += chunk
    start = offsets[0][1] if offsets else (items[0][0] if items else 0)
    return start, text, offsets


def line_at(offsets: List[Tuple[int, int]], position: int, default: int) -> int:
    """Номер строки по смещению. offsets идут по возрастанию: двоичный поиск."""
    index = bisect.bisect_right(offsets, (position, float("inf"))) - 1
    return offsets[index][1] if index >= 0 else default


def dedupe(findings: List[Finding]) -> List[Finding]:
    """Убирает повторы. Один фрагмент в одной строке даёт одну находку."""
    findings = sorted(findings, key=lambda f: (f.path, f.line or 0, f.rule))
    seen = set()
    out = []
    for finding in findings:
        if not finding.fragment:
            out.append(finding)
            continue
        key = (finding.path, finding.line, finding.fragment.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(finding)
    return out


def shorten(text: str, limit: int = 90) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


# --------------------------------------------------------------------------
# Сравнение исходника и результата (--before)
# --------------------------------------------------------------------------

CODE_SPAN_RE = re.compile(r"(?<!`)`{1,8}([^`\n]+?)(?<!`)`{1,8}(?!`)")
QUOTE_LITERAL_RE = re.compile(r"«([^«»\n]+)»|“([^“”\n]+)”|\"([^\"\n]{1,120})\"")
URL_LITERAL_RE = re.compile(r"https?://[^\s<>«»`]+")
PATH_LITERAL_RE = re.compile(r"(?<![\w.-])(?:/|\./|\.\./)[\w./-]+")
KEY_LITERAL_RE = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")
EXTRA_LITERAL_RES = (URL_LITERAL_RE, PATH_LITERAL_RE, KEY_LITERAL_RE)

NUMBER_RE = re.compile(r"(?<![\w])[+-]?\d+(?:[.,]\d+){0,3}")
THOUSANDS_RE = re.compile(r"(?<=\d)[ \u00a0](?=\d{3}\b)")
UNIT_RE = re.compile(
    r"(?<![\w])([+-]?\d+(?:[.,]\d+){0,3})\s*"
    r"(миллисекунд[а-яё]*|мс|секунд[а-яё]*|сек|с|минут[а-яё]*|мин|час[а-яё]*|ч|"
    r"терабайт[а-яё]*|гигабайт[а-яё]*|мегабайт[а-яё]*|килобайт[а-яё]*|байт[а-яё]*|тб|гб|мб|кб|"
    r"миллиметр[а-яё]*|сантиметр[а-яё]*|километр[а-яё]*|метр[а-яё]*|мм|см|км|м|"
    r"килограмм[а-яё]*|грамм[а-яё]*|кг|г|год[а-яё]*|%|°c|ms|s|min|h|kb|mb|gb)(?!\w)",
    re.IGNORECASE,
)
UNIT_CANON = [
    ("миллисекунд", "ms"), ("мс", "ms"), ("ms", "ms"),
    ("секунд", "s"), ("сек", "s"), ("с", "s"), ("s", "s"),
    ("минут", "min"), ("мин", "min"), ("min", "min"),
    ("час", "h"), ("ч", "h"), ("h", "h"),
    ("терабайт", "TB"), ("тб", "TB"),
    ("гигабайт", "GB"), ("гб", "GB"), ("gb", "GB"),
    ("мегабайт", "MB"), ("мб", "MB"), ("mb", "MB"),
    ("килобайт", "KB"), ("кб", "KB"), ("kb", "KB"),
    ("байт", "B"),
    ("миллиметр", "mm"), ("мм", "mm"),
    ("сантиметр", "cm"), ("см", "cm"),
    ("километр", "km"), ("км", "km"),
    ("метр", "m"), ("м", "m"),
    ("килограмм", "kg"), ("кг", "kg"),
    ("грамм", "g"), ("г", "g"),
    ("год", "year"), ("%", "%"), ("°c", "°C"),
]

BOUND_RE = re.compile(
    r"\b(?:не\s+(?:более|менее|больше|меньше|позднее|ранее)|"
    r"как\s+(?:минимум|максимум)|более|менее|больше|меньше)\b",
    re.IGNORECASE,
)
BOUND_CANON = {"не больше": "не более", "не меньше": "не менее",
               "больше": "более", "меньше": "менее"}

MARKERS = [
    ("STR110", "отрицания", re.compile(r"\b(?:не|нет|нельзя|запрещено|запрещается|без)\b", re.IGNORECASE)),
    ("STR111", "обязанности", re.compile(r"\b(?:необходимо|обязательно|должен|должна|должно|должны|требуется|надо|следует)\b", re.IGNORECASE)),
    ("STR112", "разрешения", re.compile(r"\b(?:можно|разрешено|разрешается|допускается)\b", re.IGNORECASE)),
    ("STR113", "рекомендации", re.compile(r"\b(?:рекомендуется|рекомендуем|желательно)\b", re.IGNORECASE)),
    ("STR114", "условия", re.compile(r"\b(?:если|при условии|когда|в случае)\b", re.IGNORECASE)),
    ("STR115", "ограничения", re.compile(r"\b(?:только|лишь|исключительно)\b", re.IGNORECASE)),
    ("STR116", "исключения", re.compile(r"\b(?:кроме|за исключением)\b", re.IGNORECASE)),
    ("STR117", "одновременности", re.compile(r"\b(?:одновременно|удерживая|в то же время)\b", re.IGNORECASE)),
]
RESTRICTION_RE = re.compile(r"\b(?:только|лишь|исключительно)\b", re.IGNORECASE)
# Синонимы внутри одной группы не считаются изменением смысла.
MARKER_CANON = {"STR115": {"лишь": "только", "исключительно": "только"}}


def literal_spans(text: str) -> List[Tuple[int, int]]:
    """Возвращает диапазоны литералов: код, цитаты, ссылки, пути, ключи задач."""
    spans = [match.span(1) for match in CODE_SPAN_RE.finditer(text)]
    for match in QUOTE_LITERAL_RE.finditer(text):
        for group in range(1, 4):
            if match.group(group) is not None:
                spans.append(match.span(group))
                break
    for regex in EXTRA_LITERAL_RES:
        spans.extend(match.span(0) for match in regex.finditer(text))
    return spans


def merged_spans(text: str) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    for start, end in sorted(literal_spans(text)):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def mask_from_spans(text: str, spans: List[Tuple[int, int]]) -> str:
    """Заменяет литералы пробелами, не создавая объект на каждый символ."""
    parts = []
    last = 0
    for start, end in spans:
        parts.append(text[last:start])
        parts.append(" " * (end - start))
        last = end
    parts.append(text[last:])
    return "".join(parts)


def mask_literals(text: str) -> str:
    """Заменяет литералы пробелами: проверки смысла не считают код и цитаты."""
    return mask_from_spans(text, merged_spans(text))


def literal_counter(text: str, spans: Optional[List[Tuple[int, int]]] = None) -> Counter:
    spans = merged_spans(text) if spans is None else spans
    out: Counter = Counter()
    for start, end in spans:
        value = " ".join(text[start:end].split())
        if value:
            out[value] += 1
    return out


def normalize_number(token: str) -> str:
    token = token.replace("\u00a0", "").replace(" ", "").replace(",", ".")
    sign = ""
    if token[:1] in "+-":
        sign, token = token[0], token[1:]
    parts = token.split(".")
    whole = parts[0].lstrip("0") or "0"
    if len(parts) == 1:
        return ("-" if sign == "-" else "") + whole
    frac = ".".join(parts[1:])
    if len(parts) == 2:
        frac = frac.rstrip("0")
    if not frac:
        return ("-" if sign == "-" else "") + whole
    return ("-" if sign == "-" else "") + whole + "." + frac


def number_counter(text: str, masked: Optional[str] = None) -> Counter:
    masked = mask_literals(text) if masked is None else masked
    masked = THOUSANDS_RE.sub("", masked)
    return Counter(normalize_number(match.group(0)) for match in NUMBER_RE.finditer(masked))


def canon_unit(unit: str, number: str = "") -> str:
    low = unit.lower().replace("ё", "е")
    if low.startswith("год"):
        return "year"
    if low == "г" and re.match(r"^(?:1[89]|20)\d{2}$", number):
        return "year"  # «2020 г.» означает год, а не граммы
    for prefix, canon in UNIT_CANON:
        if low == prefix or (len(prefix) > 1 and low.startswith(prefix)):
            return canon
    return low


def quantity_counter(text: str, masked: Optional[str] = None) -> Counter:
    masked = mask_literals(text) if masked is None else masked
    masked = THOUSANDS_RE.sub("", masked)
    out: Counter = Counter()
    for match in UNIT_RE.finditer(masked):
        number = normalize_number(match.group(1))
        out[(number, canon_unit(match.group(2), number))] += 1
    return out


def canon_bound(value: str) -> str:
    low = " ".join(value.lower().split())
    return BOUND_CANON.get(low, low)


def marker_counters(text: str, masked: Optional[str] = None) -> Dict[str, Counter]:
    masked = mask_literals(text) if masked is None else masked
    masked = BOUND_RE.sub(lambda m: " " * len(m.group(0)), masked)
    return {rule: Counter(
        MARKER_CANON.get(rule, {}).get(m.group(0).lower(), m.group(0).lower())
        for m in regex.finditer(masked)
    ) for rule, _, regex in MARKERS}


def bound_counter(masked: str) -> Counter:
    """Считает числовые границы. «Более удобно» без числа границей не считается."""
    out: Counter = Counter()
    for match in BOUND_RE.finditer(masked):
        tail = masked[match.end(): match.end() + 20]
        head = masked[max(0, match.start() - 15): match.start()]
        if not re.search(r"\d", tail + head):
            continue
        out[canon_bound(match.group(0))] += 1
    return out


def restriction_targets(text: str, masked: Optional[str] = None) -> List[Tuple[str, ...]]:
    masked = mask_literals(text) if masked is None else masked
    out = []
    for match in RESTRICTION_RE.finditer(masked):
        tail = re.split(r"[.!?;\n]", masked[match.end(): match.end() + 60], maxsplit=1)[0]
        tail = RESTRICTION_RE.split(tail)[0]
        words = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+(?:-[A-Za-zА-Яа-яЁё0-9]+)*", tail)[:2]
        target = tuple(word.lower().replace("ё", "е") for word in words)
        if target:
            out.append(target)
    return out


def format_counter(counter: Counter, limit: int = 4) -> str:
    if not counter:
        return "нет"
    items = list(counter.items())[:limit]
    return ", ".join("%s×%d" % (key, count) if count > 1 else str(key) for key, count in items)


def compare_texts(before: str, after: str, path: str) -> List[Finding]:
    """Сравнивает смысловые сигналы исходника и результата.

    Проверка рекомендательная: она сообщает о возможной потере, а не
    доказывает сохранение смысла.
    """
    if before == after:
        return []
    spans_before, spans_after = merged_spans(before), merged_spans(after)
    masked_before = mask_from_spans(before, spans_before)
    masked_after = mask_from_spans(after, spans_after)
    findings: List[Finding] = []

    def add(rule: str, message: str) -> None:
        findings.append(Finding(path, None, rule, "warning", "адаптация навыка", message))

    before_literals = literal_counter(before, spans_before)
    after_literals = literal_counter(after, spans_after)
    lost, added = before_literals - after_literals, after_literals - before_literals
    if lost or added:
        parts = []
        if lost:
            parts.append("пропало: " + ", ".join("«%s»" % shorten(key, 40) for key in list(lost)[:5]))
        if added:
            parts.append("добавилось: " + ", ".join("«%s»" % shorten(key, 40) for key in list(added)[:5]))
        add("STR101", "Состав технических литералов изменился (%s). Сверьте исходник и результат."
            % "; ".join(parts))

    before_numbers = number_counter(before, masked_before)
    after_numbers = number_counter(after, masked_after)
    if before_numbers != after_numbers:
        parts = []
        lost, added = before_numbers - after_numbers, after_numbers - before_numbers
        if lost:
            parts.append("пропало: " + ", ".join(list(lost)[:5]))
        if added:
            parts.append("добавилось: " + ", ".join(list(added)[:5]))
        add("STR102", "Состав чисел изменился (%s). Проверьте каждое число с его объектом."
            % "; ".join(parts))
    else:
        before_q = quantity_counter(before, masked_before)
        after_q = quantity_counter(after, masked_after)
        lost_q = before_q - after_q
        if lost_q:
            pairs = ["%s %s" % pair for pair in list(lost_q)[:5]]
            add("STR103", "Число осталось, а единица измерения изменилась: было %s. Сверьте величину."
                % ", ".join(pairs))

    before_markers = marker_counters(before, masked_before)
    after_markers = marker_counters(after, masked_after)
    for rule, label, _ in MARKERS:
        old_counter, new_counter = before_markers[rule], after_markers[rule]
        if old_counter == new_counter:
            continue
        parts = []
        if old_counter - new_counter:
            parts.append("пропало: " + format_counter(old_counter - new_counter))
        if new_counter - old_counter:
            parts.append("добавилось: " + format_counter(new_counter - old_counter))
        add(rule, "Маркеров %s: было %d, стало %d (%s). Сверьте смысл."
            % (label, sum(old_counter.values()), sum(new_counter.values()), "; ".join(parts)))

    before_bounds, after_bounds = bound_counter(masked_before), bound_counter(masked_after)
    if before_bounds != after_bounds:
        add("STR118", "Числовая граница изменилась: было %s, стало %s."
            % (format_counter(before_bounds), format_counter(after_bounds)))

    before_restrictions = Counter(restriction_targets(before, masked_before))
    after_restrictions = Counter(restriction_targets(after, masked_after))
    if (sum(before_restrictions.values()) == sum(after_restrictions.values())
            and before_restrictions != after_restrictions):
        examples = []
        lost_targets = list(before_restrictions - after_restrictions)
        added_targets = list(after_restrictions - before_restrictions)
        if lost_targets:
            examples.append("было «%s»" % " ".join(lost_targets[0]))
        if added_targets:
            examples.append("стало «%s»" % " ".join(added_targets[0]))
        add("STR120", "Ограничение «только» относится к другим словам: %s. Проверьте объект и условие."
            % ", ".join(examples))

    return findings


# --------------------------------------------------------------------------
# Обход файлов
# --------------------------------------------------------------------------


def iter_files(paths: Sequence[str], on_error=None) -> Iterable[str]:
    """Обходит пути. on_error получает OSError при недоступном каталоге."""
    for path in paths:
        if path == "-":
            yield path
            continue
        if os.path.isdir(path):
            for root, dirs, files in os.walk(path, onerror=on_error):
                dirs[:] = [d for d in dirs if d not in {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build"}]
                for name in sorted(files):
                    ext = os.path.splitext(name)[1].lower()
                    if ext not in TEXT_EXT and ext not in SOURCE_EXT:
                        continue
                    full = os.path.join(root, name)
                    try:
                        info = os.lstat(full)
                    except OSError as error:
                        if on_error:
                            on_error(error)
                        continue
                    # Только обычные файлы: FIFO, устройства и ссылки пропускаются.
                    if stat.S_ISREG(info.st_mode):
                        yield full
        else:
            yield path


MAX_FILE_BYTES = 10 * 1024 * 1024


def read_lines(path: str) -> List[str]:
    """Читает текст. Принимает только обычный файл не больше MAX_FILE_BYTES."""
    if path == "-":
        return sys.stdin.read(MAX_FILE_BYTES).splitlines()
    info = os.stat(path)
    if not stat.S_ISREG(info.st_mode):
        raise OSError(0, "не обычный файл", path)
    if info.st_size > MAX_FILE_BYTES:
        raise OSError(0, "файл больше %d МБ" % (MAX_FILE_BYTES // (1024 * 1024)), path)
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read(MAX_FILE_BYTES).splitlines()


DISABLE_FILE_RE = re.compile(r"utr-lint:\s*disable-file")
DISABLE_NEXT_RE = re.compile(r"utr-lint:\s*disable-next-line")
DISABLE_LINE_RE = re.compile(r"utr-lint:\s*disable\b(?!-)")


def prose_lines(lines: List[str]) -> Iterable[Tuple[int, str]]:
    """Строки вне блоков кода: пример в ограде не считается маркером."""
    in_fence = False
    for number, line in enumerate(lines, start=1):
        if FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            yield number, line


def suppressed_lines(lines: List[str]) -> Optional[set]:
    """Возвращает номера подавленных строк. None означает «пропустить файл»."""
    content = list(prose_lines(lines))
    if any(DISABLE_FILE_RE.search(line) for _, line in content):
        return None
    skip = set()
    for number, line in content:
        if DISABLE_NEXT_RE.search(line):
            skip.add(number + 1)
        elif DISABLE_LINE_RE.search(line):
            skip.add(number)
    return skip


def analyse(path: str, linter: Linter, only_comments: Optional[bool],
            before_text: Optional[str] = None) -> List[Finding]:
    lines = read_lines(path)
    skip = suppressed_lines(lines)
    if skip is None:
        return []
    ext = os.path.splitext(path)[1].lower() if path != "-" else ""
    use_comments = only_comments if only_comments is not None else (ext in SOURCE_EXT)
    if use_comments and ext in SOURCE_EXT:
        units = [(number, text, True) for number, text in extract_comments(lines, ext)]
        findings = linter.check_document(path, units, break_lines=True)
    else:
        findings = linter.check_document(path, prepare_markdown(lines))
    if before_text is not None:
        before_cmp, after_cmp = before_text, "\n".join(lines)
        if use_comments and ext in SOURCE_EXT:
            before_cmp = "\n".join(t for _, t in extract_comments(before_text.splitlines(), ext))
            after_cmp = "\n".join(t for _, t in extract_comments(lines, ext))
        findings.extend(compare_texts(before_cmp, after_cmp, path))
    return [f for f in findings if f.line is None or f.line not in skip]


# --------------------------------------------------------------------------
# Вывод
# --------------------------------------------------------------------------


def clause_note(clause: str) -> str:
    """Пункт ГОСТ или пометка адаптации навыка."""
    if clause and clause[:1].isdigit():
        return " (ГОСТ Р 58049-2017, пункт %s)" % clause
    return " (%s)" % clause


def report_text(findings: List[Finding], show_rules: bool) -> str:
    if not findings:
        return "Нарушений не найдено."
    lines = []
    for finding in findings:
        location = finding.path if finding.line is None else "%s:%d" % (finding.path, finding.line)
        lines.append(
            "%s: %s [%s] %s%s"
            % (location, finding.rule, SEVERITY_RU[finding.severity],
               finding.message, clause_note(finding.clause))
        )
        if finding.fragment and finding.fragment not in finding.message:
            lines.append("    → %s" % shorten(finding.fragment))
    counts = {"error": 0, "warning": 0, "info": 0}
    for finding in findings:
        counts[finding.severity] += 1
    lines.append("")
    lines.append("Итого: ошибок %d, предупреждений %d, подсказок %d."
                 % (counts["error"], counts["warning"], counts["info"]))
    if show_rules:
        lines.append("Правила: python3 utr_lint.py --list-rules")
    return "\n".join(lines)


def report_json(findings: List[Finding]) -> str:
    return json.dumps([f.as_dict() for f in findings], ensure_ascii=False, indent=2)


def list_rules() -> str:
    lines = ["Правила линтера УТР (ГОСТ Р 58049-2017):", ""]
    for rule, severity, clause, title in RULES:
        target = ("п. " + clause) if clause[:1].isdigit() else clause
        lines.append("%s  %-14s %-16s %s" % (rule, SEVERITY_RU[severity], target, title))
    return "\n".join(lines)


def run_hook(args) -> int:
    """Режим хука Claude Code (PostToolUse).

    Читает событие в JSON со стандартного ввода, проверяет записанный файл и
    возвращает нарушения модели через поле reason. Ход не прерывает.
    """
    try:
        payload = json.load(sys.stdin)
    except (ValueError, TypeError, RecursionError):
        return 0
    if not isinstance(payload, dict):
        return 0
    tool_input = payload.get("tool_input") or {}
    tool_response = payload.get("tool_response") or {}
    if not isinstance(tool_input, dict) or not isinstance(tool_response, dict):
        return 0
    path = tool_response.get("filePath") or tool_input.get("file_path")
    if not isinstance(path, str) or not os.path.isfile(path):
        return 0
    ext = os.path.splitext(path)[1].lower()
    if ext not in TEXT_EXT and ext not in SOURCE_EXT:
        return 0

    try:
        glossary = Glossary.load(args.lexicon) if args.lexicon else None
    except (OSError, ValueError):
        return 0  # хук не должен прерывать ход из-за конфигурации
    linter = Linter(mode="code" if ext in SOURCE_EXT else "docs",
                    max_words=args.max_words, max_sentences=args.max_sentences,
                    glossary=glossary)
    try:
        findings = dedupe(analyse(path, linter, args.only_comments))
    except OSError:
        return 0

    threshold = SEVERITY_ORDER[args.min_severity or "error"]
    findings = [f for f in findings if SEVERITY_ORDER[f.severity] >= threshold]
    if not findings:
        return 0

    lines = ["Русский текст в %s нарушает УТР (ГОСТ Р 58049—2017). Исправьте:" % path]
    for finding in findings[:20]:
        clause = ("пункт %s" % finding.clause) if finding.clause[:1].isdigit() else finding.clause
        lines.append("- строка %s, %s (%s): %s"
                     % (finding.line if finding.line is not None else "—",
                        finding.rule, clause, finding.message))
    if len(findings) > 20:
        lines.append("- ещё %d находок" % (len(findings) - 20))
    print(json.dumps({
        "decision": "block",
        "reason": "\n".join(lines),
        "systemMessage": "УТР: найдено нарушений — %d" % len(findings),
    }, ensure_ascii=False))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="utr_lint.py",
        description="Линтер упрощённого технического русского языка (ГОСТ Р 58049-2017, раздел 8.2).",
    )
    parser.add_argument("paths", nargs="*", help="файлы или каталоги; «-» читает стандартный ввод")
    parser.add_argument("--mode", choices=["docs", "code", "chat", "report"], default="docs",
                        help="режим проверки: docs (по умолчанию), code, chat, "
                             "report (описание MR, журнал изменений — краткое причастие разрешено)")
    parser.add_argument("--only-comments", dest="only_comments", action="store_true", default=None,
                        help="проверять только комментарии в исходных файлах")
    parser.add_argument("--full-text", dest="only_comments", action="store_false",
                        help="проверять файл целиком, даже если это исходный код")
    parser.add_argument("--max-words", type=int, default=20, help="предел слов в предложении (8.2.5.1)")
    parser.add_argument("--max-sentences", type=int, default=6, help="предел предложений в абзаце (8.2.6.2)")
    parser.add_argument("--lexicon", help="файл глоссария проекта в формате JSON (8.1.7)")
    parser.add_argument("--before", metavar="ФАЙЛ",
                        help="исходная версия: проверить, что смысл, числа и литералы не потеряны")
    parser.add_argument("--format", choices=["text", "json"], default="text", help="формат вывода")
    parser.add_argument("--fail-on", choices=["error", "warning", "info", "never"], default="error",
                        help="уровень, при котором код возврата равен 1 "
                             "(код 2 при ошибке чтения — независимо от этого флага)")
    parser.add_argument("--min-severity", choices=["error", "warning", "info"], default=None,
                        help="не показывать находки ниже уровня (по умолчанию info, в режиме --hook — error)")
    parser.add_argument("--hook", action="store_true",
                        help="режим хука Claude Code: читает событие PostToolUse со стандартного ввода")
    parser.add_argument("--list-rules", action="store_true", help="показать список правил и выйти")
    parser.add_argument("--version", action="version", version="utr_lint %s" % VERSION)
    args = parser.parse_args(argv)

    if args.list_rules:
        print(list_rules())
        return 0
    if args.hook and args.before:
        print("Параметры --hook и --before не сочетаются.", file=sys.stderr)
        return 2
    if args.hook:
        return run_hook(args)
    if not args.paths:
        parser.print_help()
        return 0

    before_text = None
    if args.before:
        if (len(args.paths) != 1 or args.paths[0] == "-" or args.before == "-"
                or os.path.isdir(args.paths[0])):
            print("Параметр --before требует ровно один файл: каталог и стандартный ввод "
                  "не поддерживаются.", file=sys.stderr)
            return 2
        try:
            before_text = "\n".join(read_lines(args.before))
        except OSError as error:
            print("Файл не прочитан: %s (%s)" % (args.before, error), file=sys.stderr)
            return 2

    try:
        glossary = Glossary.load(args.lexicon) if args.lexicon else None
    except (OSError, ValueError) as error:
        print("Глоссарий не прочитан: %s (%s)" % (args.lexicon, error), file=sys.stderr)
        return 2
    linter = Linter(mode=args.mode, max_words=args.max_words,
                    max_sentences=args.max_sentences, glossary=glossary)

    findings: List[Finding] = []
    read_error = False

    def note_walk_error(error: OSError) -> None:
        nonlocal read_error
        print("Каталог не прочитан: %s (%s)"
              % (getattr(error, "filename", "?"), error), file=sys.stderr)
        read_error = True

    for path in iter_files(args.paths, on_error=note_walk_error):
        try:
            findings.extend(analyse(path, linter, args.only_comments, before_text))
        except OSError as error:
            print("Файл не прочитан: %s (%s)" % (path, error), file=sys.stderr)
            read_error = True

    findings = dedupe(findings)
    threshold = SEVERITY_ORDER[args.min_severity or "info"]
    findings = [f for f in findings if SEVERITY_ORDER[f.severity] >= threshold]
    findings.sort(key=lambda f: (f.path, f.line or 0, -SEVERITY_ORDER[f.severity], f.rule))

    if args.format == "json":
        print(report_json(findings))
    else:
        print(report_text(findings, show_rules=bool(findings)))

    if read_error:
        return 2
    if args.fail_on == "never":
        return 0
    limit = SEVERITY_ORDER[args.fail_on]
    return 1 if any(SEVERITY_ORDER[f.severity] >= limit for f in findings) else 0


if __name__ == "__main__":
    sys.exit(main())
