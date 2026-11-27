"""Правки по чатам клиента 95–97: пустой extras не снимает быстрые ссылки у всей кампании, таблица вне сборки
записывается действиями, check_links говорит, что проверил. Вопрос о ref — tests/test_db_ai_links.py,
пустые ходы — tests/test_db_ai_empty_turn.py."""

import json

from app import ai_agent, links
from tests.test_db_ai import _call, _pending, _seed, _start, _text, _turn
from tests.test_db_ai import _secret  # noqa: F401 — автофикстура
from tests.test_db_ai_build_memory import GOALS, _approve, _reply
from tests.test_db_ai_build_sync import CAMPAIGN, FakeDirect, _wizard
from tests.test_db_ai_bulk_extras import _direct, _extras
from tests.test_db_ai_links import TEMPLATE, _links_seed, _open


def test_empty_extras_list_needs_an_explicit_clear(db, monkeypatch):
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    direct = _direct(monkeypatch)
    search = s["search"]
    wrong = [
        # «Заменить адреса быстрых ссылок» модель передала пустым списком — и сняла их у 18 объявлений (чат 96).
        ({"campaign_row_id": search, "extras": {"sitelinks": []}}, "Пустой extras.sitelinks убрал бы быстрые ссылки"),
        ({"campaign_row_id": search, "extras": _extras(), "clear": ["sitelinks"]}, "либо новый набор в extras, либо clear"),
        ({"campaign_row_id": search, "clear": ["titles"]}, "clear — список из sitelinks, callouts, image_hashes"),
    ]
    for n, (args, error) in enumerate(wrong):
        fake, out = _start(
            user, chat, "Замени адреса быстрых ссылок", monkeypatch, _call("set_ads_extras", args, f"c{n}"), _text("Не вышло.")
        )
        told = json.loads(fake.calls[1][-1]["content"])
        assert told["ok"] is False and error in told["error"], (n, told)
        assert out["status"] == "idle"
    assert not _open(user, chat, "set_ads_extras") and not direct.log

    # Маркетолог прямо просил убрать быстрые ссылки — clear, и в карточке это видно.
    clear = {"campaign_row_id": search, "clear": ["sitelinks"]}
    _start(user, chat, "Убери быстрые ссылки в Поиске", monkeypatch, _call("set_ads_extras", clear, "c9"))
    card = _pending(user, chat, "set_ads_extras")
    assert card["args"]["extras"] == {"sitelinks": []} and "clear" not in card["args"]
    assert card["summary"] == "Расширения (быстрые ссылки) — 2 объявлениям кампании «Поиск»"


def test_table_outside_a_build_is_written_by_actions(db, monkeypatch):
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    rows = [
        {"section": "Окна", "kind": "title", "cells": ["Окна от завода"]},
        {"section": "Окна", "kind": "text", "cells": ["Замер в день заказа"]},
    ]
    _start(user, chat, "Предложи объявления для Поиска", monkeypatch, _call("propose_items", {"stage": "ads", "rows": rows}))
    table = _pending(user, chat, "propose_items")
    ai_agent.decide_items(user, table["id"], rows=[1, 2])
    fake, _ = _turn(user, chat, monkeypatch, _text("Создаю объявление."))
    note = _reply(fake, 0)["note"]
    # Таблица ничего не записала: модель должна создать согласованное, а не идти к следующей таблице (чат 97).
    assert "create_text_ad" in note and "Следующий этап" not in note


def test_table_inside_a_build_goes_to_the_next_stage(db, monkeypatch):
    s = _seed(db)
    user, chat = s["user"], s["chat"]
    FakeDirect(db, s, monkeypatch)
    _start(user, chat, "Сделай кампанию на окна", monkeypatch, _wizard("goals", GOALS, campaign=CAMPAIGN))
    _approve(user, chat)
    fake, _ = _turn(user, chat, monkeypatch, _text("Готовлю анализ."))
    note = _reply(fake, 0)["note"]
    assert "Следующий этап — новой таблицей propose_items" in note and "create_text_ad" not in note


def test_check_links_says_what_was_checked(db, monkeypatch):
    s = _links_seed(db)
    assert links.workspace_link_issues(s["user"], s["ws"])["checked"] == 2
    ctx = ai_agent.Context(s["user"], s["ws"])
    clean = {"configured": True, "template": TEMPLATE, "campaigns": [], "bad": 0, "unknown": 0, "checked": 2}
    # Пустой список кампаний модель читала как «кампаний нет» (чат 95).
    monkeypatch.setattr(links, "workspace_link_issues", lambda *a: dict(clean))
    assert ai_agent._t_links(ctx, {})["note"].startswith("Проверено кампаний: 2 — ссылки у всех по шаблону")
    monkeypatch.setattr(links, "workspace_link_issues", lambda *a: {**clean, "checked": 0})
    assert ai_agent._t_links(ctx, {})["note"].startswith("Проверять нечего")
