"""Пустых ответов нет (docs/board-plan.md, пункт 7): ход кончился без текста — просим модель дописать ответ,
потом ещё раз без инструментов (только текст); не дописала — сервис пишет итог сам. В сборке — какой шаг согласован и какой следующий,
с кнопкой-подсказкой; вне сборки — что ИИ смотрел."""

import json

from app import actions, ai_agent
from app.yandex import YandexError
from tests.test_db_ai import _call, _pending, _seed, _start, _suggest, _text, _turn
from tests.test_db_ai import _secret  # noqa: F401 — автофикстура
from tests.test_db_ai_build_memory import GOALS, _approve
from tests.test_db_ai_build_sync import CAMPAIGN, FakeDirect, _wizard

EMPTY = {"content": "", "tool_calls": []}


def _last(user, chat):
    return [m for m in ai_agent.get_chat(user, chat)["messages"] if m["role"] == "assistant"][-1]


def test_empty_answer_after_reads_gets_a_summary(db, monkeypatch):
    s = _seed(db)
    # Модель молчит и после просьбы дописать, и без инструментов — итог пишет сервис.
    fake, out = _start(
        s["user"], s["chat"], "Как дела у кампаний?", monkeypatch, _call("list_campaigns", {}), EMPTY, EMPTY, EMPTY
    )
    assert out["status"] == "idle" and len(fake.calls) == 4
    assert fake.calls[2][-1] == {"role": "user", "content": ai_agent.EMPTY_TURN_NUDGE}
    assert fake.calls[3][-1] == {"role": "user", "content": ai_agent.EMPTY_TURN_FORCE}
    assert [c.get("tool_choice") for c in fake.cfgs] == [None, None, None, "none"]
    last = _last(s["user"], s["chat"])
    assert last["content"].startswith("Посмотрел данные (1 источник), но ответ не написал.")
    assert last["followups"] == ["Ответь по тому, что посмотрел"]


def test_text_in_the_turn_means_no_summary(db, monkeypatch):
    s = _seed(db)
    _start(s["user"], s["chat"], "Как дела?", monkeypatch, _text("Всё хорошо."), EMPTY)
    messages = [m for m in ai_agent.get_chat(s["user"], s["chat"])["messages"] if m["role"] == "assistant"]
    assert [m["content"] for m in messages] == ["Всё хорошо."]


def test_build_turn_without_text_names_the_next_step(db, monkeypatch):
    s = _seed(db)
    user, chat = s["user"], s["chat"]
    FakeDirect(db, s, monkeypatch)
    _start(user, chat, "Сделай кампанию на окна", monkeypatch, _wizard("goals", GOALS, campaign=CAMPAIGN))
    _approve(user, chat)
    # После «Дальше» сервис пишет черновик, а модель молча заканчивает ход — без таблицы шага «Анализ».
    _turn(user, chat, monkeypatch, EMPTY, EMPTY, EMPTY)
    last = _last(user, chat)
    assert last["content"] == (
        "Готово: шаг «Цели» согласован и записан в черновик. "
        "Следующий шаг — «Анализ»: ИИ подготовит его по кнопке ниже."
    )
    assert last["followups"] == ["Подготовь шаг «Анализ»"]


def test_empty_answer_is_asked_to_be_written_once(db, monkeypatch):
    s = _seed(db)
    user, chat = s["user"], s["chat"]
    # Одни подсказки без текста (частый ответ «думающих» моделей) — просим дописать, и ответ появляется.
    fake, out = _start(
        user, chat, "Как дела у кампаний?", monkeypatch,
        _call("list_campaigns", {}), _suggest(["Покажи по дням"]), _text("Обе кампании идут ровно."),
    )
    assert out["status"] == "idle" and len(fake.calls) == 3
    assert fake.calls[2][-1]["content"] == ai_agent.EMPTY_TURN_NUDGE
    last = _last(user, chat)
    assert last["content"] == "Обе кампании идут ровно." and last["followups"] == ["Покажи по дням"]
    # Просьба — только в запросе: в чате её нет, и следующий ход её не видит.
    messages = ai_agent.get_chat(user, chat)["messages"]
    assert not any(m["content"] == ai_agent.EMPTY_TURN_NUDGE for m in messages)
    fake, _ = _start(user, chat, "А по дням?", monkeypatch, _text("По дням ровно."))
    assert not any(m.get("content") == ai_agent.EMPTY_TURN_NUDGE for m in fake.calls[0])


def test_second_empty_answer_is_asked_without_tools(db, monkeypatch):
    """Чат 153: после чтений и блоков show модель дважды вернула одни подсказки. Третий запрос — без инструментов
    (tool_choice=none): модели остаётся только написать текст."""
    s = _seed(db)
    user, chat = s["user"], s["chat"]
    fake, out = _start(
        user, chat, "Сделай разбор проекта", monkeypatch,
        _call("list_campaigns", {}), _suggest(["Разбери спад"]), _suggest(["Разбери спад"]), _text("Бренд затухает."),
    )
    assert out["status"] == "idle" and len(fake.calls) == 4
    assert fake.cfgs[3]["tool_choice"] == "none" and fake.calls[3][-1]["content"] == ai_agent.EMPTY_TURN_FORCE
    last = _last(user, chat)
    assert last["content"] == "Бренд затухает." and last["followups"] == ["Разбери спад"]
    assert not any(m["content"] == ai_agent.EMPTY_TURN_FORCE for m in ai_agent.get_chat(user, chat)["messages"])


def test_empty_answer_after_actions_names_them(db, monkeypatch):
    """Объявления и расширения создавались, а итог говорил «Посмотрел данные (2 источника)» (чаты 109, 118):
    сделанное в кабинете называется списком, упавшее — отдельно."""
    s = _seed(db)
    user, chat = s["user"], s["chat"]
    monkeypatch.setattr(actions, "bulk_campaign_action", lambda user_id, **kw: {"ok": 1})
    pause = {"campaign_row_ids": [s["search"]], "action": "pause", "reason": "дорого"}
    _start(user, chat, "Останови Поиск", monkeypatch, _call("list_campaigns", {}, "l1"), _call("campaigns_action", pause))
    ai_agent.decide_action(user, _pending(user, chat, "campaigns_action")["id"], approve=True)
    _turn(user, chat, monkeypatch, EMPTY, EMPTY, EMPTY)
    last = _last(user, chat)
    assert last["content"] == (
        "Сделано (1 действие):\n- Остановить: «Поиск»\n\nИтог ИИ не дописал — проверьте результат в карточках выше."
    )
    assert last["followups"] == ["Подведи итог сделанного"]

    # Упавшее действие — отдельным списком; длинный список — первые три и «ещё N».
    def fail(user_id, **kw):
        raise YandexError("direct", "Директ не принял")

    monkeypatch.setattr(actions, "bulk_campaign_action", fail)
    step = {"content": "", "tool_calls": [
        {"id": f"p{n}", "name": "campaigns_action", "arguments": json.dumps(pause)} for n in range(5)
    ]}
    _start(user, chat, "Останови Поиск ещё раз", monkeypatch, step)
    for card in [a for a in ai_agent.get_chat(user, chat)["actions"] if a["status"] == "pending"]:
        ai_agent.decide_action(user, card["id"], approve=True)
    _turn(user, chat, monkeypatch, EMPTY, EMPTY, EMPTY)
    content = _last(user, chat)["content"]
    assert content.startswith("Не получилось:\n- Остановить: «Поиск»\n- Остановить: «Поиск»\n- Остановить: «Поиск»\n- и ещё 2")
    assert "Сделано" not in content
