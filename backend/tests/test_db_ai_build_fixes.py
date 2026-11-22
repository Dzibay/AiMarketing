"""Правки по жалобе маркетолога (чат 62): несколько ключевых целей в брифе, автотаргетинг не фраза доски,
объявления — во всех группах, необязательные шаги пропускает только маркетолог, требования ТЗ — на каждом «Дальше»."""

import pytest

from app import ai_agent
from app.yandex import YandexError
from tests.test_db_ai import _pending, _seed, _start, _text, _turn
from tests.test_db_ai import _secret  # noqa: F401 — автофикстура
from tests.test_db_ai_board_brief import FORM, _brief
from tests.test_db_ai_build_memory import ADS, GOALS, KEYWORDS, _approve
from tests.test_db_ai_build_sync import CAMPAIGN, FakeDirect, _wizard

GOAL_ROWS = [{"goal_id": 101, "value_rub": 500}, {"goal_id": 202, "value_rub": 1500}]


def _stages(user, chat):
    return {st["key"]: st["status"] for st in ai_agent.get_chat(user, chat)["build"]["stages"]}


def _to_keywords(db, monkeypatch, keywords=KEYWORDS, requirements=None):
    s = _seed(db)
    user, chat = s["user"], s["chat"]
    direct = FakeDirect(db, s, monkeypatch)
    extra = {"campaign": CAMPAIGN}
    if requirements is not None:
        extra["requirements"] = requirements
    _start(user, chat, "Сделай кампанию на окна", monkeypatch, _wizard("goals", GOALS, **extra))
    _approve(user, chat)
    _turn(user, chat, monkeypatch, _wizard("analysis", [{"cells": ["Окна ПВХ", "12 000"]}]))
    _approve(user, chat)
    _turn(user, chat, monkeypatch, _wizard("keywords", keywords))
    _approve(user, chat)
    return s, direct


def test_multi_goal_brief_goes_to_the_draft(db, monkeypatch):
    user, chat = _brief(db, monkeypatch)
    # Одна цель и без бюджета — «Дальше» ждёт второй цели и бюджета.
    out = ai_agent.save_brief(
        user, chat, {**FORM, "weekly_budget_rub": None, "multi_goals": True, "priority_goals": GOAL_ROWS[:1]}
    )
    assert {"бюджет в неделю", "2 цели с ценностью от 0,3 ₽"} <= set(out["build"]["brief"]["missing"])

    out = ai_agent.save_brief(user, chat, {**FORM, "multi_goals": True, "priority_goals": GOAL_ROWS})
    form = out["build"]["brief"]
    assert form["missing"] == [] and form["form"]["multi_goals"] is True
    assert form["form"]["priority_goals"] == GOAL_ROWS
    camp = _pending(user, chat, "propose_items")["args"]["campaign"]
    assert camp["strategy"]["search"] == "PAY_FOR_CONVERSION_MULTIPLE_GOALS"
    assert camp["strategy"]["weekly_budget_rub"] == 7000 and "goal_id" not in camp["strategy"]
    assert camp["priority_goals"] == GOAL_ROWS


def test_leaving_multi_goals_drops_them(db, monkeypatch):
    user, chat = _brief(db, monkeypatch)
    ai_agent.save_brief(user, chat, {**FORM, "multi_goals": True, "priority_goals": GOAL_ROWS})
    out = ai_agent.save_brief(user, chat, {**FORM, "multi_goals": False, "priority_goals": GOAL_ROWS})
    camp = _pending(user, chat, "propose_items")["args"]["campaign"]
    assert out["build"]["brief"]["form"]["multi_goals"] is False
    assert not camp.get("priority_goals") and camp["strategy"]["search"] == "WB_MAXIMUM_CLICKS"


def test_ai_brief_with_multi_goal_strategy_reaches_the_draft(db, monkeypatch):
    s = _seed(db)
    user, chat = s["user"], s["chat"]
    direct = FakeDirect(db, s, monkeypatch)
    campaign = {
        **CAMPAIGN,
        "strategy": {"search": "PAY_FOR_CONVERSION_MULTIPLE_GOALS", "network": "SERVING_OFF", "weekly_budget_rub": 7000},
        "priority_goals": GOAL_ROWS,
    }
    _start(user, chat, "Сделай кампанию на окна", monkeypatch, _wizard("goals", GOALS, campaign=campaign))
    assert _pending(user, chat, "propose_items")["args"]["campaign"]["priority_goals"] == GOAL_ROWS
    _approve(user, chat)
    _turn(user, chat, monkeypatch, _text("Черновик создан."))
    assert direct.tools() == ["create_campaign"]
    assert direct.calls[0][1]["priority_goals"] == GOAL_ROWS


def test_autotargeting_is_not_a_board_phrase(db, monkeypatch):
    s, direct = _to_keywords(db, monkeypatch)
    user, chat = s["user"], s["chat"]
    _turn(user, chat, monkeypatch, _wizard("ads", ADS))
    with db.connection() as conn:
        group = conn.execute("SELECT id FROM direct_adgroups WHERE campaign_row_id = %s", (direct.campaign,)).fetchone()["id"]
        auto = conn.execute(
            "INSERT INTO direct_keywords (user_id, account_id, adgroup_row_id, keyword_id, keyword, state) "
            "VALUES (%s, %s, %s, 5, '---autotargeting', 'ON') RETURNING id",
            (user, s["acc"], group),
        ).fetchone()["id"]
    [board_group] = ai_agent.get_chat(user, chat)["build"]["groups"]
    assert "---autotargeting" not in [k["text"] for k in board_group["keywords"]]
    _approve(user, chat)
    _turn(user, chat, monkeypatch, _text("Объявления записаны."))
    assert all(auto not in c[1] for c in direct.calls if c[0].startswith("keywords_"))
    with db.connection() as conn:
        assert conn.execute("SELECT 1 FROM direct_keywords WHERE id = %s", (auto,)).fetchone()


def test_ads_stage_is_partial_without_an_ad_in_every_group(db, monkeypatch):
    keywords = KEYWORDS + [{"section": "Окна в рассрочку", "cells": ["окна в кредит", "300"]}]
    s, _direct = _to_keywords(db, monkeypatch, keywords)
    user, chat = s["user"], s["chat"]
    _turn(user, chat, monkeypatch, _wizard("ads", ADS))
    _approve(user, chat)
    ads = next(st for st in ai_agent.get_chat(user, chat)["build"]["stages"] if st["key"] == "ads")
    assert ads["status"] == "partial" and ads["missing_groups"] == ["Окна в рассрочку"]
    fake, _ = _turn(user, chat, monkeypatch, _text("Готовлю объявление для второй группы."))
    assert "Окна в рассрочку" in fake.notes[0]


def test_optional_steps_wait_for_the_marketer(db, monkeypatch):
    s, _direct = _to_keywords(db, monkeypatch)
    user, chat = s["user"], s["chat"]
    _turn(user, chat, monkeypatch, _wizard("ads", ADS))
    _approve(user, chat)
    _turn(user, chat, monkeypatch, _wizard("settings", [{"kind": "setting", "cells": ["Бюджет", "3 500 ₽/нед"]}]))
    # ИИ сразу перешёл к настройкам — картинки и расширения сами не пропускаются.
    stages = _stages(user, chat)
    assert stages["images"] == "todo" and stages["extras"] == "todo"
    with pytest.raises(YandexError):
        ai_agent.skip_stage(user, chat, "ads")  # обязательный шаг не пропустить
    out = ai_agent.skip_stage(user, chat, "images")
    assert {st["key"]: st["status"] for st in out["build"]["stages"]}["images"] == "skipped"
    assert _stages(user, chat)["extras"] == "todo"


def test_requirements_are_checked_on_next(db, monkeypatch):
    s, _direct = _to_keywords(db, monkeypatch, requirements={"titles": 2})
    user, chat = s["user"], s["chat"]
    _turn(user, chat, monkeypatch, _wizard("ads", ADS))
    table = _pending(user, chat, "propose_items")
    with pytest.raises(YandexError) as err:
        ai_agent.decide_items(user, table["id"], rows=[r["n"] for r in table["args"]["rows"]])
    assert "Не выполнены требования ТЗ" in err.value.message
