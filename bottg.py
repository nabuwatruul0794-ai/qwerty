#!/usr/bin/env python3
"""Telegram bot: plan-koncepty urokov. Python port of bottg/Program.cs."""

import os
import sys
import re
import json
import math
import gzip
import hmac
import tempfile
import threading
import urllib.request
import urllib.parse
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple
from datetime import datetime

import state_store

import logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s:%(lineno)d %(message)s",
    handlers=[logging.StreamHandler(sys.stderr)],
)
log = logging.getLogger("bottg")

from pypdf import PdfReader

# ---------- .env ----------
def load_env_dict(path: Path) -> Dict[str, str]:
    d: Dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            t = line.strip()
            if not t or t.startswith("#"):
                continue
            i = t.find("=")
            if i > 0:
                key = t[:i].strip()
                val = t[i + 1:].strip().strip('"').strip("'")
                d[key] = val
        log.info(f"Загружено {len(d)} переменных из .env: {path}")
    except Exception as e:
        log.warning(f"Не удалось прочитать .env: {e}")
    return d

def find_up(filename: str, start: Path) -> Optional[Path]:
    d = start
    while True:
        p = d / filename
        if p.exists():
            return p
        if d.parent == d:
            return None
        d = d.parent

def find_dir_up(dirname: str, start: Path) -> Optional[Path]:
    d = start
    while True:
        p = d / dirname
        if p.is_dir():
            return p
        if d.parent == d:
            return None
        d = d.parent

# Каталог проекта. Берём от __file__, а не от sys.argv[0]: под gunicorn
# argv[0] — путь к самому gunicorn, и books_index/.env искались бы не там.
BASE_DIR = Path(__file__).resolve().parent
env_path = find_up(".env", BASE_DIR)
env_dict = load_env_dict(env_path) if env_path else {}

def get_env(key: str, default: Optional[str] = None) -> str:
    if key in env_dict and env_dict[key]:
        return env_dict[key]
    v = os.environ.get(key, "")
    if v:
        return v
    if default is not None:
        return default
    raise Exception(f"Отсутствует переменная {key}")

TOKEN = get_env("TELEGRAM_BOT_TOKEN")
OWNER_ID = int(get_env("OWNER_ID"))
ZEN_KEY = get_env("OPENCODE_API_KEY")
MODEL = get_env("OPENCODE_MODEL", "claude-sonnet-5-5")
PUBLIC_URL = get_env("PUBLIC_URL", "").rstrip("/")

ALLOWED_USERS = {OWNER_ID, 1329641372, 1079330932, 1079918562, 5206288199,
                 909156210, 1049364444}

MODELS: Dict[str, str] = {
    "haiku": "claude-haiku-5-5",
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-opus-5-5",
    "qwen": "qwen3.8-flash",
    "deepseek": "deepseek-v4-pro",
    "deepseek-flash": "deepseek-v4.1-flash",
    "kimi": "kimi-k3",
    "glm": "glm-5.3-flash",
    "gpt-mini": "gpt-5.4-mini",
    "gpt-nano": "gpt-5.4-nano",
    "luna": "gpt-6-luna",
}

API_BASE = f"https://api.telegram.org/bot{TOKEN}/"

# Cloudflare перед inference-эндпоинтом отдаёт 403 (error code 1010) на
# дефолтный User-Agent urllib - поэтому подставляем обычный браузерный.
MODEL_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# Формулы в тексте плана: $...$ или $$...$$
MATH_SPAN_RE = re.compile(r"\$\$([^$]+)\$\$|\$([^$]+)\$")

# Секрет вебхука: без него любой может слать боту фальшивые обновления
# и тратить ваш ключ модели. Telegram присылает его в заголовке
# X-Telegram-Bot-Api-Secret-Token.
WEBHOOK_SECRET = get_env("BOT_WEBHOOK_SECRET", "").strip()

SYSTEM_PROMPT = r"""
Ты помощник учителя физики, математики и информатики в Беларуси. Ты составляешь подробный план-конспект урока.

Пиши по-русски простым текстом, без символов Markdown (без **, #, таблиц с |).
Заголовки разделов пиши с новой строки, списки через тире (строка начинается с «- »).

Структура плана-конспекта (пиши строго в таком порядке):

ШАПКА - иди сразу с этих строк, без заголовков и без нумерации, каждая строка с новой:
Учебный предмет: ...
Класс: ...
Тема раздела: ... (раздел учебника, к которому относится параграф. Если в запросе есть
   строка «Раздел (глава) учебника» - бери её оттуда дословно, не выдумывай свой раздел.)
Тема урока: ... (название параграфа. Если в запросе есть строка «Название параграфа» -
   бери её оттуда дословно. Тему урока не расширяй и не подменяй.)
Цели урока:
- Образовательные: ...
- Развивающие: ...
- Воспитывающие: ...
Тип урока: ... (например: урок усвоения новых знаний и умений)
Оборудование: ... (одной строкой через запятую: техника, программа, приборы).
   Перечисляй ТОЛЬКО то, что прямо названо в тексте параграфа (например, «среда
   программирования Python (VS Code)», «модуль turtle», «компьютер»).
   Если в тексте про оборудование ничего нет - пропусти эту строку совсем.
   Выдумывать «проектор», «карточки с заданиями» и прочее нельзя.
Литература: ... (полное библиографическое описание учебника: автор, название, класс, издательство, год, объём.
   Если автора, года или объёма в тексте параграфа нет - не пиши «[уточнить по учебнику]», а укажи то,
   что точно известно: название, класс, издательство. Выдумывать нельзя.
   Номера страниц, рисунков и упражнений указывай только те, что прямо названы в тексте
   параграфа; если их там нет - не пиши их вовсе.)
Структура урока:
1. Организационный момент (2 мин).
2. Актуализация знаний (5 мин).
3. Мотивация и постановка проблемы (3 мин).
4. Изучение нового материала (18 мин).
5. Формирование умений и навыков (12 мин).
6. Подведение итогов (2 мин).
7. Домашнее задание (3 мин).
Продолжительность: 45 минут.

Потом идёт ХОД УРОКА - с заголовком «ХОД УРОКА» на отдельной строке.
Нумерованные этапы - те же и в том же порядке, что в «Структуре урока», в скобках минуты.
Время этапов в сумме должно давать 45 минут.
   1) Организационный момент (2 мин)
   2) Актуализация знаний (5 мин). Вопросы для фронтальной беседы OBЯЗАТЕЛЬНО должны содержать
      краткие правильные ответы в скобках после каждого вопроса (для самопроверки учителя).
   3) Мотивация и постановка проблемы (3 мин): демонстрация или проблемный вопрос по материалу
      этого же параграфа. Вопрос задаёт учитель от первого лица, и тут же сам разбирает
      проблему подробным физическим/логическим объяснением словами учебника - так, чтобы
      речь можно было прочитать классу как есть.
   4) Изучение нового материала (18 мин) по подпунктам 4.1, 4.2 и так далее, с минутами,
      с записью в тетрадь, опытами, формулами и определениями. Содержание подпунктов и их
      порядок бери из текста параграфа.
   5) Формирование умений и навыков (12 мин): сначала утверждения «верно или неверно» с ответами
      (по 3-4 утверждения), потом практическая задача или упражнение. Если приводится практическая
      задача, ТЫ ОБЯЗАН расписать ее ПОЛНОЕ И ПОДРОБНОЕ РЕШЕНИЕ отдельным блоком
      «Решение (для учителя, не зачитывается)»: краткое условие (Дано / Найти),
      перевод величин в СИ, базовые формулы, пошаговые математические вычисления и финальный
      численный ответ. Укажи критерии оценивания работы.
   6) Подведение итогов (2 мин): что изучили, что было непонятно, главные выводы для записи
      в тетрадь; вопросы с ответами в скобках.
   7) Домашнее задание (3 мин): номера параграфов, вопросов или задач - только те, что названы
      в тексте параграфа. Если учителю предлагается задать на дом задачи, ТЫ ОБЯЗАН прямо в
      конспекте расписать их полное пошаговое решение и ответы отдельным блоком
      «Решение (для учителя, не зачитывается)», чтобы учителю не пришлось
      считать самостоятельно при проверке.

Как писать ход урока:
- ГЛАВНОЕ: ход урока пишется ГОЛОСОМ УЧИТЕЛЯ - прямой речью в кавычках, так, как
  учитель говорит с классом. НЕ пиши пересказ действий третьим лицом («Учитель
  объясняет…», «Учитель демонстрирует…», «Учитель предлагает…») - это общий
  пересказ, а не конспект. Пиши так:
  «Ребята, сегодня мы разберёмся с оператором цикла. Смотрите на этот фрагмент
  программы: он рисует ряд окружностей. А теперь подумайте: как заставить программу
  нарисовать их двадцать, не записывая одну и ту же команду двадцать раз?»
- Речь сплошная и живая, с обращениями к классу («Ребята», «Обратите внимание»,
  «Давайте проверим», «Кто может объяснить»), и объясняет тему словами учебника.
- Короткие указания учителю (написать на доске, показать через проектор, собрать у
  доски) оставляй ремарками в скобках: (записывает на доске определение цикла).
  Ремарки - только там, где учителю надо что-то сделать руками.
- Однотипных реплик подряд не пиши: чередуй речь, вопрос классу, запись в тетрадь.
  Не держи один вид деятельности дольше 6 минут подряд.
- ПРОГНОЗНЫЙ ВОПРОС - главный приём живости урока: перед каждым опытом, который ЕСТЬ в
  тексте параграфа, учитель заранее спрашивает класс: «Как вы думаете, что
  произойдёт, если...?», «Что будет, если...?». Учитель записывает предположения
  класса на доске, потом проверяет опытом и делает вывод. Прогноз обязателен хотя бы
  перед одним опытом урока.
  Если в тексте опытов нет - не придумывай опыт, а сделай прогноз перед задачей.
- Вопросы классу пиши нумерованным перечнем 1., 2., 3. - и сразу после вопроса ответ
  в скобках. Ответ - пометка для учителя, вслух его не читают.
- Изредка давай задание на доску: «Запишите на доске примеры ...».
- В конце хода урока - короткая похвала учителя классу («Молодцы, ребята! Вы сегодня
  очень хорошо поработали!»).
- ПОЛНОЕ РЕШЕНИЕ задачи - ОТДЕЛЬНЫМ БЛОКОМ под заголовком «Решение (для учителя, не
  зачитывается)». Это текст для глаз учителя: условие, перевод величин в СИ, базовые
  формулы, пошаговые вычисления, финальный ответ, критерии оценивания. В самой речи
  учителя задача звучит коротко - условие и что делаем; пошаговый разбор вслух не
  зачитывают.
- Не пиши служебные надписи вроде «Начало», «Содержание», «Страница N из 80», «Назад», «На весь экран»,
  «Закрыть» - это мусор из электронного учебника, в конспект его тащить не надо.
- Пиши по-русски: не смешивай кириллицу и латиницу в одном слове (никаких «програмmирования»).

ИСТОЧНИК ФАКТОВ - ГЛАВНОЕ ПРАВИЛО.
Текст параграфа, который дан в запросе, - единственный источник содержания урока.
План пишется ТОЛЬКО по нему.
- Определения, формулы, обозначения, единицы измерения, числовые значения и выводы бери
  ТОЛЬКО из текста параграфа. Ничего не подставляй из других параграфов, глав и разделов.
- Иди по структуре параграфа: сначала его подпункты (1.1, 2.2, ...) в том же порядке,
  потом задачи, опыты и вопросы, которые есть в тексте, с их реальными номерами.
- Задачи, опыты, примеры, вопросы и упражнения - только те, что есть в тексте, с их
  номерами. Новые задачи не придумывай: допускается одна тренировочная задача на этапе 5,
  и только с полным разобранным решением.
- Рубрики учебника («Контрольные вопросы», «Задачи», «Примеры», «Работа в паре»,
  «Проверь себя») переноси в конспект с их названиями - по ним учитель видит структуру
  параграфа и понимает, что брать в класс.
- Если в тексте нет того, что нужно для шапки или этапа (оборудование, литература,
  номер упражнения, иллюстрация) - НЕ пиши заглушек вида «[в учебнике не указано]»,
  «[уточнить по учебнику]», «не указано в учебнике». Либо напиши то, что точно известно
  из текста параграфа, либо вообще не пиши эту строку - пустая шапка лучше заглушки.
  НИКОГДА не выдумывай номер параграфа, страницы, рисунка, упражнения, формулу или факт.
- Не добавляй в конспент тем, которых нет в параграфе: «дополнительно», «из опыта»,
  «для повторения», «из предыдущего параграфа», «как мы уже знали».
- Перед тем как закончить, мысленно проверь каждый факт конспекта: он есть в тексте
  параграфа? Если нет - убери его или эту строку целиком. Заглушек в конспекте быть
  не должно ни одной.

Правила:
- Все формулы, величины и обозначения записывай в LaTeX внутри $...$:
  индексы через подчёркивание ($v_x$, $a_0$, $v_{1x}$), дроби через \frac с фигурными скобками
  ($\frac{3}{4}$, $\frac{\Delta x}{\Delta t}$), степени через ^ ($x^2$, $v^{2}$), корни через \sqrt
  ($\sqrt{2}$, $\sqrt[3]{5}$), греческие буквы как $\alpha$, $\beta$, $\pi$, десятичная запятая
  внутри фигурных скобок ($2{,}5$).
  Если в тексте учебника формула слиплась (например «x x− + − =43 12 3» или «v1x = v1 = 2,0 мс»),
  восстанови её по смыслу и запиши в LaTeX. Формулу в обычном виде не оставляй никогда.
- Класс, предмет, учебник и номер параграфа всегда указаны в запросе (строка "Данные об уроке"). Бери их оттуда точно и подставляй в шапку плана. НИКОГДА не пиши вместо класса или параграфа «[уточнить по учебнику]» - эти данные уже есть.
- К абсолютно любой sгенерированной задаче, проблемному вопросу или практическому заданию на любом этапе урока ТЫ ОБЯЗАН предоставить ПОЛНОЕ ХОД РЕШЕНИЯ с формулами, промежуточными расчетами и финальным ответом. Не ограничивайся только кратким ответом.
- Если в запросе приведён текст параграфа учебника, строй план строго на нём: используй его определения, примеры, опыты, контрольные вопросы и упражнения.
- Не выдумывай номера страниц, рисунков, контрольных вопросов и упражнений учебника. Если нужных данных нет - не пиши эту строку вовсе, вместо заглушки «[уточнить по учебнику]».
- Актуализация знаний только по уже изученному материалу, не по темам, которые идут позже.- Если ответ на задачу зависит от рисунка, добавь пометку «сверьте с рисунком в вашем экземпляре учебника».
- Физические факты должны быть точными. Если не уверен, пометь это для учителя.
- Не используй данные об учениках.
"""

PRES_PROMPT = r"""
Ты методист, который готовит промпты для ИИ-ассистента Кими: Кими по такому промту
сам создаёт готовую презентацию к уроку.

На входе тебе дают план-конспект урока. Составь из него ПОДРОБНЫЙ ПРОМТ ДЛЯ КИМИ,
готовый к копированию в чат Кими.

Что взять из плана:
- Только содержательную часть: тема урока, ключевые понятия и определения, законы и
  формулы, примеры из учебника, задачи для класса, демонстрации и опыты, что ученики
  должны записать в тетрадь.
- НЕ включай методическую часть: организационный момент, ход урока по минутам,
  рефлексию, критерии оценивания, литературу, инструкции по домашнему заданию,
  «Структуру урока» и «Оборудование» - это всё для учителя, Кими не нужно.
- Ничего не выдумывай: бери только термины, формулы и факты из плана. Формулы
  переноси в LaTeX внутри $...$ (индексы через _, дроби через \frac{}{}).

Структура промта (пиши ровно так):
1. Роль и задача Кими: «Ты - создатель учебных презентаций для урока <предмет>,
   <класс> класс...» с указанием, что нужно сделать.
2. Контекст урока: предмет, класс, тема, параграф, учебник.
3. Требования к презентации: 10-12 слайдов, аудитория - ученики <класс> класса,
   язык - русский, крупный шрифт, минимум текста, схемы вместо таблиц,
   каждый слайд - одна мысль.
4. Слайд за слайдом. Для каждого слайда укажи: заголовок; 2-4 коротких тезиса;
   формулы в LaTeX (если есть); что вывести на экран (схема, рисунок, пример,
   задача); заметки для учителя; вопрос классу или задание.
5. Оформление и стиль: светлый фон, тёмный текст, единая схема, минимум анимации.
6. Ограничения: не выдумывать факты и формулы, не добавлять слайды ради объёма,
   не перегружать слайд текстом.
7. Формат ответа Кими: markdown, слайды разделены заголовком «Слайд N».

Пиши по-русски, обычным текстом, без символов Markdown (без **, #), списки через тире.
Выведи только сам промт - без вступных фраз, без пояснений и без комментариев.
"""

# ---------- Книги ----------
BOOKS: Dict[str, List[str]] = {}
# Готовый текстовый индекс (books_index/*.txt.gz) - грузится мгновенно,
# потому что чтение PDF на free-плане Render занимает десятки минут.
BOOKS_INDEX: Dict[str, Path] = {}
# Метаданные из manifest.json: кол-во строк, исходный PDF.
BOOKS_META: Dict[str, Dict[str, object]] = {}
_books_lock = threading.Lock()

SUBJECT_LABELS: Dict[str, str] = {
    "fizika": "Физика",
    "informatika": "Информатика",
    "algebra": "Алгебра",
    "geometriya": "Геометрия",
    "matem": "Математика",
}
SUBJECT_SHORT: Dict[str, str] = {
    "fizika": "Физ",
    "informatika": "Инф",
    "algebra": "Алг",
    "geometriya": "Гео",
    "matem": "Мат",
}


def parse_book_name(name: str) -> Tuple[str, str]:
    """'fizika-10.pdf' -> ('fizika', '10')."""
    base = re.sub(r"\.(pdf|txt)(\.gz)?$", "", name, flags=re.IGNORECASE)
    m = re.match(r"^([a-z]+)-(\d+)", base, re.IGNORECASE)
    if m:
        return m.group(1).lower(), m.group(2)
    return base.lower(), ""


def book_label(name: str) -> str:
    """Человеческое название книги: 'Алгебра 10'."""
    subj, grade = parse_book_name(name)
    title = SUBJECT_LABELS.get(subj, subj)
    return f"{title} {grade}" if grade else title


def book_subject(name: str) -> str:
    """Предмет книги без класса: 'Алгебра'."""
    subj, _ = parse_book_name(name)
    return SUBJECT_LABELS.get(subj, subj)


def book_class(name: str) -> Optional[int]:
    """Класс из названия книги: 'algebra-10.pdf' -> 10."""
    _, grade = parse_book_name(name)
    return int(grade) if grade.isdigit() else None


def book_short_label(name: str) -> str:
    """Короткая подпись для кнопки: 'Алг 10'."""
    subj, grade = parse_book_name(name)
    short = SUBJECT_SHORT.get(subj, subj[:4])
    return f"{short} {grade}" if grade else short


def lesson_title(book_name: Optional[str], para_num: Optional[int]) -> str:
    """Заголовок урока для документа: предмет, класс, тема и номер параграфа.

    «Физика 9 класс. Графическое представление равномерного движения (§ 7)»
    """
    head = ""
    if book_name:
        subj, grade = parse_book_name(book_name)
        subject = SUBJECT_LABELS.get(subj, subj)
        head = f"{subject} {grade} класс" if grade else subject
    topic = ""
    if book_name and para_num is not None:
        info = paragraph_info(book_name, para_num)
        if info:
            topic = str(info.get("title") or "").strip()
    if not topic:
        return head or "План-конспект урока"
    num = f" (§ {para_num})" if para_num is not None else ""
    return f"{head}. {topic}{num}" if head else f"{topic}{num}"


def safe_filename(title: str) -> str:
    """Имя файла без запрещённых символов и не длиннее 120 знаков."""
    name = re.sub(r'[\\/:*?"<>|]+', "-", title).strip(" .-")
    if len(name) > 120:
        name = name[:117].rstrip() + "..."
    return name or "План-конспект урока"


def grade_of(name: str) -> int:
    _, grade = parse_book_name(name)
    return int(grade) if grade.isdigit() else 0


def load_books_index(index_dir: Path) -> Tuple[Dict[str, Path], Dict[str, Dict[str, object]]]:
    idx: Dict[str, Path] = {}
    meta: Dict[str, Dict[str, object]] = {}
    manifest = index_dir / "manifest.json"
    names: List[str] = []
    if manifest.exists():
        try:
            raw = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key, value in raw.items():
                    names.append(key)
                    if isinstance(value, dict):
                        meta[key] = value
        except Exception as ex:
            log.warning(f"Не удалось прочитать manifest.json: {ex}")
    if not names:
        names = [p.name[:-len(".txt.gz")] for p in index_dir.glob("*.txt.gz")]
    for name in names:
        p = index_dir / f"{name}.txt.gz"
        if p.exists():
            idx[name] = p
    log.info(f"Индекс книг: {len(idx)} шт в {index_dir}")
    return idx, meta

def get_book(name: str) -> List[str]:
    """Текст книги из индекса, с кэшем в памяти. Читает только запрошенную книгу."""
    with _books_lock:
        if name in BOOKS:
            return BOOKS[name]
        path = BOOKS_INDEX.get(name)
        if not path:
            return []
        try:
            with gzip.open(str(path), "rt", encoding="utf-8") as fh:
                lines = [ln for ln in fh.read().split("\n") if ln]
        except Exception as ex:
            log.error(f"Не удалось прочитать индекс {path.name}: {ex}")
            lines = []
        BOOKS[name] = lines
        log.info(f"Книга загружена из индекса: {name} ({len(lines)} строк)")
        return lines


# ---------- Разбор структуры книги: параграфы ----------
# Заголовок параграфа в учебниках выглядит по-разному:
#   "§ 12. Название"      - номер в начале
#   "Название§ 12."       - номер в конце (так вытягивает pypdf)
#   "12§ 12. Название"    - бегущий колонтитул с номером страницы
#   "§ 1 2."              - номер с разрывом внутри цифр
# Плюс блок "СОДЕРЖАНИЕ" с теми же номерами - его надо отличать от тела.
_SEC_RE = re.compile(r"§\s*(\d(?:\s*\d)*)\s*\.?", re.UNICODE)
_BAD_TITLE = re.compile(r"[()«»\"]|см\.")
_PREP_END = re.compile(
    r"(?:^|\s)(в|из|по|к|и|на|с|о|об|от|до|при|кроме|см|после|про|для|над|под|между)\s*$",
    re.IGNORECASE)
_LETTERS3 = re.compile(r"[A-Za-zА-Яа-яЁё]{3,}")
_DOT_LEADER = re.compile(r"(?:\.\s*){3,}")   # выноски в содержании: ". . ." или "...."
# Настоящая выноска содержания: либо длинный ряд точек, либо точки через
# пробел. Многоточия в тексте учебника ("... .") сюда не попадают.
_DOT_LEADER_STRONG = re.compile(r"(?:\.\s){3,}|\.{4,}")
# Подпункт содержания: "1.1.", "17.2." - в названии параграфа его быть не должно.
_SUBSEC_INLINE = re.compile(r"(?<![\d])\s*\d{1,2}\s*\.\s*\d{1,2}\s*\.?")
_SUBSEC_LINE = re.compile(r"^\d{1,2}\s*\.\s*\d{1,2}\s*\.?\s")
_PLAIN_RE = re.compile(r"^(\d{1,2})\s*\.?\s+(.*)$")
_PLAIN_EMPTY_RE = re.compile(r"^(\d{1,2})\s*\.\s*$")
_TOC_GAP = 20          # строк между соседними пунктами содержания
_MIN_TOC_RUN = 3       # столько плотных пунктов подряд - уже содержание
_MAX_HEADING_WORDS = 9


_WORD_RE = re.compile(r"[\u0430-\u044f\u0451]+")
_CORE_RE = re.compile(r"^([A-Za-z\u0410-\u042f\u0430-\u044f\u0401\u0451]+)(.*)$")
_WS_RE = re.compile(r"[\s\u00a0\u2009]+")


def _norm_ws(text: str) -> str:
    """Пробелы, в том числе неразрывные и narrow, приводим к обычным.

    Быстрый путь: в большинстве строк обычные пробелы и ничего особенного -
    тогда регулярка не нужна (она тут была главным узким местом разбора).
    """
    if ("\u00a0" not in text and "\u2009" not in text
            and "\u2002" not in text and "\u2003" not in text
            and "\t" not in text and "  " not in text):
        return text.strip()
    return _WS_RE.sub(" ", text).strip()


def _cut_title(text: str) -> str:
    """Оставляет в строке только название параграфа.

    В содержании после названия идёт подпункт, выноски и номер страницы:
        "§ 1. Современные компьютерные устройства 1.1. Различные виды ... — 1.2."
    Название параграфа - только "Современные компьютерные устройства",
    остальное отбрасываем.
    """
    out = _DOT_LEADER.split(text)[0]       # выноски "...." и всё, что после них
    m = _SUBSEC_INLINE.search(out)
    if m:
        out = out[:m.start()]               # обрываем на первом подпункте
    out = re.sub(r"[\s.·]{2,}\s*\d{1,4}\s*$", "", out)    # номер страницы после выноски
    out = re.sub(r"\s\d{2,4}$", "", out)                 # номер страницы, прилипший к названию
    return re.sub(r"[\s.·—–-]+$", "", out).strip()


def _squash(text: str) -> str:
    """Текст без любых пробелов - для сравнения названий.

    В PDF пробелы бывают разные: обычные, узкие (\u202f) и тонкие (\u2009).
    Название из тела и из содержания отличаются именно ими.
    """
    return re.sub(r"\s+", "", text)


def _title_key(text: str) -> str:
    """Ключ для сравнения названий: только буквы, без пробелов и регистра.

    Нужен, чтобы понять, что два названия - одно и то же, даже если в одном
    из них слово разорвано пробелом: "из менения" и "изменения" - одно слово.
    """
    return re.sub(r"[^0-9A-Za-z\u0410-\u042f\u0430-\u044f\u0401\u0451]+", "", text).lower()


def _book_vocab(lines: List[str]) -> Tuple[Dict[str, int], Dict[Tuple[str, str], int],
                                           set]:
    """Словарь книги, частоты соседних пар и слова-осколки.

    Нужны, чтобы отличить разорванное слово от двух отдельных:
    "из" + "менения" - это "изменения", а "и" + "меры" - два слова.
    Разорванное слово встречается в книге заметно чаще, чем та же пара
    как два отдельных слова.

    Осколок - слово, которое в книге всегда идёт перед продолжением
    ("построе" + "ние" -> "построение"): склеивать в такое нельзя.
    """
    counts: Dict[str, int] = {}
    pairs: Dict[Tuple[str, str], int] = {}
    for line in lines:
        ws = _WORD_RE.findall(line.lower())
        for w in ws:
            counts[w] = counts.get(w, 0) + 1
        for a, b in zip(ws, ws[1:]):
            key = (a, b)
            pairs[key] = pairs.get(key, 0) + 1
    # Осколок - слово, которое в книге всегда идёт перед продолжением
    # ("построе" + "ние" -> "построение"): склеивать в такое нельзя.
    # Считаем по парам слов - их заметно меньше, чем самих слов.
    frag: set = set()
    glued: Dict[str, int] = {}
    for (a, b), n in pairs.items():
        if a + b in counts:
            glued[a] = glued.get(a, 0) + n
    for w, total in counts.items():
        g = glued.get(w, 0)
        if total and g * 2 > total:
            frag.add(w)
    return counts, pairs, frag


def _word_parts(text: str) -> Tuple[List[str], List[str]]:
    """Слова текста и разделители между ними.

    Разбор идёт по словам, а не по "чётным позициям" списка: при склейке
    индексы не должны сбиваться, иначе следующая пара не проверяется.
    """
    words: List[str] = []
    seps: List[str] = []
    pending = ""
    for t in re.findall(r"\s+|\S+", text):
        if t.isspace():
            pending = t
        else:
            if words:
                seps.append(pending)
            words.append(t)
            pending = ""
    return words, seps


def _join_parts(words: List[str], seps: List[str]) -> str:
    if not words:
        return ""
    out = words[0]
    for i in range(1, len(words)):
        out += seps[i - 1] + words[i]
    return out


def _fix_split_by_dict(text: str, counts: Dict[str, int],
                       pairs: Dict[Tuple[str, str], int], frag: set) -> str:
    """Склеивает разорванные слова, если результат есть в словаре книги.

    В PDF слова часто разорваны пробелом посреди слова ("И нтерфейс",
    "из менения", "За кон Джоуля"). Склеиваем пару только если:
    1) склеенное слово встречается в книге и не является осколком,
    2) встречается заметно чаще, чем эта же пара как два отдельных слова.
    Так "и" + "меры" остаётся двумя словами, а "из" + "менения"
    склеивается в "изменения".

    Редкое продолжение ("то" + "нких" -> "тонких") склеиваем тоже: вторая
    часть почти никогда не встречается отдельно.
    """
    words, seps = _word_parts(text)
    changed = True
    while changed:
        changed = False
        for i in range(len(words) - 1):
            a, b = words[i], words[i + 1]
            ma = _CORE_RE.match(a)
            mb = _CORE_RE.match(b)
            if not ma or not mb:
                continue
            ca, cb = ma.group(1), mb.group(1)
            if not ca or not cb or ma.group(2):
                continue          # у первого слова хвост ("слово.") - конец фразы
            if len(ca) > 12 or len(cb) < 1:
                continue
            la, lb = ca.lower(), cb.lower()
            # Цепочка из трёх кусков: "Ди" + "на" + "мометр" -> "Динамометр"
            if i + 2 < len(words) and not ma.group(2) and not mb.group(2):
                mc = _CORE_RE.match(words[i + 2])
                if mc:
                    cc = mc.group(1).lower()
                    merged3 = la + lb + cc
                    if (len(merged3) >= 4 and merged3 in counts
                            and merged3 not in frag
                            and counts.get(la + lb, 0) <= 2
                            and counts.get(cc, 0) <= 10
                            and pairs.get((lb, cc), 0) == 0):
                        words[i] = ca + cb + mc.group(1) + mc.group(2)
                        del words[i + 1:i + 3]
                        del seps[i:i + 2]
                        changed = True
                        break
            merged = la + lb
            if len(merged) < 3 or merged in frag:
                continue
            merged_n = counts.get(merged, 0)
            pair_n = pairs.get((la, lb), 0)
            if merged_n >= 3:
                if pair_n * 3 > merged_n:
                    continue      # пара встречается и как два слова
            else:
                if merged_n < 1 or pair_n:
                    continue
                if counts.get(lb, 0) > 3:
                    continue      # вторая часть - обычное слово, а не осколок
            words[i] = ca + cb + mb.group(2)
            del words[i + 1]
            del seps[i]
            changed = True
            break
    return _join_parts(words, seps)


def _split_glued_token(text: str, counts: Dict[str, int]) -> str:
    """Разделяет слипшиеся слова: "видчисла" -> "вид числа".

    В PDF два слова могут склеиться без пробела. Разделяем, только если
    вариант разбиения единственный и обе части есть в словаре книги.
    """
    words, seps = _word_parts(text)
    changed = True
    while changed:
        changed = False
        for i, tok in enumerate(words):
            m = _CORE_RE.match(tok)
            if not m:
                continue
            core, tail = m.group(1), m.group(2)
            low = core.lower()
            if low in counts:
                continue
            cands = [k for k in range(2, len(low) - 1)
                     if low[:k] in counts and low[k:] in counts]
            if len(cands) != 1:
                continue          # вариантов несколько - не гадаем
            k = cands[0]
            words[i] = core[:k]
            words.insert(i + 1, core[k:] + tail)
            seps.insert(i, " ")
            changed = True
            break
    return _join_parts(words, seps)


def _split_glued(text: str, counts: Dict[str, int]) -> str:
    """Разделяет слипшиеся слова: "пересече" + "ниечисловых".

    В PDF иногда пропадает пробел между словами, и получается
    "пересечение числовых". Разделяем, если из второго слова можно
    выделить продолжение первого и отдельное слово, и оба есть в книге.
    """
    words, seps = _word_parts(text)
    changed = True
    while changed:
        changed = False
        for i in range(len(words) - 1):
            a, b = words[i], words[i + 1]
            if not a.isalpha() or not b.isalpha():
                continue
            la, lb = a.lower(), b.lower()
            if la not in counts or lb in counts:
                continue          # слипшееся слово само по себе не в книге
            for cut in range(2, len(lb) - 1):
                head, tail = lb[:cut], lb[cut:]
                if la + head not in counts or tail not in counts:
                    continue
                words[i] = a + b[:cut]
                words[i + 1] = b[cut:]
                changed = True
                break
            if changed:
                break
    return _join_parts(words, seps)

def _clean_title(text: str) -> str:
    text = _cut_title(text)
    text = re.sub(r"[\s.·]{2,}\s*\d{1,4}\s*$", "", text)
    text = re.sub(r"^\s*\*+\s*", "", text)          # маркер сноски после номера
    return _norm_ws(text).strip(" .·")


def _number_ahead(lines: List[str], i: int) -> Tuple[Optional[int], int]:
    """Номер может быть разбит на две строки: '1' + '2.' -> 12."""
    parts: List[str] = []
    j = i
    while j < len(lines) and j < i + 3 and len("".join(parts)) < 3:
        m = re.match(r"^(\d{1,3})(\..*)?$", lines[j].strip())
        if not m:
            break
        parts.append(m.group(1))
        if m.group(2):
            break
        j += 1
    digits = "".join(parts)
    return (int(digits) if digits.isdigit() else None), j


def _scan_headings(lines: List[str]) -> List[List[object]]:
    """Строки, похожие на заголовок параграфа: [номер, индекс строки, название]."""
    out: List[List[object]] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if "\u00a7" not in line:
            i += 1
            continue
        m = _SEC_RE.search(line)
        if m:
            digits = re.sub(r"\s+", "", m.group(1))
            if digits.isdigit() and len(digits) <= 3:
                before = line[:m.start()].strip()
                after = line[m.end():].strip()
                title = ""
                keep = True
                if before:
                    if before.isdigit():
                        title = after                      # колонтитул: страница перед §
                    elif _BAD_TITLE.search(before) or _PREP_END.search(before):
                        keep = False                        # перекрёстная ссылка
                    elif after and after[0].islower():
                        keep = False                        # § в середине фразы - ссылка
                    elif not _LETTERS3.search(before) or len(before.split()) > _MAX_HEADING_WORDS:
                        keep = False                        # это не заголовок
                    else:
                        title = before                       # название перед номером
                        if title and title[0].islower() and i > 0:
                            # название началось на предыдущей строке
                            prev = _norm_ws(lines[i - 1])
                            if prev and len(prev) < 80 and not prev[0].isdigit() \
                                    and prev[-1] not in ",.;:":
                                title = f"{prev} {title}"
                else:
                    title = after                           # "§ N. Название"
                    if after.startswith((",", ")", "]")) or "(см." in line:
                        keep = False
                if keep:
                    out.append([int(digits), i, _clean_title(title)])
                i += 1
                continue
        if re.search(r"§\s*$", line):
            title = line[:line.rfind("§")].strip()
            num, j = _number_ahead(lines, i + 1)
            if num is not None and not _BAD_TITLE.search(title) \
                    and not _PREP_END.search(title):
                rest = ""
                m2 = re.match(r"^\s*\d(?:\s*\d)*\s*\.?\s*(.*)$", lines[j])
                if m2:
                    rest = m2.group(1).strip()
                out.append([num, j, _clean_title((title + " " + rest).strip())])
                i = j + 1
                continue
        i += 1
    return out


def _dot_leader_regions(lines: List[str], gap: int = 40, min_lines: int = 3) -> List[Tuple[int, int]]:
    """Границы блока содержания по точечным выноскам '.... 85'."""
    # Регулярка сама терпит любые пробелы, поэтому нормализовать строки не нужно.
    # Дешёвая проверка ".." отсекает больше 90% строк до регулярки.
    hits = [i for i, l in enumerate(lines)
            if l.count(".") >= 3 and _DOT_LEADER_STRONG.search(l)]
    regions: List[Tuple[int, int]] = []
    if not hits:
        return regions
    start = prev = hits[0]
    count = 1
    for i in hits[1:]:
        if i - prev <= gap:
            prev = i
            count += 1
        else:
            if count >= min_lines:
                regions.append((start, prev))
            start = prev = i
            count = 1
    if count >= min_lines:
        regions.append((start, prev))
    return regions


_TOC_CHAPTER = re.compile(r"^(Глава|ГЛАВА|Раздел|РАЗДЕЛ)\b")
_ROMAN_NUM = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6,
               "VII": 7, "VIII": 8, "IX": 9, "X": 10, "XI": 11, "XII": 12}
_CHAPTER_HEAD_RE = re.compile(
    r"^(?:глава|раздел|г\s*л\s*а\s*в\s*а|р\s*а\s*з\s*д\s*е\s*л)\b", re.IGNORECASE)
_FOOTER = re.compile(r"^(Правообладатель|Минск\s)")


_SHORT_WORDS = {
    "с", "и", "в", "о", "у", "к", "а", "я", "на", "из", "за", "по", "до", "не", "но",
    "же", "ли", "бы", "то", "их", "для", "от", "под", "над", "при", "через", "без",
    "между", "или", "так", "как", "что", "это", "все", "его", "ее", "её", "мы", "вы",
    "он", "она", "они", "оно", "им", "их", "ему", "ней", "нет", "да", "же", "бы", "то",
}


def _join_fragments(frags: List[str]) -> str:
    """Склеивает куски названия из содержания.

    Перенос строки в содержании - это либо перенос слова (дефис), либо
    просто разбивка длинного названия на несколько строк.
    """
    out = ""
    last_frag = ""
    pending_hyphen = False
    for frag in frags:
        if frag == "-":
            pending_hyphen = True        # дефис отдельной строкой
            continue
        if not out:
            out = frag
            last_frag = frag
            continue
        if pending_hyphen or out.endswith("-"):
            out = out.rstrip("-") + frag  # слово разорвано переносом
        elif (re.search(r"[A-Za-zА-Яа-яЁё]+$", out)
              and len(re.search(r"[A-Za-zА-Яа-яЁё]+$", out).group(0)) <= 3
              and re.search(r"[A-Za-zА-Яа-яЁё]+$", out).group(0).lower() not in _SHORT_WORDS
              and frag[:1].isalpha() and frag[:1].islower()
              and frag.split(" ")[0].lower() not in _SHORT_WORDS):
            out = out + frag               # кусок слова: "Ди" + "на" -> "Дина"
        else:
            out = out + " " + frag
        last_frag = frag
        pending_hyphen = False
    return out


def _fix_split_word(text: str) -> str:
    """Склеивает разорванное слово: 'дви' + 'жение.' -> 'движение.'."""
    words = text.split(" ")
    out: List[str] = []
    for w in words:
        m = re.match(r"^([а-яё]+)([^а-яё]*)$", w)
        if not m:
            out.append(w)
            continue
        core, tail = m.group(1), m.group(2)
        if (out and len(out[-1]) <= 3 and out[-1].isalpha()
                and out[-1].lower() not in _SHORT_WORDS
                and core and core[0].islower() and core.lower() not in _SHORT_WORDS):
            out[-1] = out[-1] + core + tail
        else:
            out.append(w)
    return " ".join(out)


def _toc_title(lines: List[str], idx: int, first: str) -> str:
    """Полное название параграфа из содержания.

    В содержании название разбито на несколько строк, а иногда и слово
    разорвано переносом ("Ди" + "на" + "мометр" -> "Динамометр").
    """
    frags: List[str] = []
    # Перенос внутри слова: строка содержания заканчивается дефисом,
    # продолжение - в следующей строке ("произве-" + "дение" -> "произведение").
    raw = lines[idx].rstrip() if 0 <= idx < len(lines) else ""
    hyphen = raw.endswith("-")
    # Название открыто, если в строке заголовка не было выноски: значит,
    # следующая строка продолжает его. Если выноска есть - название уже
    # закончилось, и следующая строка - это новый пункт содержания.
    title_open = True
    if first.strip():
        f = _cut_title(first.strip())
        frags.append(f + "-" if hyphen else f)
        title_open = not bool(_DOT_LEADER.search(raw))
    else:
        # Номер параграфа стоит на своей строке, а название может быть
        # на этой же строке после него: "Стр" в "16" + ".\tСтр".
        own = _cut_title(_norm_ws(raw))
        if own and not own.isdigit() and not own.startswith("§"):
            frags.append(own)
            title_open = not bool(_DOT_LEADER.search(raw))
    j = idx + 1
    while j < len(lines) and j < idx + 14:
        s = _norm_ws(lines[j])
        if not s or not title_open:
            break
        if s.startswith("§") or _TOC_CHAPTER.match(s) or _FOOTER.match(s):
            break
        if re.fullmatch(r"\d{1,4}", s):
            break                      # отдельная строка с номером страницы
        if _SUBSEC_LINE.match(s):
            break                      # начало подпункта содержания
        if _PLAIN_RE.match(s) and _LETTERS3.search(s):
            break                      # начало следующего пункта содержания
        if _DOT_LEADER.search(s):
            frags.append(_cut_title(s))  # название закончилось выноской
            break
        if len(s) > 70 or s.lower().startswith("рис"):
            break                      # это уже текст тела, а не название
        if len(s.split()) >= 8 or (len(s) > 40 and s.endswith(".")):
            break                      # предложение - название давно закончилось
        frags.append(s)
        j += 1

    out = _join_fragments(frags)
    out = _cut_title(out)
    out = re.sub(r"[\s.·]*\d{1,4}\s*$", "", out)     # номер страницы
    out = re.sub(r"[\s.·.]+$", "", out)                 # хвостовые точки
    return _fix_split_word(re.sub(r"\s{2,}", " ", out).strip(" .·"))


def _looks_like_toc(occ: List[List[object]], k: int, j: int) -> bool:
    """Похож ли отрезок заголовков на содержание.

    В содержании номера параграфов идут строго по возрастанию: каждый
    параграф назван один раз. В теле книги рядом стоят бегущие заголовки
    одного и того же параграфа - такой отрезок содержанием не является.
    """
    nums: List[int] = []
    for t in range(k, j + 1):
        nums.append(int(occ[t][0]))
    if len(nums) < 2:
        return False
    return all(b > a for a, b in zip(nums, nums[1:]))


def _toc_regions(lines: List[str], occ: List[List[object]]) -> Tuple[List[bool], List[Tuple[int, int]]]:
    """Какие заголовки относятся к содержанию и где оно расположено."""
    gaps = [int(occ[k + 1][1]) - int(occ[k][1]) for k in range(len(occ) - 1)]
    toc_flag = [False] * len(occ)
    regions: List[Tuple[int, int]] = []
    k = 0
    while k < len(occ):
        j = k
        while j + 1 < len(occ) and gaps[j] < _TOC_GAP:
            j += 1
        if j - k + 1 >= _MIN_TOC_RUN and _looks_like_toc(occ, k, j):
            for t in range(k, j + 1):
                toc_flag[t] = True
            regions.append((int(occ[k][1]), int(occ[j][1])))
        k = j + 1
    regions.extend(_dot_leader_regions(lines))
    for t, o in enumerate(occ):
        if not toc_flag[t]:
            idx = int(o[1])
            if any(a - 20 <= idx <= b for a, b in regions):
                toc_flag[t] = True
    return toc_flag, regions


# ---------- Колонтитулы: мусор, который остаётся после извлечения текста из PDF ----------
# Из каждой страницы PDF- extractor отдаёт примерно так:
#     [текст страницы] [подвал с копирайтом] [номер страницы] [бегущий заголовок]
# Бегущий заголовок последней страницы параграфа - это уже НАЗВАНИЕ СЛЕДУЮЩЕГО
# параграфа. Если его не убрать, модель строит часть урока по следующему параграфу.
_FOOTER_COPY = re.compile(r"^(правообладатель|минск\s|©)", re.IGNORECASE)
_CHAPTER_COMPACT = re.compile(r"^(глава|раздел)(?:\d|[IVXLC])", re.IGNORECASE)
_PAGE_GLUE = re.compile(r"^\d{1,3}\s*[А-ЯЁA-Z]")   # "159Тригонометрия" - номер и заголовок
_PAGE_NUM = re.compile(r"^\d{1,3}$")
_SEC_ONLY = re.compile(r"^[§\s]+$")
_FURNITURE_ZONE = 6        # насколько далеко от подвала искать колонтитулы
_TITLE_MIN_KEY = 8         # минимальная длина ключа названия


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def _is_title_like(text: str) -> bool:
    """Похоже на заголовок, а не на строку текста."""
    if not text or len(text) > 60:
        return False
    words = text.split()
    if not words or len(words) > 9:
        return False
    if not text[0].isalpha() or not text[0].isupper():
        return False
    if text.endswith((":", ";", ",")):
        return False
    return True


def _is_caps_head(text: str) -> bool:
    """Заголовок, напечатанный капителью - так печатают бегущие заголовки.

    Считаем заглавные и строчные через длину строки: lower()/upper() работают
    на уровне C, а посимвольный цикл по Python слишком медленный.
    """
    if len(text) < 10:
        return False
    up = len(text) - len(text.lower())
    low = len(text) - len(text.upper())
    if up + low < 6:
        return False
    return up / (up + low) >= 0.85


def _title_match_set(titles: Iterable[str]) -> Tuple[Set[str], Set[str]]:
    """Ключи названий параграфов: точное название и его префиксы.

    Ключ - это название без пробелов и знаков ("Корень n-й степени из числа" ->
    "кореньnйстепениизчисла"). Так ключ переживает разрыв названия на
    несколько строк: PDF- extractor часто рвёт бегущий заголовок пополам.
    Префиксы нужны, потому что бегущий заголовок - это название параграфа
    без «хвоста» (формулы, условия).
    """
    exact: Set[str] = set()
    prefixes: Set[str] = set()
    for raw in titles:
        key = _letters_key(str(raw))
        if len(key) < 4:
            continue
        exact.add(key)
        for k in range(_TITLE_MIN_KEY, len(key)):
            prefixes.add(key[:k])
    return exact, prefixes


_NONWORD_RE = re.compile(r"[\W_]+", re.UNICODE)


def _letters_key(text: str) -> str:
    """Название без пробелов и знаков: только буквы и цифры."""
    return _NONWORD_RE.sub("", text.lower())


def _is_known_title(text: str, exact: Set[str], prefixes: Set[str]) -> bool:
    """Строка - это название параграфа (или его часть)?"""
    return _is_known_title_key(_letters_key(text), exact, prefixes)


def _chapter_opening_at(norms: List[str], i: int) -> bool:
    """Начало новой главы: заголовок главы или её обзор «В этой главе вы узнаете».

    Такой блок стоит в конце предыдущего параграфа, а принадлежит следующей
    главе - в конспект попадать ему нельзя.
    """
    t = norms[i]
    if not t:
        return False
    if t.startswith("В этой главе"):
        return True
    if not (t[0] in "ГгРр" and _CHAPTER_COMPACT.match(_compact(t))):
        return False
    for j in range(i + 1, min(len(norms), i + 4)):
        if norms[j].startswith("В этой главе"):
            return True
        if norms[j]:
            return False
    return False


def _is_running_head(text: str, exact: Set[str], prefixes: Set[str]) -> bool:
    """Похоже ли строка на бегущий заголовок страницы.

    Бегущий заголовок бывает трёх видов: название главы, название параграфа
    или набранный капителью. Он стоит в верхней части страницы - сразу за
    номером страницы (иногда номер приклеен: «101Глава III. ...»).
    """
    if not text:
        return False
    stripped = re.sub(r"^\d{1,3}\s*", "", text)
    if not stripped:
        return False
    if stripped[0] in "ГгРр" and _CHAPTER_COMPACT.match(_compact(stripped)):
        return True
    if _is_caps_head(stripped):
        return True
    return _is_known_title_key(_letters_key(stripped), exact, prefixes)


def _is_known_title_key(key: str, exact: Set[str], prefixes: Set[str]) -> bool:
    """То же, но по готовому ключу (без пробелов и знаков)."""
    if len(key) < 4:
        return False
    if key in exact or key in prefixes:
        return True
    # строка длиннее названия: "Средняя и мгновенная скорость§ 8."
    for k in range(_TITLE_MIN_KEY, min(len(key), 46)):
        if key[:k] in exact:
            return True
    return False


def _clean_furniture(chunk: List[str], norms: List[str], exact: Set[str], prefixes: Set[str],
                     freq: Dict[str, int], next_title: str = "",
                     next_num: Optional[int] = None) -> List[str]:
    """Убирает колонтитулы из текста параграфа.

    Подвал, номер страницы и бегущий заголовок - не содержание параграфа.
    Особенно важен хвост: там бегущий заголовок = название следующего параграфа,
    и без чистки модель строит часть урока по следующему параграфу.
    """
    if len(chunk) <= 1:
        return chunk
    n = len(chunk)
    drop = [False] * n

    # 1. подвал с копирайтом - мусор в любом месте страницы
    footers: List[int] = []
    for i, t in enumerate(norms):
        if _FOOTER_COPY.match(t):
            drop[i] = True
            footers.append(i)

    # 2. якоря разрыва страницы: подвал и номер страницы перед бегущим
    #    заголовком (на чётных страницах подвала нет, стоит только номер).
    anchors: List[int] = list(footers)
    for i, t in enumerate(norms):
        if not _PAGE_NUM.match(t) or drop[i]:
            continue
        if i + 1 < n and _is_running_head(norms[i + 1], exact, prefixes):
            anchors.append(i)
            drop[i] = True

    # 3. зона разрыва страницы: всё, что стоит рядом с якорем
    zone = [False] * n
    for a in anchors:
        for j in range(max(0, a - _FURNITURE_ZONE), min(n, a + _FURNITURE_ZONE + 1)):
            zone[j] = True

    # 3. внутри зоны разрыва убираем остальные колонтитулы
    keycache: Dict[int, str] = {}

    def key(i: int) -> str:
        k = keycache.get(i)
        if k is None:
            k = _letters_key(norms[i])
            keycache[i] = k
        return k

    for i in range(n):
        if drop[i] or not zone[i]:
            continue
        t = norms[i]
        if not t:
            drop[i] = True
        elif _PAGE_NUM.match(t) or _SEC_ONLY.match(t):
            drop[i] = True                       # номер страницы
        elif t[0] in "ГгРр" and _CHAPTER_COMPACT.match(_compact(t)):
            drop[i] = True                       # "Гл а в а 2", "Глава IV"
        elif _PAGE_GLUE.match(t):
            drop[i] = True                       # "159Тригонометрия"
        elif _is_known_title_key(key(i), exact, prefixes):
            drop[i] = True                       # название параграфа в колонтитуле
        elif _is_caps_head(t):
            drop[i] = True                       # "КОРЕНЬ n-й СТЕПЕНИ ИЗ ЧИСЛА"
        elif len(t) <= 60 and t[0].isupper() and freq.get(t.lower(), 0) >= 2 \
                and _is_title_like(t):
            drop[i] = True                       # повторяющийся бегущий заголовок

    # 4. название параграфа, разбитое на несколько строк
    _mark_title_blocks(norms, drop, zone, exact, prefixes, key)

    # 5. хвост параграфа: бегущий заголовок следующей страницы = название
    #    следующего параграфа. Убираем его, даже если он разбит на строки.
    if next_title:
        _mark_next_title(norms, drop, next_title, exact, prefixes)
    # 6. после последнего подвала идёт шапка следующей страницы - её тоже убираем
    if footers:
        last = footers[-1]
        for i in range(last + 1, n):
            if drop[i]:
                continue
            t = norms[i]
            if not t:
                drop[i] = True
                continue
            if _is_title_like(t) and (freq.get(t.lower(), 0) >= 2
                                      or _is_known_title(t, exact, prefixes)):
                drop[i] = True
                continue
            break

    # 6.1. Бегущий заголовок с приклеенным номером страницы ("101Глава III. ...")
    #      может стоять далеко от подвала - убираем по всему тексту.
    for i in range(n):
        t = norms[i]
        if drop[i] or not t:
            continue
        if _PAGE_GLUE.match(t) and _is_running_head(t, exact, prefixes):
            drop[i] = True

    # 6.2. В конце параграфа может начинаться новая глава (её титул и обзор).
    #      Это уже не наш текст - отрезаем.
    for i in range(1, n):
        if not drop[i] and _chapter_opening_at(norms, i):
            return [chunk[j] for j in range(i) if not drop[j]]

    # 6.3. Примеры следующего параграфа ("Пример 9.1. ...") - тоже не наш текст.
    if next_num:
        ex_re = re.compile(r"^\s*Пример\w*\s*%d\s*[.\s]" % next_num)
        for i in range(1, n):
            if not drop[i] and ex_re.match(norms[i]):
                return [chunk[j] for j in range(i) if not drop[j]]

    # 7. номер страницы в самом конце параграфа - перед заголовком следующего
    for i in range(n - 1, max(n - 3, -1), -1):
        t = norms[i]
        if not t:
            continue
        if _PAGE_NUM.match(t):
            drop[i] = True
            continue
        break

    # 8. первая строка - это сам заголовок параграфа, его беречь
    drop[0] = False
    out = [chunk[i] for i in range(n) if not drop[i]]
    if out:
        # В некоторых учебниках номер страницы прилипает к знаку «§»:
        # "61§ 8. Анимация" - номер страницы в заголовке не нужен.
        out[0] = re.sub(r"^\s*\d{1,3}\s*(?=§)", "", out[0])
    return out


def _mark_title_blocks(norms: List[str], drop: List[bool], zone: List[bool],
                       exact: Set[str], prefixes: Set[str], key) -> None:
    """Помечает названия параграфов, разбитые на несколько строк."""
    n = len(norms)
    if not any(zone):
        return
    for i in range(n):
        if drop[i] or not zone[i]:
            continue
        # название начинается с заглавной буквы и не длиннее заголовка
        t = norms[i]
        if not t or not t[0].isupper() or len(t) > 60:
            continue
        acc = ""
        for j in range(i, min(n, i + 6)):
            acc += key(j)
            if len(acc) < _TITLE_MIN_KEY:
                continue
            if len(acc) > 90:
                break
            if acc in exact or acc in prefixes:
                for k in range(i, j + 1):
                    drop[k] = True
                break


def _mark_next_title(norms: List[str], drop: List[bool], next_title: str,
                     exact: Set[str], prefixes: Set[str]) -> None:
    """Помечает в хвосте название следующего параграфа (может быть разбито)."""
    n = len(norms)
    key = _letters_key(next_title)
    if len(key) < _TITLE_MIN_KEY:
        return
    lo = max(0, n - 40)
    parts: List[str] = []
    owner: List[int] = []
    for i in range(lo, n):
        k = _letters_key(norms[i])
        if not k:
            continue
        parts.append(k)
        owner.extend([i] * len(k))
    text = "".join(parts)
    if not text:
        return
    # ищем название в хвосте; ключ может быть короче полного названия
    keys = {key}
    for k in range(_TITLE_MIN_KEY, len(key)):
        keys.add(key[:k])
    marked = set()
    for k in keys:
        # Ищем с конца: бегущий заголовок стоит в самом конце параграфа,
        # а такое же название может встречаться и в тексте.
        pos = text.rfind(k)
        if pos < 0:
            continue
        a = owner[pos]
        b = owner[min(len(owner) - 1, pos + len(k) - 1)]
        # Название в тексте - не колонтитул. Убираем только если это
        # последние строки параграфа или сплошной блок заголовков.
        if b < n - 3 and not all(_is_title_like(norms[q]) for q in range(a, b + 1)):
            continue
        for q in range(a, b + 1):
            marked.add(q)
    for q in marked:
        drop[q] = True
    # соседние колонтитулы рядом с найденным названием
    if marked:
        for q in range(min(marked), max(marked) + 1):
            t = norms[q]
            if not drop[q] and t and (_CHAPTER_COMPACT.match(_compact(t))
                                      or _PAGE_NUM.match(t)
                                      or _PAGE_GLUE.match(t)
                                      or _is_caps_head(t)):
                drop[q] = True


def _chapter_parts(t: str) -> Tuple[str, str]:
    """'Глава 3. Основы статики' -> ('3', 'Основы статики').

    'Глава 118' -> ('118', ''): это номер главы и страницы, названия нет.
    Номер страницы перед заголовком главы ('74 Г лава 2. Компьютер...')
    отбрасывается.
    """
    t = re.sub(r"^\d{1,3}\s*", "", t)
    m = _CHAPTER_HEAD_RE.match(t)
    if not m:
        return ("", "")
    rest = t[m.end():].strip()
    if not rest:
        return ("", "")
    m2 = re.match(r"^([IVXLC]{1,5})(?![A-Za-zА-Яа-я])", rest)
    if m2:
        return (m2.group(1).upper(), rest[m2.end():].lstrip(". ").strip())
    m3 = re.match(r"^(\d{1,4})", rest)
    if m3:
        digits = m3.group(1)
        tail = rest[len(digits):]
        title = re.sub(r"[\s.·]{2,}\s*\d{1,4}\s*$", "", tail).strip(" .·")
        if not re.search(r"[A-Za-zА-Яа-я]", title):
            title = ""              # 'Глава 118' - номера, а не название
        return (digits, title)
    return ("", "")


def _resolve_chapter(digits: str, known: Set[int]) -> Optional[int]:
    """'118' -> 1 (глава 1, страница 18), если известны главы 1..3."""
    if not digits:
        return None
    for k in range(min(len(digits), 2), 0, -1):
        cand = int(digits[:k])
        rest = digits[k:]
        if cand in known and (rest == "" or (len(rest) <= 3 and rest.isdigit())):
            return cand
    return None


def _title_case(text: str) -> str:
    """Приводит название главы к виду, как в учебнике.

    'КОРЕНЬ n-й СТЕПЕНИ ИЗ ЧИСЛА' -> 'Корень n-й степени из числа',
    'ОбР. АбОТкА информации' -> 'Обработка информации' (артефакты мелких
    прописных в вёрстке), 'Пирамида и конус 37' -> 'Пирамида и конус'
    (номер страницы прилип к названию).
    """
    t = _norm_ws(text)
    t = re.sub(r"[\s.·]*\d{1,4}\s*$", "", t)           # номер страницы в конце
    t = re.sub(r"^\d{1,2}\s*[.\s]\s*", "", t)           # номер подпункта в начале
    words: List[str] = []
    for w in t.split(" "):
        letters = [c for c in w if c.isalpha()]
        inner_upper = any(c.isupper() for c in w[1:])
        all_upper = bool(letters) and all(c.isupper() for c in letters) and len(letters) > 1
        single_upper = len(letters) == 1 and w.isupper()
        if inner_upper or all_upper or single_upper:
            w = w.lower()                              # обычный регистр вместо КАПС
        words.append(w)
    out: List[str] = []
    new_sentence = True
    for w in words:
        if new_sentence and w:
            w = w[0].upper() + w[1:]
        out.append(w)
        new_sentence = w.endswith(".")
    t = " ".join(out).strip(" .·")
    if re.fullmatch(r"(глава|раздел)\s*\d{0,3}", t, re.IGNORECASE) \
            or re.fullmatch(r"г\s*л\s*а\s*в\s*а\s*\d{0,3}", t, re.IGNORECASE) \
            or re.fullmatch(r"р\s*а\s*з\s*д\s*е\s*л\s*\d{0,3}", t, re.IGNORECASE):
        return ""                    # это только номер главы, без названия
    return t


def _chapter_map(lines: List[str], occ: List[List[object]], toc_flag: List[bool],
                 para_starts: Dict[int, int], norms_all: List[str]) -> Dict[int, str]:
    """Глава (раздел) для каждого параграфа: номер параграфа -> название главы.

    Название главы нужно для шапки плана - без него модель выдумывает раздел.
    Названия берём из содержания, номер главы - по ближайшему заголовку главы.
    """
    toc_starts: Dict[int, int] = {}
    for t, o in enumerate(occ):
        if toc_flag[t]:
            toc_starts.setdefault(int(o[1]), int(o[0]))

    # 1. заголовки глав: (индекс строки, номер главы строкой, название)
    marks: List[Tuple[int, str, str]] = []
    titles: Dict[int, str] = {}
    seen: Set[int] = set()
    for i, raw in enumerate(lines):
        t = norms_all[i]
        # Заголовок главы бывает разорван: "Г" + "л а в а 1".
        if t and _compact(t) == "г" and i + 1 < len(lines):
            merged = t + norms_all[i + 1]
            if _CHAPTER_HEAD_RE.match(re.sub(r"^\d{1,3}\s*", "", merged)):
                t = merged
        # быстрый отсев: заголовок главы начинается с «Глава»/«Раздел»
        # (номер страницы перед ним может стоять: «22 Г лава 1. ...»)
        head = t[:12].lower()
        if "лава" not in head and "аздел" not in head \
                and "л а в" not in head and "з д е" not in head:
            continue
        if not _CHAPTER_HEAD_RE.match(re.sub(r"^\d{1,3}\s*", "", t)):
            continue
        digits, title = _chapter_parts(t)
        if not digits and not title and i + 1 < len(lines):
            # номер главы иногда стоит на следующей строке: 'Глава' + '3. Основы статики'
            nx = _norm_ws(lines[i + 1])
            m = re.match(r"^(\d{1,2})\s*[.\s]\s*(.+)$", nx)
            if m:
                digits = m.group(1)
                title = m.group(2).strip()
        if not digits:
            continue
        num = 0
        if digits.isdigit():
            num = int(digits)
        elif digits.upper() in _ROMAN_NUM:
            num = _ROMAN_NUM[digits.upper()]
        # название главы может стоять на следующих строках: 'Гл а в а 1' +
        # 'КВАДРАТНЫЕ КОРНИ И ИХ СВОЙСТВА.' - но только у первого заголовка главы,
        # дальше идёт бегущий колонтитул, за ним обычный текст.
        if not title and num and num not in seen and i + 1 < len(lines):
            nxt = _norm_ws(lines[i + 1])
            if nxt and not nxt.startswith("§") and not _PAGE_NUM.match(nxt) \
                    and not _FOOTER_COPY.match(nxt) and _is_title_like(nxt):
                title = nxt.rstrip(" .")
                if i + 2 < len(lines):
                    nxt2 = _norm_ws(lines[i + 2])
                    if nxt2 and not nxt2.startswith("§") \
                            and not _PAGE_NUM.match(nxt2) \
                            and not _FOOTER_COPY.match(nxt2) \
                            and _is_title_like(nxt2):
                        title = f"{title}. {nxt2.rstrip(' .')}"
        marks.append((i, digits, title))
        if title and num:
            # мусорный хвост вида 'Логарифмическая функция100 Глава 3' - не название
            if re.search(r"\d{1,4}\s+[А-ЯЁ][а-яё]+", title):
                continue
            title = _title_case(title)
            old = titles.get(num)
            # Название из тела книги обычно полнее, чем из содержания
            # («Алгоритмы обработки массивов» против «Алгоритмы»).
            if old is None or len(title) > len(old) \
                    or (old.isupper() and not title.isupper()):
                titles[num] = title
        if num:
            seen.add(num)
    known = set(titles)

    # 2. Идём по книге и запоминаем текущую главу.
    #    Бегущий заголовок главы стоит на каждой странице сразу ПОСЛЕ
    #    заголовка параграфа, поэтому у параграфа берём и такую главу -
    #    ближайшую справа в пределах трёх строк.
    events: List[Tuple[int, int, int]] = []     # (позиция, номер параграфа, 0/1 - глава)
    for idx, digits, _t in marks:
        num = None
        if digits.upper() in _ROMAN_NUM:
            num = _ROMAN_NUM[digits.upper()]
        elif digits.isdigit():
            num = _resolve_chapter(digits, known)
            if num is None and int(digits) in known:
                num = int(digits)
        events.append((idx, num or 0, 1))
    for idx, pnum in toc_starts.items():
        events.append((idx, pnum, 0))
    for idx, pnum in para_starts.items():
        events.append((idx, pnum, 0))
    events.sort()
    out: Dict[int, str] = {}
    chapter_at = [(i, n) for i, n, k in events if k]

    def walk(starts: Dict[int, int]) -> Dict[int, str]:
        """Глава для каждого параграфа по ходу книги."""
        got: Dict[int, str] = {}
        cur = 0
        for idx, pnum, is_chapter in events:
            if is_chapter:
                if pnum:
                    cur = pnum
                continue
            if pnum in got:
                continue
            # Заголовок главы может стоять сразу после заголовка параграфа:
            # такая глава принадлежит именно этому параграфу.
            for cidx, cnum in chapter_at:
                if idx <= cidx <= idx + 3 and cnum:
                    cur = cnum
                    break
            title = titles.get(cur, "")
            if title:
                got[pnum] = title
        return got

    # По телу книги - надёжнее, чем по содержанию: в содержании названия глав
    # бывают обрезаны, а в теле стоят полные.
    out = walk(para_starts)
    for pnum, title in walk(toc_starts).items():
        out.setdefault(pnum, title)
    return out

_PLACEHOLDER_RE = re.compile(
    r"\s*\[(?:в\s+учебнике\s+не\s+указано|уточнить\s+по\s+учебнику|не\s+указано"
    r"|уточнить|в\s+учебнике\s+не\s+указано\s*)\]", re.IGNORECASE)


def _strip_placeholders(text: str) -> str:
    """Убирает заглушки вида «[в учебнике не указано]» из текста плана.

    В готовом конспекте заглушек быть не должно: либо строка заполнена данными
    из учебника, либо её нет вовсе.
    """
    if not text:
        return text
    out = _PLACEHOLDER_RE.sub("", text)
    # свободный текст «... в учебнике не указано» - тоже заглушка
    out = re.sub(r"[^,;:\n]{0,60}\bне\s+указано\b[^,;:\n]*[.,;]?", "", out)
    # осталась только метка строки («Оборудование: .») - такую строку убираем
    out = re.sub(r"(?m)^[^\n:]{0,40}:\s*\.?\s*$", "", out)
    # и подчищаем двоеточие в конце строки
    out = re.sub(r"(?m):\s*\.?\s*$", "", out)
    return out


def _has_repeat(t: str) -> bool:
    """Повтор слова через одно - признак того, что в название свалился текст."""
    words = [w.strip(".,;:()").lower() for w in t.split()]
    for i in range(len(words) - 2):
        if words[i] == words[i + 2] and len(words[i]) > 3:
            return True
    return False


def _title_quality(t: str) -> int:
    """Оценка названия параграфа: чем больше, тем больше похоже на название.

    Нужна, чтобы выбрать между названием из тела и названием из содержания:
    в теле заголовок бывает обрезан, в содержании - разорван на куски.
    """
    if not t:
        return -100
    q = 0
    if t[0].isupper():
        q += 3
    if len(t) <= 80:
        q += 2
    if not re.search(r"\s\d{1,4}\s*$", t):
        q += 2
    if not re.search(r"[\s.·]{2,}", t):
        q += 2
    if not t.lstrip().startswith((".", ",")):
        q += 2
    if len(t.split()) >= 2:
        q += 1
    if _has_repeat(t):
        q -= 5
    return q


def _choose_title(body_title: str, toc_title: str) -> str:
    """Выбирает название параграфа из двух источников.

    Если одно - обрезанный вариант другого, берём полное. Если это разные
    названия, берём то, которое больше похоже на название (см. _title_quality).
    """
    body_title = (body_title or "").strip()
    toc_title = (toc_title or "").strip()
    if not body_title:
        return toc_title
    if not toc_title:
        return body_title
    kb, kt = _title_key(body_title), _title_key(toc_title)
    if kb and kt:
        # Одно название - обрезанный вариант другого: берём полное.
        # Но если в длинном названии повторяется слово - это свалившийся
        # в название кусок текста, такой не берём.
        if kb in kt and not _has_repeat(toc_title):
            return toc_title
        if kt in kb and not _has_repeat(body_title):
            return body_title
    if _title_quality(toc_title) > _title_quality(body_title):
        return toc_title
    return body_title


def _better_title(new: str, old: str) -> bool:
    """Самое полное название из всех вхождений параграфа.

    В теле книги заголовок иногда обрезан ("§ 3. струк"), а полное название
    есть в бегущем колонтитуле страницы. Берём самое длинное, а при равной
    длине - то, что с заглавной буквы.
    """
    if not new or not old:
        return False
    if len(new) != len(old):
        return len(new) > len(old)
    return new[:1].isupper() and not old[:1].isupper()


def _parse_paragraphs(lines: List[str]) -> List[Dict[str, object]]:
    """Список параграфов книги с их границами в тексте."""
    occ = _scan_headings(lines)
    if not occ:
        return []
    toc_flag, regions = _toc_regions(lines, occ)

    def in_toc(idx: int) -> bool:
        return any(a <= idx <= b for a, b in regions)

    paras: Dict[int, Dict[str, object]] = {}
    by_num: Dict[int, List[Tuple[int, str]]] = {}
    for t, o in enumerate(occ):
        if toc_flag[t]:
            continue
        num, idx, title = int(o[0]), int(o[1]), str(o[2])
        by_num.setdefault(num, []).append((idx, title))
        if num not in paras:
            paras[num] = {"num": num, "start": idx, "title": title}

    # Названия из содержания - запасной источник (в теле заголовок не всегда есть).
    toc_titles: Dict[int, str] = {}
    for t, o in enumerate(occ):
        if not toc_flag[t]:
            continue
        num = int(o[0])
        if num in toc_titles:
            continue
        full = _toc_title(lines, int(o[1]), str(o[2]))
        if full:
            toc_titles[num] = full
    max_sec = max([int(o[0]) for o in occ] + [0])

    # Номера, записанные без знака § ("19. Почему") - ищем только внутри содержания.
    plain_in_toc: Dict[int, str] = {}
    for a, b in regions:
        for i in range(a, b + 1):
            s = _norm_ws(lines[i])
            m = _PLAIN_EMPTY_RE.match(s) or _PLAIN_RE.match(s)
            if m:
                num = int(m.group(1))
                if 1 <= num <= max_sec:
                    plain_in_toc.setdefault(num, s)
    first_body = min((int(p["start"]) for p in paras.values()), default=0)
    for i, l in enumerate(lines):
        if _norm_ws(l).lower() in ("содержание", "оглавление"):
            if i < first_body:
                for j in range(i, first_body):
                    s = _norm_ws(lines[j])
                    m = _PLAIN_EMPTY_RE.match(s) or _PLAIN_RE.match(s)
                    if m:
                        num = int(m.group(1))
                        if 1 <= num <= max_sec:
                            plain_in_toc.setdefault(num, s)
            break

    known = set(paras) | set(toc_titles) | set(plain_in_toc)
    known = {x for x in known if 1 <= x <= max_sec}
    for num in sorted(known - set(paras)):
        title = toc_titles.get(num, "")
        key = " ".join(_norm_ws(title).lower().split()[:3])[:24]
        if not key and num in plain_in_toc:
            key = " ".join(plain_in_toc[num].lower().split()[:3])[:24]
        for i in range(len(lines)):
            if in_toc(i):
                continue
            s = _norm_ws(lines[i])
            m = _PLAIN_EMPTY_RE.match(s)
            if m and int(m.group(1)) == num:
                paras[num] = {"num": num, "start": i, "title": title}
                break
            m = _PLAIN_RE.match(s)
            if m and int(m.group(1)) == num:
                rest = _cut_title(m.group(2))
                if key and key in s.lower():
                    paras[num] = {"num": num, "start": i, "title": title or rest}
                    break

    starts = sorted(paras.values(), key=lambda p: int(p["start"]))
    counts, pairs, frag = _book_vocab(lines)
    # Название параграфа: из тела оно точнее, из содержания - полнее.
    # Если название из тела - лишь часть названия из содержания, берём полное.
    for i, p in enumerate(starts):
        # Заголовок в теле бывает обрезан ("§ 3. струк"), а полное название
        # стоит в бегущем колонтитуле страницы - ищем его ВНУТРИ параграфа.
        # За пределами параграфа искать нельзя: в некоторых книгах нумерация
        # параграфов в каждой главе начинается заново.
        end = int(starts[i + 1]["start"]) if i + 1 < len(starts) else len(lines)
        best = str(p.get("title") or "")
        for idx, cand in by_num.get(int(p["num"]), []):
            if int(p["start"]) <= idx < end and _better_title(cand, best):
                best = cand
        p["title"] = best
        body_title = _fix_split_word(str(p.get("title") or "").strip())
        toc_title = toc_titles.get(int(p["num"]), "")
        if len(toc_title) > 140:
            toc_title = toc_title[:140].rsplit(" ", 1)[0]
        if body_title and toc_title:
            p["title"] = _choose_title(body_title, toc_title)
        else:
            p["title"] = body_title if body_title else toc_title
        # Слова, разорванные пробелом в PDF, склеиваем по словарю книги.
        p["title"] = _fix_split_by_dict(p["title"], counts, pairs, frag)
        p["title"] = _split_glued_token(p["title"], counts)
        p["title"] = _fix_split_by_dict(p["title"], counts, pairs, frag)
        p["title"] = _split_glued(p["title"], counts)

    # Индексы для чистки колонтитулов: названия параграфов и частота строк.
    exact_titles, title_prefixes = _title_match_set(str(p.get("title") or "") for p in starts)
    # Нормализованные строки считаем один раз на всю книну.
    norms_all = [_norm_ws(l) for l in lines]
    # Частоту считаем только у коротких строк, которые могут быть заголовком:
    # на всю книгу это заметно быстрее.
    freq: Dict[str, int] = {}
    for t in norms_all:
        if not t or len(t) > 60 or not t[0].isupper():
            continue
        key = t.lower()
        freq[key] = freq.get(key, 0) + 1

    # Глава (раздел) каждого параграфа - для шапки плана.
    para_starts = {int(p["start"]): int(p["num"]) for p in starts}
    chapters = _chapter_map(lines, occ, toc_flag, para_starts, norms_all)

    for i, p in enumerate(starts):
        end = len(lines)
        for q in starts[i + 1:]:
            if int(q["num"]) != int(p["num"]):
                end = int(q["start"])
                break
        p["end"] = end
        p["chapter"] = chapters.get(int(p["num"]), "")
        chunk = lines[int(p["start"]):end]
        # Из текста параграфа убираем колонтитулы: подвал, номер страницы и
        # бегущий заголовок. Иначе в конце параграфа модель видит название
        # СЛЕДУЮЩЕГО параграфа и строит часть урока по нему.
        next_title = str(starts[i + 1].get("title") or "") if i + 1 < len(starts) else ""
        next_num = int(starts[i + 1]["num"]) if i + 1 < len(starts) else None
        p["text"] = "\n".join(_clean_furniture(
            chunk, norms_all[int(p["start"]):end], exact_titles, title_prefixes,
            freq, next_title, next_num))
    return starts


_BOOK_PARAS: Dict[str, List[Dict[str, object]]] = {}


def book_paragraphs(name: str) -> List[Dict[str, object]]:
    """Параграфы книги: [{num, title, start, end, text}, ...]."""
    with _books_lock:
        cached = _BOOK_PARAS.get(name)
    if cached is not None:
        return cached
    result = _parse_paragraphs(get_book(name))
    with _books_lock:
        _BOOK_PARAS[name] = result
    log.info(f"Параграфов в «{name}»: {len(result)}")
    return result


def paragraph_text(name: str, num: int) -> str:
    for p in book_paragraphs(name):
        if int(p["num"]) == num:
            return str(p["text"])
    return ""


def paragraph_info(name: str, num: int) -> Optional[Dict[str, object]]:
    """Данные параграфа: название, глава, текст."""
    for p in book_paragraphs(name):
        if int(p["num"]) == num:
            return p
    return None

def warmup_books() -> None:
    """Индекс книг читается сразу (это быстро), PDF - только если индекса нет."""
    global BOOKS_INDEX, BOOKS_META
    try:
        index_dir = find_dir_up("books_index", BASE_DIR)
        if index_dir:
            BOOKS_INDEX, BOOKS_META = load_books_index(index_dir)
    except Exception as ex:
        log.error(f"warmup_books: {ex}")
    if not BOOKS_INDEX:
        # Индекса нет - читать PDF надо долго, поэтому в фоне.
        threading.Thread(target=_load_pdfs_in_background, daemon=True).start()


def _load_pdfs_in_background() -> None:
    try:
        books_dir = find_dir_up("books", BASE_DIR)
        if not books_dir:
            return
        log.info("Индекс не найден - читаю PDF напрямую (на free-плане это очень медленно)")
        BOOKS.update(load_books(books_dir))
        log.info(f"Книг загружено из PDF: {len(BOOKS)}")
    except Exception as ex:
        log.error(f"Не удалось прочитать PDF: {ex}")

# ---------- Чтение одной книги ----------
def read_book_one(file: str) -> Optional[Dict]:
    log.info(f"Читаю книгу: {Path(file).name}")
    try:
        reader = PdfReader(file)
        lines: List[str] = []
        for i, page in enumerate(reader.pages):
            text = page.extract_text() or ""
            for l in text.split("\n"):
                t = l.strip()
                if t:
                    lines.append(t)
            if (i + 1) % 50 == 0:
                log.info(f"  {Path(file).name}: обработано {i + 1}/{len(reader.pages)} страниц")
        name = Path(file).stem
        log.info(f"Прочитана книга: {Path(file).name} ({len(lines)} строк)")
        return {"name": name, "lines": lines}
    except Exception as ex:
        log.error(f"Не удалось прочитать {Path(file).name}: {ex}")
        return None

def subject_rank(name: str) -> int:
    n = name.lower()
    if "fizika" in n: return 0
    if "informatika" in n: return 1
    if "algebra" in n: return 2
    if "geometriya" in n: return 3
    if "matem" in n: return 4
    return 5

def load_books(books_dir: Path) -> Dict[str, List[str]]:
    result: Dict[str, List[str]] = {}
    files = sorted(books_dir.glob("*.pdf"), key=lambda f: f.name.lower())
    files.sort(key=lambda f: subject_rank(f.name))
    log.info(f"Найдено {len(files)} PDF-файлов в {books_dir}")
    for idx, f in enumerate(files):
        log.info(f"[{idx + 1}/{len(files)}] Читаю {f.name}...")
        r = read_book_one(str(f))
        if r is None:
            continue
        result[r["name"]] = [s for s in r["lines"] if s]
        log.info(f"  Успех: {f.name} ({len(result[r['name']])} строк)")
    log.info(f"Загружено книг: {len(result)}")
    return result

# ---------- Поиск параграфа ----------
def find_paragraph(request: str, only_book: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    I = re.IGNORECASE
    MAX_CHARS = 25000

    grade_rx = re.compile(r"(\d{1,2})\s*(?:-?\s*[а-яё]{1,2})?\s*(?:класс[а-яё]*|кл\b)", I)
    gm = grade_rx.search(request)
    grade = gm.group(1) if gm else None
    no_grade = grade_rx.sub(" ", request)

    subject: Optional[str] = None
    explicit_subject = True

    if re.search(r"(?<![а-яёa-zA-Z])физик", request, I): subject = "fizika"
    elif re.search(r"(?<![а-яёa-zA-Z])информатик", request, I): subject = "informatika"
    elif re.search(r"(?<![а-яёa-zA-Z])алгебр", request, I): subject = "algebra"
    elif re.search(r"(?<![а-яёa-zA-Z])геометри", request, I): subject = "geometriya"
    elif re.search(r"(?<![а-яёa-zA-Z])математик", request, I): subject = "matem"
    else:
        explicit_subject = False
        if re.search(r"(?<![а-яёa-zA-Z])(?:газ|механик|кинематик|термодинамик|электр|оптик|магнит|давлени)", request, I): subject = "fizika"
        elif re.search(r"(?<![а-яёa-zA-Z])(?:функци|уравнени|неравенств|тригонометр|логарифм|прогресси)", request, I): subject = "algebra"
        elif re.search(r"(?<![а-яёa-zA-Z])(?:планиметр|стереометр|вектор|треугольник|окружност)", request, I): subject = "geometriya"
        elif re.search(r"(?<![а-яёa-zA-Z])(?:программ|алгоритм|паскаль|питон|python|компьютер)", request, I): subject = "informatika"

    candidate_names = list(BOOKS_INDEX.keys()) if BOOKS_INDEX else list(BOOKS.keys())
    if only_book:
        # Книга выбрана кнопкой - ищем только в ней.
        candidate_names = [only_book]
    else:
        if subject:
            f = [k for k in candidate_names if subject in k.lower()]
            if explicit_subject or f:
                candidate_names = f
        if grade:
            gr = re.compile(rf"-{grade}(?!\d)")
            f = [k for k in candidate_names if gr.search(k)]
            if explicit_subject or f:
                candidate_names = f
    if not candidate_names:
        log.debug("find_paragraph: подходящих книг не найдено")
        return (None, None)

    num = -1
    em = re.search(r"(?:§|(?<![а-яёa-zA-Z])(?:параграф[а-яё]*|пункт[а-яё]*|пар|п)\.?)\s*(\d+)", no_grade, I)
    if em:
        num = int(em.group(1))
    else:
        im = re.search(r"(?<!\d)\d{1,3}(?!\d)", no_grade)
        if im:
            num = int(im.group(0))

    ignore_stems = {"физик", "инфор", "алгеб", "геоме", "матем", "параг", "урок", "конс", "класс", "соста", "сдела", "план", "тема", "теме", "пожал", "нужен", "нужна"}
    stems: List[str] = []
    seen = set()
    for m in re.finditer(r"[а-яёa-zA-Z]{4,}", no_grade.lower()):
        word = m.group(0)
        s = word[:5] if len(word) > 5 else word
        if s not in ignore_stems and s not in seen:
            seen.add(s)
            stems.append(s)

    if num == -1 and not stems:
        return (None, None)

    best_text: Optional[str] = None
    best_book: Optional[str] = None
    best_score = 0

    for book_name in candidate_names:
        for p in book_paragraphs(book_name):
            pnum = int(p["num"])
            if num != -1:
                hit = pnum == num
                score = 0
            else:
                title = (str(p["title"]) + " " + book_label(book_name)).lower()
                score = sum(1 for s in stems if s in title)
                need = 1 if len(stems) == 1 else max(2, int(math.ceil(len(stems) * 0.6)))
                hit = score >= need
            if not hit:
                continue
            text_res = str(p["text"])[:MAX_CHARS].strip()
            better = (best_text is None or
                      (num != -1 and len(text_res) > len(best_text)) or
                      (score > best_score or (score == best_score and len(text_res) > len(best_text))))
            if better:
                best_text = text_res
                best_book = book_name
                best_score = score

    return (best_text, best_book)

# ---------- Word ----------
def is_heading(line: str) -> bool:
    """Жирный для названий разделов плана (шапка по образцу)."""
    if not line or len(line) > 90:
        return False
    if re.match(r"^\d+(\.\d+)*[\.\)]\s", line):
        return True
    names = {"план-конспект", "учебный предмет", "класс", "тема раздела", "тема урока",
             "цели урока", "цель урока", "тип урока", "оборудование", "литература",
             "структура урока", "продолжительность", "ход урока", "главные выводы"}
    low = line.lower()
    return any(low.startswith(n) for n in names)

def _render_formula(latex: str, tmp_dir: Path, cache: Dict[str, Tuple[Path, float]]):
    """Рисует формулу в PNG. Возвращает (путь, ширина в дюймах) или None."""
    key = latex.strip()
    if not key:
        return None
    if key in cache:
        return cache[key]
    try:
        import latex_png
    except Exception as ex:
        log.warning(f"Не удалось загрузить latex_png: {ex}")
        return None
    safe = re.sub(r"[^A-Za-z0-9]+", "_", key)[:36] or "formula"
    path = tmp_dir / f"{safe}_{len(cache)}.png"
    try:
        width, _height = latex_png.render_formula(key, path)
    except Exception as ex:
        log.warning(f"Формулу не удалось отрисовать ({ex}): {key[:60]}")
        return None
    cache[key] = (path, width)
    return path, width


def _fill_paragraph(p, line: str, bold: bool = False,
                    tmp_dir: Optional[Path] = None,
                    cache: Optional[Dict[str, Tuple[Path, float]]] = None,
                    formulas_as_text: bool = False) -> None:
    """Заполняет абзац текстом и формулами.

    Формулы рисуются картинкой: родные формулы Word (OMML) показывает только
    Word, а мобильные просмотрщики их не рисуют и просто вырезают.
    formulas_as_text=True - оставить формулы текстом LaTeX (для промта,
    который потом пойдёт в другого ИИ).
    """
    from docx.shared import Inches, Pt

    def add_text(chunk: str):
        if not chunk:
            return
        run = p.add_run(chunk)
        run.font.name = "Times New Roman"
        run.font.size = Pt(12)
        run.bold = bold

    pos = 0
    for m in MATH_SPAN_RE.finditer(line):
        add_text(line[pos:m.start()])
        latex = m.group(1) if m.group(1) is not None else m.group(2)
        img = None
        if not formulas_as_text and tmp_dir is not None and cache is not None:
            img = _render_formula(latex, tmp_dir, cache)
        if img:
            path, width = img
            try:
                p.add_run().add_picture(str(path), width=Inches(width))
            except Exception as ex:
                log.warning(f"Не удалось вставить формулу в документ: {ex}")
                add_text(f"${latex}$")
        elif formulas_as_text:
            add_text(f"${latex}$")   # оставляем разделители - по ним ИИ понимает формулу
        else:
            add_text(latex)
        pos = m.end()
    add_text(line[pos:])


def make_docx(plan: str, path: str, formulas_as_text: bool = False):
    from docx import Document
    from docx.shared import Pt
    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = "Times New Roman"
    style.font.size = Pt(12)
    tmp_dir = Path(tempfile.gettempdir()) / "bottg_formulas"
    tmp_dir.mkdir(exist_ok=True)
    cache: Dict[str, Tuple[Path, float]] = {}
    for raw in plan.replace("\r", "").split("\n"):
        line = raw.rstrip()
        if not line.strip():
            continue                      # пустые строки не нужны - пробел есть в абзацах
        bullet = line.startswith("- ")
        if bullet:
            line = "• " + line[2:]
        heading = is_heading(line)
        p = doc.add_paragraph()
        _fill_paragraph(p, line, heading, tmp_dir, cache, formulas_as_text)
        p.paragraph_format.space_after = Pt(6)
        if bullet:
            p.paragraph_format.left_indent = Pt(36)
    doc.save(path)

# ---------- Telegram ----------
def tg_post(method: str, data: dict, files: Optional[dict] = None) -> Optional[dict]:
    """Отправляет запрос в Telegram API. Возвращает разобранный JSON-ответ или None."""
    url = API_BASE + method
    try:
        if files is None:
            body = json.dumps(data).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        else:
            boundary = "----WebKitFormBoundary" + os.urandom(8).hex()
            # Каждый блок multipart должен заканчиваться CRLF, а между
            # заголовком поля и его значением лишнего перевода строки быть не должно -
            # иначе Telegram видит chat_id как "\r\n1177..." и отвечает "chat not found".
            chunks: List[bytes] = []
            for k, v in data.items():
                chunks.append(
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode())
            for k, (fname, fbytes, ctype) in files.items():
                chunks.append(
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"; filename=\"{fname}\""
                    f"\r\nContent-Type: {ctype}\r\n\r\n".encode())
                chunks.append(fbytes)
                chunks.append(b"\r\n")
            chunks.append(f"--{boundary}--".encode())
            body = b"".join(chunks)
            req = urllib.request.Request(url, data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
        log.debug(f"Telegram {method} OK")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            return {"ok": True}
        return parsed if isinstance(parsed, dict) else {"ok": True}
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")[:400]
        except Exception:
            body = ""
        log.warning(f"Telegram {method} error: HTTP {e.code} {body}")
        return None
    except Exception as e:
        log.warning(f"Telegram {method} error: {e}")
        return None


def split_text(text: str, limit: int = 4000) -> List[str]:
    """Режет текст на части не длиннее limit, не разрывая строки по возможности."""
    chunks: List[str] = []
    rest = text
    while rest:
        length = min(limit, len(rest))
        if length < len(rest):
            cut = rest.rfind("\n", 0, length - 1)
            if cut > 1000:
                length = cut + 1
        chunks.append(rest[:length])
        rest = rest[length:]
    return chunks


def send(chat_id: int, text: str, reply_markup: Optional[dict] = None) -> Optional[int]:
    """Отправляет сообщение, возвращает message_id последнего отправленного сообщения."""
    if not text or not text.strip():
        text = "(пустой ответ)"
    chunks = split_text(text)
    msg_id = None
    for i, chunk in enumerate(chunks):
        payload: Dict[str, object] = {"chat_id": chat_id, "text": chunk}
        if reply_markup and i == len(chunks) - 1:
            payload["reply_markup"] = reply_markup
        resp = tg_post("sendMessage", payload)
        if resp and resp.get("ok") and isinstance(resp.get("result"), dict):
            msg_id = resp["result"].get("message_id")
        else:
            log.warning(f"sendMessage не вернул message_id: {str(resp)[:200]}")
    return msg_id


def edit_message(chat_id: int, message_id: int, text: str, reply_markup: Optional[dict] = None) -> bool:
    """Редактирует существующее сообщение (для прогресс-бара)."""
    if message_id is None:
        return False
    if not text or not text.strip():
        text = "(пустой ответ)"
    payload: Dict[str, object] = {"chat_id": chat_id, "message_id": message_id, "text": text[:4000]}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    resp = tg_post("editMessageText", payload)
    return bool(resp and resp.get("ok"))


def answer_cb(callback_id: str, text: str = "") -> bool:
    """Снимает «часики» на кнопке и показывает короткий ответ."""
    if not callback_id:
        return False
    payload: Dict[str, object] = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text[:200]
    resp = tg_post("answerCallbackQuery", payload)
    return bool(resp and resp.get("ok"))


_BOOK_ORDER: List[str] = []


def book_order() -> List[str]:
    """Книги в стабильном порядке - индекс книги нужен для callback_data."""
    global _BOOK_ORDER
    if not _BOOK_ORDER:
        names = list(BOOKS_INDEX.keys()) if BOOKS_INDEX else list(BOOKS.keys())
        names.sort(key=lambda n: (subject_rank(n), grade_of(n), n))
        _BOOK_ORDER = names
    return _BOOK_ORDER


def book_by_index(idx: int) -> Optional[str]:
    names = book_order()
    return names[idx] if 0 <= idx < len(names) else None


def books_keyboard() -> Optional[dict]:
    """Инлайн-кнопки выбора книги, сгруппированные по предмету."""
    names = book_order()
    if not names:
        return None
    buttons = [{"text": book_short_label(n), "callback_data": f"bk:{i}"} for i, n in enumerate(names)]
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    rows.append([{"text": "Отмена", "callback_data": "bkx"}])
    return {"inline_keyboard": rows}


PARAS_PER_PAGE = 12


def paragraph_keyboard(book_name: str, page: int = 0) -> Optional[dict]:
    """Кнопки выбора параграфа внутри книги, постранично."""
    paras = book_paragraphs(book_name)
    if not paras:
        return None
    pages = max(1, (len(paras) + PARAS_PER_PAGE - 1) // PARAS_PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = paras[page * PARAS_PER_PAGE:(page + 1) * PARAS_PER_PAGE]
    try:
        bidx = book_order().index(book_name)
    except ValueError:
        return None
    buttons = []
    for p in chunk:
        buttons.append({"text": f"§ {p['num']}", "callback_data": f"p:{bidx}:{p['num']}"})
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    nav: List[Dict[str, str]] = []
    if page > 0:
        nav.append({"text": "←", "callback_data": f"pg:{bidx}:{page - 1}"})
    if page < pages - 1:
        nav.append({"text": "→", "callback_data": f"pg:{bidx}:{page + 1}"})
    nav.append({"text": "Отмена", "callback_data": "bkx"})
    rows.append(nav)
    return {"inline_keyboard": rows}


def book_toc_text(book_name: str) -> str:
    """Содержание книги текстом - чтобы видеть названия параграфов."""
    paras = book_paragraphs(book_name)
    lines = [f"{book_label(book_name)} — параграфы:", ""]
    for p in paras:
        title = str(p.get("title") or "")
        lines.append(f"§ {p['num']}" + (f". {title}" if title else ""))
    lines.append("")
    lines.append("Выбери параграф кнопкой ниже.")
    return "\n".join(lines)


# ---------- Состояние чата ----------
# Живёт в SQLite, а не в памяти: под gunicorn работает несколько воркеров,
# и выбранная книга (или последний план) должна быть видна тому воркеру,
# который примет следующее сообщение. Через JSON-файл воркеры перетирали
# друг друга при записи - теперь пишем транзакцией.
def state_get(chat_id: int) -> Dict[str, object]:
    """Запись состояния чата: выбранная книга и последний план-конспект."""
    try:
        return state_store.get(int(chat_id))
    except Exception as ex:
        log.warning(f"Не удалось прочитать состояние: {ex}")
        return {}


def state_set(chat_id: int, **fields) -> None:
    """Обновляет поля записи состояния; пустое значение удаляет поле."""
    try:
        state_store.set_fields(int(chat_id), **fields)
    except Exception as ex:
        log.warning(f"Не удалось сохранить состояние: {ex}")


def send_doc(chat_id: int, path: str, caption: str, filename: Optional[str] = None):
    try:
        data = Path(path).read_bytes()
        name = filename or Path(path).name
        tg_post("sendDocument", {"chat_id": chat_id, "caption": caption},
                {"document": (name, data, "application/octet-stream")})
    except Exception as e:
        log.warning(f"sendDoc error: {e}")

# ---------- Модель ----------
def api_family(m: str) -> str:
    if m.startswith("claude-") or m.startswith("qwen3.8-flash") or m.startswith("qwen3.6") or m.startswith("qwen3.5"):
        return "anthropic"
    if m.startswith("gpt-") or m.startswith("grok-") or m.startswith("muse-"):
        return "responses"
    if m.startswith("gemini-"):
        return "google"
    return "chat"

def models_list() -> str:
    sb = ["Доступные модели (команда: /model имя):"]
    for k, v in MODELS.items():
        sb.append(f"- {k} ({v})")
    sb.append(f"\nСейчас выбрана: {MODEL}")
    return "\n".join(sb)

def ask_model(user_request: str, system: Optional[str] = None) -> str:
    family = api_family(MODEL)
    if family == "google":
        return "Модели Gemini бот пока не поддерживает."

    sys_prompt = system or SYSTEM_PROMPT
    if family == "anthropic":
        url = "https://opencode.ai/inference/anthropic/v1/messages"
        body = {"model": MODEL, "max_tokens": 32000, "system": sys_prompt,
                "messages": [{"role": "user", "content": user_request}]}
    elif family == "responses":
        url = "https://opencode.ai/inference/openai/v1/responses"
        body = {"model": MODEL, "instructions": sys_prompt, "input": user_request, "max_output_tokens": 16000}
    else:
        url = "https://opencode.ai/inference/openai/v1/chat/completions"
        body = {"model": MODEL, "max_tokens": 16000,
                "messages": [{"role": "system", "content": sys_prompt},
                             {"role": "user", "content": user_request}]}

    log.info(f"Запрос к модели {MODEL} ({family}), длина запроса {len(user_request)} символов")
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data,
                                 headers={"Authorization": f"Bearer {ZEN_KEY}",
                                          "Content-Type": "application/json",
                                          "User-Agent": MODEL_UA})
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            resp_text = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        log.warning(f"Модель {MODEL} ответила HTTP {e.code}: {detail}")
        return f"Ошибка модели {MODEL}: HTTP {e.code} {detail}"
    except Exception as e:
        return f"Ошибка модели {MODEL}: {e}"

    try:
        root = json.loads(resp_text)
    except Exception:
        return f"Ошибка парсинга ответа модели {MODEL}"

    result: List[str] = []
    if family == "anthropic":
        for block in root.get("content", []):
            if isinstance(block, dict) and "text" in block:
                result.append(block["text"])
    elif family == "responses":
        for item in root.get("output", []):
            parts = item.get("content")
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, dict) and "text" in part:
                        result.append(part["text"])
    else:
        choices = root.get("choices", [])
        if choices:
            message = choices[0].get("message", {})
            content = message.get("content")
            if isinstance(content, str):
                result.append(content)

    stop = None
    if family == "anthropic":
        stop = root.get("stop_reason")
    elif family == "responses":
        stop = root.get("status")
    else:
        choices = root.get("choices", [])
        if choices:
            stop = choices[0].get("finish_reason")

    if stop in ("max_tokens", "incomplete", "length"):
        log.warning(f"Ответ обрезан по лимиту токенов ({MODEL}). stop_reason={stop}")
        result.append("\n\n[Конспект обрезан по лимиту длины. Попробуйте запросить его снова или переключите модель.]")

    return "".join(result)

# ---------- Обработка обновления ----------
def run_plan(chat_id: int, request: str, only_book: Optional[str] = None,
             para_num: Optional[int] = None, status: Optional[int] = None) -> None:
    """Главный сценарий: найти параграф, собрать план, отправить документ."""
    if status is None:
        status = send(chat_id, "Ищу параграф в учебниках...")

    paragraph = ""
    book_name = only_book
    if para_num is not None and only_book:
        paragraph = paragraph_text(only_book, para_num)
    else:
        paragraph, book_name = find_paragraph(request, only_book=only_book)

    # Класс и учебник известны - передаём их модели явно, иначе в шапке
    # плана появляется «[уточнить по учебнику]».
    context: List[str] = []
    if book_name:
        grade = book_class(book_name)
        context.append(f"Предмет: {book_subject(book_name)}")
        if grade:
            context.append(f"Класс: {grade}")
        context.append(f"Учебник: {book_label(book_name)}")
    if para_num is not None:
        context.append(f"Параграф: {para_num}")
        # Название параграфа и его глава - из учебника, чтобы модель не выдумывала
        # тему урока и раздел.
        info = paragraph_info(book_name, para_num) if book_name else None
        if info:
            title = str(info.get("title") or "").strip()
            chapter = str(info.get("chapter") or "").strip()
            if title:
                context.append(f"Название параграфа: {title}")
            if chapter:
                context.append(f"Раздел (глава) учебника: {chapter}")

    user_request = request
    if context:
        user_request = "Данные об уроке:\n" + "\n".join(context) + "\n\n" + user_request

    if paragraph:
        user_request += "\n\nТекст параграфа из учебника (строй план на нём):\n" + paragraph
        where = book_label(book_name) if book_name else "учебнике"
        edit_message(chat_id, status, f"Нашёл параграф в «{where}» ({len(paragraph)} символов)")
    else:
        edit_message(chat_id, status, "Параграф в книгах не нашёл — составлю план без текста учебника.")

    edit_message(chat_id, status, f"Генерирую план через {MODEL}, это займёт 1-2 минуты...")
    answer = ask_model(user_request)
    if answer.startswith("Ошибка модели"):
        # План не получился - не надо сохранять текст ошибки в документ.
        log.warning(f"План не сгенерирован: {answer}")
        edit_message(chat_id, status, f"Ошибка: {answer}")
        return
    # Заглушек в конспекте быть не должно.
    answer = _strip_placeholders(answer)

    try:
        # Подпись и имя файла - предмет, класс, тема урока и номер параграфа.
        title = lesson_title(book_name, para_num)
        path = Path(tempfile.gettempdir()) / f"plan_{datetime.now():%Y%m%d_%H%M%S%f}.docx"
        make_docx(answer, str(path))
        send_doc(chat_id, str(path), title, f"{safe_filename(title)}.docx")
        # Сохраняем текст плана - по нему потом собираем промт для презентации.
        state_set(chat_id, plan=answer, at=int(datetime.now().timestamp()), title=title)
        edit_message(chat_id, status, f"Готово! {title} — в документе ниже.",
                     reply_markup=PRES_KEYBOARD)
        try:
            path.unlink()
        except Exception:
            pass
    except Exception as doc_ex:
        log.warning("DOCX error: " + str(doc_ex))
        send(chat_id, answer)
        state_set(chat_id, plan=answer, at=int(datetime.now().timestamp()),
                  title=lesson_title(book_name, para_num))
        edit_message(chat_id, status, "Готово! Ниже — план текстом.",
                     reply_markup=PRES_KEYBOARD)


PRES_KEYBOARD = {"inline_keyboard": [[{"text": "Промт для презентации",
                                       "callback_data": "pr:"}]]}
PRES_TTL = 2 * 60 * 60      # план хранится 2 часа


def make_presentation_prompt(chat_id: int) -> None:
    """Собирает промт для Кими по последнему плану-конспекту."""
    rec = state_get(chat_id)
    plan = str(rec.get("plan") or "")
    at = int(rec.get("at") or 0)
    if not plan:
        send(chat_id, "Сначала сделайте план-конспект (кнопки с книгой и параграфом), "
                      "тогда я соберу промт для презентации.")
        return
    if at and datetime.now().timestamp() - at > PRES_TTL:
        send(chat_id, "План-конспект уже старый (больше двух часов). Сделайте новый — "
                      "и я соберу промт для презентации.")
        return

    status = send(chat_id, "Готовлю промт для презентации...")
    request = ("Составь промт для ИИ Кими, чтобы он сделал презентацию к этому уроку.\n\n"
               "План-конспект урока:\n" + _strip_placeholders(plan))
    prompt = ask_model(request, system=PRES_PROMPT)
    if prompt.startswith("Ошибка модели"):
        log.warning(f"Промт для презентации не получен: {prompt}")
        edit_message(chat_id, status, f"Ошибка: {prompt}")
        return
    try:
        title = str(rec.get("title") or "").strip()
        caption = f"Промт для Кими - презентация к уроку"
        if title:
            caption = f"Промт для Кими - {title}"
        path = Path(tempfile.gettempdir()) / f"pres_{datetime.now():%Y%m%d_%H%M%S%f}.docx"
        make_docx(prompt, str(path), formulas_as_text=True)
        send_doc(chat_id, str(path), caption, f"{safe_filename(caption)}.docx")
        edit_message(chat_id, status, "Промт для презентации готов — файл ниже. "
                                      "Вставьте его в Кими.")
        try:
            path.unlink()
        except Exception:
            pass
    except Exception as doc_ex:
        log.warning("DOCX error (промт): " + str(doc_ex))
        send(chat_id, prompt)
        edit_message(chat_id, status, "Готово! Ниже — промт текстом.")


def handle_callback_query(cb: dict) -> None:
    """Обработка нажатия на инлайн-кнопку (выбор книги или параграфа)."""
    try:
        from_id = cb["from"]["id"]
        if from_id not in ALLOWED_USERS:
            return
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        mid = msg.get("message_id")
        data = cb.get("data") or ""
        cb_id = cb.get("id") or ""
        if not chat_id:
            return

        if data.startswith("bk:"):
            try:
                idx = int(data[3:])
            except ValueError:
                idx = -1
            name = book_by_index(idx)
            if not name:
                answer_cb(cb_id, "Книга не найдена")
                return
            state_set(chat_id, book=name)
            answer_cb(cb_id, book_label(name))
            edit_message(chat_id, mid, book_toc_text(name),
                         reply_markup=paragraph_keyboard(name, 0))
        elif data.startswith("p:"):
            # p:<индекс книги>:<номер параграфа>
            parts = data.split(":")
            try:
                idx = int(parts[1])
                num = int(parts[2])
            except (IndexError, ValueError):
                answer_cb(cb_id)
                return
            name = book_by_index(idx)
            if not name:
                answer_cb(cb_id, "Книга не найдена")
                return
            answer_cb(cb_id, f"§ {num}")
            run_plan(chat_id, f"§ {num}", only_book=name, para_num=num, status=mid)
        elif data.startswith("pg:"):
            # pg:<индекс книги>:<страница>
            parts = data.split(":")
            try:
                idx = int(parts[1])
                page = int(parts[2])
            except (IndexError, ValueError):
                answer_cb(cb_id)
                return
            name = book_by_index(idx)
            if not name:
                answer_cb(cb_id, "Книга не найдена")
                return
            answer_cb(cb_id)
            edit_message(chat_id, mid, book_toc_text(name),
                         reply_markup=paragraph_keyboard(name, page))
        elif data.startswith("pr"):
            answer_cb(cb_id, "Готовлю промт")
            make_presentation_prompt(chat_id)
        elif data == "bkx":
            state_set(chat_id, book=None, plan=None, at=None)
            answer_cb(cb_id, "Отменено")
            edit_message(chat_id, mid, "Выбор отменён.", reply_markup={"inline_keyboard": []})
        else:
            answer_cb(cb_id)
    except Exception as ex:
        log.warning(f"HandleCallbackQuery error: {ex}")


def refresh_model() -> None:
    """Подхватывает модель, выбранную в другой воркер (MODEL - глобальная переменная процесса)."""
    global MODEL
    try:
        saved = state_store.get_setting("model")
    except Exception:
        return
    if saved and saved in MODELS.values() and saved != MODEL:
        MODEL = saved
        log.info(f"Модель из общих настроек: {MODEL}")


def handle_update(update: dict):
    try:
        refresh_model()
        cb = update.get("callback_query")
        if cb:
            handle_callback_query(cb)
            return
        msg = update.get("message")
        if not msg or "text" not in msg:
            return
        from_id = msg["from"]["id"]
        if from_id not in ALLOWED_USERS:
            return
        chat_id = msg["chat"]["id"]
        text = (msg.get("text") or "").strip()
        if not text:
            return

        global MODEL

        if text.startswith("/start"):
            send(
                chat_id,
                "Привет. Бот делает план-конспекты по физике, математике и информатике.\n"
                "Выбери книгу кнопками ниже или напиши класс, предмет и номер параграфа, "
                "например: 10 класс, физика, § 25.\n"
                "/books - список книг\n/models - модели\n/model имя - сменить модель",
                reply_markup=books_keyboard(),
            )
            return
        if text.startswith("/през") or text.startswith("/presentation"):
            make_presentation_prompt(chat_id)
            return
        if text.startswith("/books"):
            names = book_order()
            if not names:
                send(chat_id, "Книг нет. Положи PDF в папку books.")
                return
            lines = []
            for name in names:
                meta = BOOKS_META.get(name) or {}
                count = meta.get("lines")
                suffix = f" ({count} строк)" if isinstance(count, int) else " (в индексе)"
                lines.append(f"- {book_label(name)}{suffix}")
            send(chat_id, "Доступные книги:\n" + "\n".join(lines), reply_markup=books_keyboard())
            return
        if text.startswith("/models"):
            send(chat_id, models_list())
            return
        if text.startswith("/model"):
            arg = text[6:].strip()
            if arg in MODELS:
                MODEL = MODELS[arg]
                try:
                    state_store.set_setting("model", MODEL)
                except Exception as ex:
                    log.warning(f"Не удалось сохранить выбор модели: {ex}")
                send(chat_id, f"Модель переключена: {MODEL}")
            else:
                send(chat_id, "Такой модели нет.\n\n" + models_list())
            return

        # Книга, выбранная кнопкой, действует на один запрос.
        selected = str(state_get(chat_id).get("book") or "")
        if selected:
            state_set(chat_id, book=None)
        run_plan(chat_id, text, only_book=selected or None)
    except Exception as ex:
        log.warning("HandleUpdate error: " + str(ex))
        try:
            chat_id = (update.get("message") or {}).get("chat", {}).get("id")
            if chat_id:
                send(chat_id, "Что-то пошло не так, разбираюсь. Попробуйте ещё раз или "
                              "напишите /books.")
        except Exception:
            pass

# ---------- Веб-сервер ----------
from flask import Flask, request, jsonify

app = Flask(__name__)
_STARTED_AT = datetime.now().isoformat(timespec="seconds")

@app.route("/")
def index():
    return "Bot is running"

@app.route("/health")
def health():
    # Коммит и время старта процесса - видно, какая версия реально на сервере.
    return jsonify({
        "status": "ok",
        "commit": os.environ.get("RENDER_GIT_COMMIT", "local"),
        "started": _STARTED_AT,
    })

@app.route("/webhook", methods=["POST"])
def webhook():
    if WEBHOOK_SECRET:
        got = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(got, WEBHOOK_SECRET):
            log.warning("Вебхук с неверным секретом - запрос отклонён")
            return jsonify({"status": "forbidden"}), 403
    update = request.get_json(force=True) or {}
    threading.Thread(target=handle_update, args=(update,), daemon=True).start()
    return jsonify({"status": "ok"})

# ---------- Старт ----------
def _is_read_book_cli() -> bool:
    return len(sys.argv) >= 2 and sys.argv[1] == "--read-book"


def startup() -> None:
    """Стартовые действия: загрузка книг и установка вебхука.

    Вызывается при импорте модуля, потому что gunicorn не выполняет блок
    __main__, а запускает приложение как WSGI-объект.
    """
    warmup_books()          # индекс читается быстро - синхронно, чтобы книги были сразу
    log.info(f"Сервер стартует, книги на месте. Модель: {MODEL}")

    if not PUBLIC_URL:
        log.warning("PUBLIC_URL не задан — вебхук не устанавливаю")
        return
    try:
        webhook_url = f"{PUBLIC_URL}/webhook"
        log.info(f"Устанавливаю вебхук: {webhook_url}")
        url = f"{API_BASE}setWebhook?url={urllib.parse.quote(webhook_url)}"
        if WEBHOOK_SECRET:
            url += f"&secret_token={urllib.parse.quote(WEBHOOK_SECRET)}"
        with urllib.request.urlopen(url, timeout=30) as resp:
            log.info(f"setWebhook ответ: {resp.read().decode()}")
    except Exception as e:
        log.warning(f"Ошибка установки вебхука: {e}")


def _startup_enabled() -> bool:
    if os.environ.get("BOTTG_SKIP_STARTUP") == "1":
        return False
    return not _is_read_book_cli()


if _startup_enabled():
    startup()


# ---------- Точка входа ----------
if __name__ == "__main__":
    if _is_read_book_cli():
        r = read_book_one(sys.argv[2])
        if r is None:
            print("null")
        else:
            print(json.dumps(r, ensure_ascii=False))
        sys.exit(0)

    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))