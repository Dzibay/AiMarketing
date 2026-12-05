"""Исправления по чатам 130–152: расширения по группам, метки из ТЗ, отказ по политике контента, тихий ход."""

import pytest

from app import ai, ai_agent, links
from app.yandex import YandexError
from tests.test_ai_fallback_unit import CFG, OK, PING, _clean, _provider  # noqa: F401

POLICY = {"error": {"message": "Input was rejected by the content policy filter"}}


# --- Этап «Ссылка и расширения» ---

BUILD = {"groups": [{"name": "Брендовые"}, {"name": "Конкуренты"}]}


def test_extras_split_by_group_names_are_rejected():
    rows = [
        {"section": "Брендовые", "cells": ["Доставка", "https://site.ru/d"]},
        {"section": "Брендовые", "cells": ["Гарантия", "https://site.ru/g"]},
    ]
    with pytest.raises(YandexError) as err:
        ai_agent._check_extra_sections(BUILD, rows)
    assert err.value.code == "args" and "Брендовые" in err.value.message


def test_extras_in_proper_sections_pass():
    rows = [
        {"section": "Быстрые ссылки", "cells": ["Доставка", "https://site.ru/d", "Быстро"]},
        {"section": "Уточнения", "cells": ["Гарантия 2 года"]},
        {"section": "Ссылка", "cells": ["Ссылка объявления", "https://site.ru/?ref=1"]},
    ]
    ai_agent._check_extra_sections(BUILD, rows)


# --- Метки из ТЗ ---

T = links.parse_template("https://site.ru/?ref=Yandex&utm_source=yandex&utm_campaign={campaign_id}")


def test_with_own_replaces_template_tags_and_adds_new():
    t = links.with_own(T, {"utm_source": "direct", "utm_content": "tz", "ref": "A1"})
    assert dict(t["ad_params"]) == {"ref": "A1"}
    assert dict(t["tracking"]) == {"utm_source": "direct", "utm_campaign": "{campaign_id}", "utm_content": "tz"}
    assert links.with_own(T, {"ref": None}) is T


def test_given_tracking_takes_tags_of_template_site_only():
    href = "https://www.site.ru/p?ref=B&utm_source=tz&utm_medium=cpc"
    assert links.given_tracking(href, T) == {"utm_source": "tz", "utm_medium": "cpc"}
    assert links.given_tracking("https://other.ru/?utm_source=tz", T) == {}


def test_own_values_drop_tags_equal_to_template():
    assert links.own_values(T, {"utm_source": "yandex", "utm_medium": "cpc"}) == {"utm_source": None, "utm_medium": "cpc"}


# --- Отказ по политике контента ---

def test_content_refusal_is_named_not_down():
    assert ai.content_refusal("ai-error", "400: Request blocked by content policy")
    assert not ai.content_refusal("ai-error", "500 internal error")
    text, kind = ai.human_error("ai-content", "blocked")
    assert text == ai.ERROR_CONTENT and kind == "long"
    assert ai.human_error("ai-content", "blocked", chat=False) == (ai.ERROR_CONTENT, "down")


def test_content_refusal_falls_back_to_reserve_model(monkeypatch):
    calls = _provider(monkeypatch, {"m": (400, POLICY), "f": (200, OK)})
    assert ai.complete(CFG, PING)["content"] == "готов" and calls == ["m", "f"]


def test_content_refusal_of_all_models_is_ai_content(monkeypatch):
    _provider(monkeypatch, {"m": (400, POLICY), "f": (400, POLICY)})
    with pytest.raises(YandexError) as err:
        ai.complete(CFG, PING)
    assert err.value.code == "ai-content"


# --- Тихий ход ---

def _r(role, content=""):
    return {"role": role, "content": content}


def test_silent_rows_look_only_after_last_tool():
    assert ai_agent._silent_rows([_r("assistant", "Смотрю"), _r("tool", "{}")])
    assert ai_agent._silent_rows([_r("assistant", "Смотрю"), _r("tool"), _r("assistant", "  ")])
    assert not ai_agent._silent_rows([_r("tool"), _r("assistant", "Готово")])
    assert not ai_agent._silent_rows([_r("assistant", "Ответ без инструментов")])
