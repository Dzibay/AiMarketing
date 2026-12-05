"""Сводка длинного чата и «Новый чат с итогами»: сжатие начала разговора, поиск по переписке (и в прошлом чате),
новый чат с итогами прошлого."""

import pytest

from app import ai, ai_agent
from app.yandex import YandexError
from tests.test_db_ai import _seed, _secret  # noqa: F401 — _secret: автофикстура


def _talk(db, chat_id, n, start=0):
    with db.connection() as conn:
        for i in range(start, start + n):
            ai_agent._insert_message(conn, chat_id, "user", f"Вопрос {i}: про бюджет кампании " + "в" * 300)
            ai_agent._insert_message(conn, chat_id, "assistant", f"Ответ {i}: " + "о" * 300)


def _fake_summary(text="Цель\nПродажи окон", facts=None):
    calls = []

    def fake(cfg, messages, **kw):
        calls.append((cfg, messages))
        return {"summary": text, "facts": facts or []}

    fake.calls = calls
    return fake


def test_compress_then_continue_and_search_chain(db, monkeypatch):
    s = _seed(db)
    user, ws, chat = s["user"], s["ws"], s["chat"]
    with db.connection() as conn:
        ai_agent._insert_message(conn, chat, "user", "Никогда не пиши слово «дешёвый» в объявлениях")
    _talk(db, chat, 30)

    # «Сжать сейчас»: начало — в сводку, указание маркетолога — в память фактов.
    fake = _fake_summary(facts=[{"key": "banned_words", "question": "Запреты", "answer": "без «дешёвый»"}])
    monkeypatch.setattr(ai, "complete_json", fake)
    monkeypatch.setattr(ai_agent, "SUMMARY_FORCE_KEEP_SHARE", 0.001)
    ai_agent.check_compressible(user, chat)
    res = ai_agent.compress_chat(user, chat, force=True)
    assert res["compressed"] and res["messages"] >= 4 and res["facts"] == 1
    assert fake.calls[0][0]["chat_id"] == chat
    got = ai_agent.get_chat(user, chat)["chat"]
    assert got["summary"]["text"].startswith("Цель") and got["summary"]["upto"]

    # «Новый чат с итогами»: новый чат того же проекта, сводка — первой запиской, старый не тронут.
    fake2 = _fake_summary("Итоги: продаём окна")
    monkeypatch.setattr(ai, "complete_json", fake2)
    ai_agent.check_continuable(user, chat)
    out = ai_agent.continue_chat(user, chat)
    new = out["chat"]
    assert new["id"] != chat and new["workspace_id"] == ws and new["parent_chat_id"] == chat
    assert new["summary"] == {"text": "Итоги: продаём окна", "upto": 0, "at": new["summary"]["at"]}
    assert new["title"] == "Продолжение чата"
    # В сводку пошла прежняя сводка и весь разговор после неё.
    prompt = fake2.calls[0][1][1]["content"]
    assert "Цель\nПродажи окон" in prompt and "Разговор, который нужно сжать" in prompt
    assert ai_agent.get_chat(user, chat)["chat"]["summary"]["text"].startswith("Цель")
    assert "Итоги прошлого чата" in ai_agent._summary_block(
        {**new, "summary": new["summary"]["text"], "summary_upto": 0, "summary_at": None}
    )

    # Поиск по переписке из нового чата находит дословно слова маркетолога из прошлого.
    found = ai_agent.search_chat_messages(new["id"], "слово дешёвый", "marketer")
    assert found and "дешёвый" in found[0]["text"] and found[0]["previous_chat"] is True
    assert ai_agent.search_chat_messages(chat, "дешёвый")[0].get("previous_chat") is None

    # Продолжение продолжения: цепочка, в новом пока нет реплик — переносится его сводка без вызова модели.
    calls_before = len(fake2.calls)
    third = ai_agent.continue_chat(user, new["id"])["chat"]
    assert len(fake2.calls) == calls_before and third["summary"]["text"] == "Итоги: продаём окна"
    assert ai_agent.search_chat_messages(third["id"], "дешёвый", "marketer")


def test_continue_refuses_empty_running_and_foreign(db, monkeypatch):
    s = _seed(db)
    user, chat = s["user"], s["chat"]
    with pytest.raises(YandexError) as err:
        ai_agent.check_continuable(user, chat)
    assert err.value.code == "args"
    _talk(db, chat, 1)
    with db.connection() as conn:
        conn.execute("UPDATE ai_chats SET status = 'running', updated_at = NOW() WHERE id = %s", (chat,))
    with pytest.raises(YandexError) as err:
        ai_agent.continue_chat(user, chat)
    assert err.value.code == "busy"

    from tests.dbutil import make_user

    stranger = make_user(db, email="other@example.com")
    with pytest.raises(YandexError):
        ai_agent.check_continuable(stranger, chat)


def test_search_does_not_cross_into_other_users_chats(db):
    s = _seed(db)
    user, chat = s["user"], s["chat"]
    from tests.dbutil import make_user

    stranger = make_user(db, email="other@example.com")
    other = ai_agent.create_chat(stranger, None)["id"]
    _talk(db, other, 1)
    # Даже если ссылка на чужой чат как-то оказалась в parent_chat_id — его реплик не видно.
    with db.connection() as conn:
        conn.execute("UPDATE ai_chats SET parent_chat_id = %s WHERE id = %s", (other, chat))
    assert ai_agent.search_chat_messages(chat, "бюджет кампании") == []


def test_history_dedupes_repeated_reads_of_past_turns(db):
    s = _seed(db)
    chat = s["chat"]
    call = lambda cid: [{"id": cid, "name": "list_campaigns", "arguments": "{}"}]  # noqa: E731
    with db.connection() as conn:
        for n in range(2):
            ai_agent._insert_message(conn, chat, "user", f"Покажи кампании {n}")
            ai_agent._insert_message(conn, chat, "assistant", "", tool_calls=call(f"c{n}"))
            ai_agent._insert_message(conn, chat, "tool", f'{{"items": "версия {n}"}}', tool_call_id=f"c{n}", tool_name="list_campaigns")
            ai_agent._insert_message(conn, chat, "assistant", f"Готово {n}")
        ai_agent._insert_message(conn, chat, "user", "А теперь?")
    tools = [m["content"] for m in ai_agent._history(chat, workspace_id=s["ws"]) if m["role"] == "tool"]
    assert tools[0] == ai_agent._SAME_READ and "версия 1" in tools[1]
