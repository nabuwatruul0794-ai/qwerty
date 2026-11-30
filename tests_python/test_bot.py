"""Проверка бота целиком: вебхук, книги, параграфы, поиск, клавиатуры,
состояние, документ, заголовки, обработчики апдейтов.

Ни одного обращения к модели: сеть замокана, всё проверяется локально.
"""
import os
import re
import sys
import time
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
os.environ["BOTTG_SKIP_STARTUP"] = "1"
sys.path.insert(0, str(ROOT))

import bottg  # noqa: E402
import state_store  # noqa: E402

BOOK_NAMES = [
    "algebra-10.pdf", "algebra-11.pdf", "algebra-7.pdf", "algebra-8.pdf", "algebra-9.pdf",
    "fizika-10.pdf", "fizika-11.pdf", "fizika-7.pdf", "fizika-8.pdf", "fizika-9.pdf",
    "geometriya-10.pdf", "geometriya-11.pdf", "geometriya-7.pdf", "geometriya-8.pdf",
    "geometriya-9.pdf", "informatika-10.pdf", "informatika-11.pdf", "informatika-6.pdf",
    "informatika-7.pdf", "informatika-8.pdf", "informatika-9.pdf", "matem-6.pdf",
]

PARAS: dict = {}


@pytest.fixture(scope="module", autouse=True)
def loaded():
    bottg.warmup_books()
    for name in BOOK_NAMES:
        PARAS[name] = bottg.book_paragraphs(name)
    return bottg


# ---------- 1. Приложение и вебхук ----------

def _client(monkeypatch):
    monkeypatch.setattr(bottg, "handle_update", lambda update: None)
    return bottg.app.test_client()


def test_root_and_health_are_open(monkeypatch):
    client = _client(monkeypatch)
    assert client.get("/").status_code == 200
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "ok"
    assert "commit" in data and "started" in data


def test_webhook_requires_secret(monkeypatch):
    monkeypatch.setattr(bottg, "WEBHOOK_SECRET", "test-secret")
    client = _client(monkeypatch)
    assert client.post("/webhook", json={"message": {"text": "/books"}}).status_code == 403
    assert client.post("/webhook", json={"message": {"text": "/books"}},
                       headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"}).status_code == 403
    ok = client.post("/webhook", json={"message": {"text": "/books"}},
                     headers={"X-Telegram-Bot-Api-Secret-Token": "test-secret"})
    assert ok.status_code == 200 and ok.get_json()["status"] == "ok"


def test_update_from_stranger_is_ignored(monkeypatch):
    """Апдейт от постороннего пользователя не должен вызывать отправку."""
    sent = []
    monkeypatch.setattr(bottg, "ALLOWED_USERS", {111})
    monkeypatch.setattr(bottg, "send", lambda *a, **k: sent.append(a) or 1)
    monkeypatch.setattr(bottg, "tg_post", lambda *a, **k: sent.append(a) or {})
    bottg.handle_update({
        "update_id": 1,
        "message": {"message_id": 1, "date": int(time.time()),
                    "chat": {"id": 999, "type": "private"},
                    "from": {"id": 222, "is_bot": False, "first_name": "Чужой"},
                    "text": "/books"},
    })
    assert not sent


# ---------- 2. Книги и индекс ----------

def test_index_has_all_books():
    assert set(bottg.BOOKS_INDEX) == set(BOOK_NAMES)
    assert len(bottg.BOOKS_INDEX) == 22
    for name in BOOK_NAMES:
        assert bottg.BOOKS_META[name]["lines"] > 1000, name


def test_every_book_reads():
    for name in BOOK_NAMES:
        lines = bottg.get_book(name)
        assert len(lines) > 1000, name


def test_book_names_are_parsed():
    assert bottg.parse_book_name("fizika-9.pdf") == ("fizika", "9")
    assert bottg.parse_book_name("informatika-8.pdf") == ("informatika", "8")
    assert bottg.book_label("fizika-9.pdf") == "Физика 9"
    assert bottg.book_subject("algebra-10.pdf") == "Алгебра"
    assert bottg.book_class("fizika-11.pdf") == 11
    assert bottg.book_short_label("informatika-8.pdf")


def test_book_order_groups_by_subject():
    order = bottg.book_order()
    assert len(order) == 22
    assert order == bottg.book_order()
    rank = {"fizika": 0, "informatika": 1, "algebra": 2, "geometriya": 3, "matem": 4}
    ranks = [rank[bottg.parse_book_name(n)[0]] for n in order]
    assert ranks == sorted(ranks)
    for i, name in enumerate(order):
        assert bottg.book_by_index(i) == name
    assert bottg.book_by_index(-1) is None
    assert bottg.book_by_index(999) is None


# ---------- 3. Параграфы ----------

def test_paragraph_numbers_have_no_gaps():
    for name, paras in PARAS.items():
        nums = sorted(int(p["num"]) for p in paras)
        assert nums == list(range(1, len(nums) + 1)), name


def test_every_paragraph_has_a_title():
    for name, paras in PARAS.items():
        for p in paras:
            title = str(p.get("title") or "").strip()
            assert title, f"{name} §{p['num']}: пустое название"
            assert len(title) >= 3, f"{name} §{p['num']}: слишком короткое {title!r}"


def test_titles_have_no_page_numbers_or_subsections():
    """В названии не должно быть номера страницы, подпункта или выноски."""
    for name, paras in PARAS.items():
        for p in paras:
            title = str(p.get("title") or "")
            num = int(p["num"])
            # номер страницы в конце названия - только если это не степень
            if re.search(r"\s\d{2,4}$", title):
                assert "=" in title or "≠" in title, f"{name} §{num}: {title!r}"
            # подпункт вида "1.1." внутри названия
            assert not re.search(r"(?<![\d])\d{1,2}\s*\.\s*\d{1,2}\s*\.?", title), \
                f"{name} §{num}: {title!r}"
            # точечные выноски содержания
            assert not re.search(r"(?:\.\s*){3,}", title), f"{name} §{num}: {title!r}"
            # знак § внутри названия
            assert "§" not in title, f"{name} §{num}: {title!r}"
            # название не начинается с номера
            assert not re.match(r"^\d{1,2}\s*[.)]", title), f"{name} §{num}: {title!r}"


def test_titles_are_not_body_text():
    """Название параграфа - это название, а не кусок текста учебника."""
    for name, paras in PARAS.items():
        for p in paras:
            title = str(p.get("title") or "")
            assert len(title) <= 140, f"{name} §{p['num']}: слишком длинное {title!r}"
            # начало списка ответов из книги ответов
            assert not re.match(r"^\d{1,4}\s*\.", title), f"{name} §{p['num']}: {title!r}"
            assert not re.match(r"^[абвг]\)\s", title), f"{name} §{p['num']}: {title!r}"
            # название не начинается со строчной буквы и не состоит из цифр
            assert title[:1].isupper() or title[:1].isdigit() or title[:1] in "\"«(«", \
                f"{name} §{p['num']}: {title!r}"


def test_paragraph_text_starts_with_its_heading():
    for name, paras in PARAS.items():
        for p in paras:
            text = str(p.get("text") or "")
            num = int(p["num"])
            assert text.strip(), f"{name} §{num}: пустой текст"
            # первая строка текста - это заголовок параграфа
            first_line = text.strip().split("\n")[0]
            assert re.search(r"\d", first_line), \
                f"{name} §{num}: нет номера в первой строке {first_line[:60]!r}"


def test_paragraph_text_has_no_page_furniture():
    """В тексте параграфа не должно быть подвалов и бегущих заголовков."""
    for name, paras in PARAS.items():
        for p in paras:
            text = str(p.get("text") or "")
            assert "Правообладатель" not in text, f"{name} §{p['num']}: остался подвал"


def test_paragraph_does_not_contain_next_paragraph_heading():
    """Главная проверка: параграф не должен содержать заголовок следующего."""
    for name, paras in PARAS.items():
        for i, p in enumerate(paras):
            if i + 1 >= len(paras):
                continue
            text = str(p.get("text") or "")
            nxt = int(paras[i + 1]["num"])
            # заголовок следующего параграфа вида "§ 7. Название"
            pattern = re.compile(r"(?m)^\s*§\s*%d\s*[.\s]" % nxt)
            assert not pattern.search(text), \
                f"{name} §{p['num']}: в тексте есть заголовок § {nxt}"


def test_paragraph_has_no_next_chapter_start():
    """В тексте параграфа не должно быть начала новой главы."""
    for name, paras in PARAS.items():
        for p in paras:
            text = str(p.get("text") or "")
            assert "В этой главе вы узнаете" not in text, \
                f"{name} §{p['num']}: в тексте обзор новой главы"


def test_paragraph_has_no_examples_of_next_paragraph():
    """Примеры следующего параграфа («Пример 9.1») - тоже не наш текст."""
    for name, paras in PARAS.items():
        for i, p in enumerate(paras):
            if i + 1 >= len(paras):
                continue
            nxt = int(paras[i + 1]["num"])
            text = str(p.get("text") or "")
            pat = re.compile(r"(?m)^\s*Пример\w*\s*%d\s*[.\s]" % nxt)
            assert not pat.search(text), \
                f"{name} §{p['num']}: в тексте примеры § {nxt}"


def test_chapters_are_sensible():
    """У большинства параграфов должна быть глава, и она не подвал."""
    total = 0
    with_chapter = 0
    for name, paras in PARAS.items():
        for p in paras:
            total += 1
            chapter = str(p.get("chapter") or "").strip()
            if chapter:
                with_chapter += 1
                assert "Правообладатель" not in chapter, f"{name} §{p['num']}: {chapter!r}"
                assert not chapter.lower().startswith("глава "), \
                    f"{name} §{p['num']}: глава без названия {chapter!r}"
    assert with_chapter >= total * 0.95, f"главы у {with_chapter} из {total}"


# ---------- 4. Поиск ----------

def test_find_paragraph_by_number_and_subject():
    text, book = bottg.find_paragraph("Физика 9 класс § 7")
    assert book == "fizika-9.pdf"
    assert "§ 7" in text
    text, book = bottg.find_paragraph("10 класс, физика, § 25")
    assert book == "fizika-10.pdf"
    text, book = bottg.find_paragraph("алгебра 10 класс параграф 12")
    assert book == "algebra-10.pdf"
    assert "Формулы" in re.sub(r"\s+", " ", text)


def test_find_paragraph_without_math_is_empty():
    text, book = bottg.find_paragraph("какая погода в Минске")
    assert not text or not book


def test_paragraph_text_matches_info():
    info = bottg.paragraph_info("fizika-9.pdf", 7)
    assert info is not None
    assert bottg.paragraph_text("fizika-9.pdf", 7) == str(info["text"])
    assert bottg.paragraph_info("fizika-9.pdf", 999) is None


# ---------- 5. Клавиатуры и тексты ----------

def test_books_keyboard():
    kb = bottg.books_keyboard()
    assert kb and "inline_keyboard" in kb
    rows = kb["inline_keyboard"]
    assert len(rows) >= 8
    buttons = [b for row in rows for b in row]
    assert any(b["text"] == "Отмена" for b in buttons)
    for b in buttons:
        if b["text"] == "Отмена":
            continue
        assert b["callback_data"].startswith("bk:")


def test_paragraph_keyboard_paginates():
    kb = bottg.paragraph_keyboard("fizika-9.pdf", 0)
    assert kb and "inline_keyboard" in kb
    rows = kb["inline_keyboard"]
    nums = [b for row in rows for b in row if b["callback_data"].startswith("p:")]
    assert nums and len(nums) <= 12
    assert nums[0]["text"].startswith("§ ")
    assert any(b["text"] == "→" for row in rows for b in row)


def test_book_toc_text_lists_paragraphs_with_titles():
    text = bottg.book_toc_text("informatika-8.pdf")
    assert "§ 1" in text and "§ 26" in text
    assert "Оператор цикла" in text
    assert "Выбери параграф кнопкой ниже." in text


# ---------- 6. Состояние ----------

def test_state_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(state_store, "DB_PATH", tmp_path / "bottg.db")
    monkeypatch.setattr(state_store, "OLD_JSON", tmp_path / "bottg_state.json")
    monkeypatch.setattr(state_store, "_initialized", False)
    monkeypatch.setattr(state_store, "_last_clean", 0.0)
    state_store.init()
    bottg.state_set(4242, book="fizika-9.pdf", plan="текст", at=1, title="Заголовок")
    rec = bottg.state_get(4242)
    assert rec["book"] == "fizika-9.pdf"
    assert rec["plan"] == "текст"
    assert rec["title"] == "Заголовок"
    bottg.state_set(4242, plan=None)
    assert "plan" not in bottg.state_get(4242)
    assert bottg.state_get(4242)["book"] == "fizika-9.pdf"


def test_settings_persist(tmp_path, monkeypatch):
    monkeypatch.setattr(state_store, "DB_PATH", tmp_path / "bottg.db")
    monkeypatch.setattr(state_store, "OLD_JSON", tmp_path / "bottg_state.json")
    monkeypatch.setattr(state_store, "_initialized", False)
    monkeypatch.setattr(state_store, "_last_clean", 0.0)
    state_store.init()
    state_store.set_setting("model", "test-model")
    assert state_store.get_setting("model") == "test-model"
    assert state_store.get_setting("нет-такого") is None


# ---------- 7. Документ ----------

def test_make_docx_creates_file(tmp_path):
    path = tmp_path / "plan.docx"
    bottg.make_docx("Тема урока: Оператор цикла\nСкорость $v = s/t$ равна скорости.", str(path))
    assert path.exists() and path.stat().st_size > 5000
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
    assert "word/document.xml" in names


def test_make_docx_renders_formula_as_picture(tmp_path):
    path = tmp_path / "plan.docx"
    bottg.make_docx("Скорость $v = \\frac{s}{t}$", str(path))
    with zipfile.ZipFile(path) as z:
        media = [n for n in z.namelist() if n.startswith("word/media/")]
    assert media, "формула должна стать картинкой"


def test_make_docx_with_formulas_as_text(tmp_path):
    path = tmp_path / "plan.docx"
    bottg.make_docx("Скорость $v = \\frac{s}{t}$", str(path), formulas_as_text=True)
    with zipfile.ZipFile(path) as z:
        media = [n for n in z.namelist() if n.startswith("word/media/")]
        xml = z.read("word/document.xml").decode("utf-8")
    assert not media
    assert "frac" in xml


# ---------- 8. Заголовок документа ----------

def test_lesson_title_format():
    title = bottg.lesson_title("fizika-9.pdf", 7)
    assert title.startswith("Физика 9 класс.")
    assert "(§ 7)" in title
    assert "Графическое представление" in title


def test_lesson_title_without_book():
    assert bottg.lesson_title(None, None) == "План-конспект урока"
    assert bottg.lesson_title("fizika-9.pdf", None) == "Физика 9 класс"


def test_safe_filename():
    name = bottg.safe_filename('Физика/9: "класс" <тема>?')
    assert not set(name) & set('\\/:*?"<>|')
    assert name
    long = bottg.safe_filename("а" * 300)
    assert len(long) <= 120


# ---------- 9. Заглушки ----------

def test_placeholders_are_removed():
    text = ("Литература: учебник. Автор, год: [в учебнике не указано].\n"
            "Оборудование: доска [уточнить по учебнику].\n"
            "Домашнее задание: вопросы.\n")
    out = bottg._strip_placeholders(text)
    assert "в учебнике не указано" not in out.lower()
    assert "уточнить по учебнику" not in out.lower()
    assert "[" not in out


def test_prompt_does_not_ask_for_placeholders():
    """В промте не должно быть инструкций писать заглушки."""
    for bad in ("пиши честно «[в учебнике не указано]»",
                "pиши «[уточнить по учебнику]»",
                "замени на «[в учебнике не указано]»"):
        assert bad not in bottg.SYSTEM_PROMPT


# ---------- 10. Обработчики апдейтов (сеть замокана) ----------

def _offline(monkeypatch):
    """Отключает всю сеть: отправки собираются в словарь."""
    box = {"sent": [], "edited": [], "docs": [], "answered": []}
    monkeypatch.setattr(bottg, "ALLOWED_USERS", {111})
    monkeypatch.setattr(bottg, "send",
                        lambda chat_id, text, reply_markup=None: box["sent"].append((text, reply_markup)) or 1)
    monkeypatch.setattr(bottg, "edit_message",
                        lambda chat_id, mid, text, reply_markup=None: box["edited"].append(text) or True)
    monkeypatch.setattr(bottg, "answer_cb", lambda cb_id, text="": box["answered"].append(text) or True)
    monkeypatch.setattr(bottg, "send_doc",
                        lambda chat_id, path, caption, filename=None: box["docs"].append((caption, filename)))
    return box


def test_start_shows_books_keyboard(monkeypatch):
    box = _offline(monkeypatch)
    bottg.handle_update({
        "update_id": 2,
        "message": {"message_id": 2, "date": int(time.time()),
                    "chat": {"id": 111, "type": "private"},
                    "from": {"id": 111, "is_bot": False, "first_name": "Учитель"},
                    "text": "/start"},
    })
    assert box["sent"]
    assert box["sent"][0][1] and "inline_keyboard" in box["sent"][0][1]


def test_books_command_lists_books(monkeypatch):
    box = _offline(monkeypatch)
    bottg.handle_update({
        "update_id": 3,
        "message": {"message_id": 3, "date": int(time.time()),
                    "chat": {"id": 111, "type": "private"},
                    "from": {"id": 111, "is_bot": False, "first_name": "Учитель"},
                    "text": "/books"},
    })
    text = box["sent"][0][0]
    for name in BOOK_NAMES:
        assert bottg.book_label(name) in text


def test_choose_book_shows_paragraphs(monkeypatch):
    box = _offline(monkeypatch)
    idx = bottg.book_order().index("informatika-8.pdf")
    bottg.handle_callback_query({
        "id": "cb1", "from": {"id": 111, "is_bot": False, "first_name": "Учитель"},
        "chat_instance": "ci",
        "message": {"message_id": 5, "date": int(time.time()),
                    "chat": {"id": 111, "type": "private"}},
        "data": f"bk:{idx}",
    })
    assert box["edited"]
    assert "Оператор цикла" in box["edited"][0]


def test_choose_paragraph_makes_document_with_topic_title(monkeypatch, tmp_path):
    """Полный сценарий: выбор параграфа -> документ с подписью из темы урока."""
    box = _offline(monkeypatch)
    monkeypatch.setattr(bottg, "ask_model",
                        lambda request, system=None: "План-конспект\nТема урока: Оператор цикла")
    idx = bottg.book_order().index("informatika-8.pdf")
    bottg.handle_callback_query({
        "id": "cb2", "from": {"id": 111, "is_bot": False, "first_name": "Учитель"},
        "chat_instance": "ci",
        "message": {"message_id": 6, "date": int(time.time()),
                    "chat": {"id": 111, "type": "private"}},
        "data": f"p:{idx}:5",
    })
    assert box["docs"], "документ должен быть отправлен"
    caption, filename = box["docs"][0]
    assert caption.startswith("Информатика 8 класс.")
    assert "Оператор цикла" in caption
    assert "(§ 5)" in caption
    assert filename.endswith(".docx")
    assert "Информатика 8 класс" in filename


def test_plan_text_has_no_placeholders_in_document(monkeypatch, tmp_path):
    """Заглушки из ответа модели не попадают в документ."""
    box = _offline(monkeypatch)
    monkeypatch.setattr(bottg, "ask_model",
                        lambda request, system=None:
                            "Литература: учебник. Автор, год: [в учебнике не указано].")
    idx = bottg.book_order().index("informatika-8.pdf")
    bottg.handle_callback_query({
        "id": "cb3", "from": {"id": 111, "is_bot": False, "first_name": "Учитель"},
        "chat_instance": "ci",
        "message": {"message_id": 7, "date": int(time.time()),
                    "chat": {"id": 111, "type": "private"}},
        "data": f"p:{idx}:5",
    })
    rec = bottg.state_get(111)
    assert "в учебнике не указано" not in str(rec.get("plan") or "")


def test_presentation_prompt_uses_stored_title(monkeypatch):
    box = _offline(monkeypatch)
    monkeypatch.setattr(bottg, "ask_model", lambda request, system=None: "Промт для Кими")
    bottg.state_set(111, plan="текст плана", at=int(time.time()),
                    title="Физика 9 класс. Графики (§ 7)")
    bottg.make_presentation_prompt(111)
    assert box["docs"]
    caption, filename = box["docs"][0]
    assert "Физика 9 класс" in caption
    assert "Графики" in filename
