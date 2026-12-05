"""Шаги 4–6 плана docs/ai-fix-plan-2026-12.md: запреты, план чата, сверка с ТЗ, дубли групп, счётчики длины,
повторы чтения, длинный период отчёта."""

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app import ai_agent
from app.ai_agent import (
    MAX_SAME_READ,
    _LEN_COUNTER_RE,
    _ad_texts,
    _ban_guard,
    _repeated_read,
    clamp_period,
    duplicate_groups,
    parse_bans,
    plan_lines,
    standing_bans,
    tz_conflicts,
    tz_group_count,
)
from app.yandex import YandexError


def _ctx(facts):
    return SimpleNamespace(ws={"ai_facts": facts, "client_id": None}, chat_id=None, ws_id=None)


# --- Запреты ---------------------------------------------------------------------------------


def test_parse_bans_splits_and_dedupes():
    assert parse_bans("VPN, ВПН; обход\nvpn") == ["vpn", "впн", "обход"]
    assert parse_bans(["«Бесплатно»", ""]) == ["бесплатно"]
    assert parse_bans(None) == []


def test_standing_bans_from_memory():
    ctx = _ctx([{"key": "banned_words", "answer": "VPN, обход"}, {"key": "brand", "answer": "Толк"}])
    assert standing_bans(ctx) == ["vpn", "обход"]


def test_ad_texts_collects_titles_and_extras():
    args = {
        "ads": [{"title": "Быстрый VPN", "text": "Обход блокировок", "href": "https://vpn.example"}],
        "sitelinks": [{"title": "Цены", "description": "Тарифы"}],
        "callouts": ["Без логов", {"text": "24/7"}],
    }
    texts = _ad_texts(args)
    for t in ("Быстрый VPN", "Обход блокировок", "Цены", "Тарифы", "Без логов", "24/7"):
        assert t in texts
    assert "https://vpn.example" not in texts


def test_ban_guard_blocks_banned_word_forms():
    ctx = _ctx([{"key": "banned_words", "answer": "обход"}])
    with pytest.raises(YandexError):
        _ban_guard(ctx, "create_text_ad", {"title": "Сервис", "text": "Обходит блокировки"})
    _ban_guard(ctx, "create_text_ad", {"title": "Сервис", "text": "Надёжная защита"})
    _ban_guard(ctx, "get_ads", {"text": "обход"})  # чтение не проверяется


# --- План чата -------------------------------------------------------------------------------


def test_plan_lines_marks_done_steps():
    steps = [
        {"n": 1, "title": "Анализ поиска", "before": "", "after": ""},
        {"n": 2, "title": "Минус-слова", "before": "0", "after": "40"},
        {"n": 3, "title": "Не согласован"},
    ]
    lines = plan_lines(steps, [1, 2], {1}, goal="снизить CPA", comment="без ставок")
    text = "\n".join(lines)
    assert "снизить CPA" in text
    assert "1. Анализ поиска — сделано" in text
    assert "2. Минус-слова (0 → 40) — не сделано" in text
    assert "Не согласован" not in text
    assert "без ставок" in text
    assert plan_lines(steps, [], set()) == []


# --- Сверка с ТЗ -----------------------------------------------------------------------------


def test_tz_conflicts_search_only_vs_network():
    campaign = {"strategy": {"search": {"type": "WB_MAXIMUM_CONVERSION_RATE"}}}
    out = tz_conflicts("Показы только на поиске", campaign, "", True)
    assert any("только поиск" in x for x in out)


def test_tz_conflicts_registration_goal_missing():
    out = tz_conflicts("Цель — регистрация", {}, "Заявка", None)
    assert out and "регистрация" in out[0]
    assert tz_conflicts("Цель — регистрация", {}, "Регистрация на сайте", None) == []


def test_tz_group_count():
    assert tz_group_count("Сделай 3 группы по городам") == 3
    assert tz_group_count("одну группу") == 1
    assert tz_group_count("группы как обычно") is None


# --- Дубли групп -----------------------------------------------------------------------------


def test_duplicate_groups_by_name_and_phrases():
    groups = [
        {"name": "Москва", "keywords": [{"text": "купить vpn"}, {"text": "vpn сервис"}]},
        {"name": " москва ", "keywords": [{"text": "другое"}]},
        {"name": "Питер", "keywords": [{"text": "vpn сервис"}, {"text": "купить vpn"}]},
        {"name": "Казань", "keywords": [{"text": "vpn казань"}]},
    ]
    out = duplicate_groups(groups)
    assert len(out) == 2
    assert "Казань" not in " ".join(out)


# --- Счётчики длины в ячейках ------------------------------------------------------------------


@pytest.mark.parametrize(
    "cell,expected",
    [
        ("Быстрый VPN (15/56)", "Быстрый VPN"),
        ("Без логов 9/25", "Без логов"),
        ("Текст [70/81 зн.]", "Текст"),
        ("Поддержка 24/7", "Поддержка 24/7"),
    ],
)
def test_len_counter_stripped(cell, expected):
    assert _LEN_COUNTER_RE.sub("", cell) == expected


# --- Повторы чтения --------------------------------------------------------------------------


def test_repeated_read_limit_and_reset(monkeypatch):
    monkeypatch.setattr(ai_agent, "READ_TOOLS", {"get_ads"} | set(ai_agent.READ_TOOLS))
    ctx = SimpleNamespace()
    args = {"campaign_row_id": 1}
    results = [_repeated_read(ctx, "get_ads", args) for _ in range(MAX_SAME_READ + 1)]
    assert results == [False] * MAX_SAME_READ + [True]
    assert _repeated_read(ctx, "get_ads", {"campaign_row_id": 2}) is False
    _repeated_read(ctx, "propose_items", {})
    assert _repeated_read(ctx, "get_ads", args) is False


# --- Длинный период --------------------------------------------------------------------------


def test_clamp_period_long_range():
    args, note = clamp_period({"date_from": "2000-01-01", "date_to": "2026-12-01"})
    assert args["date_to"] == "2026-12-01"
    d_from = date.fromisoformat(args["date_from"])
    assert (date(2026, 12, 1) - d_from).days + 1 == 366
    assert note


def test_clamp_period_short_range_untouched():
    src = {"date_from": "2026-11-01", "date_to": "2026-11-30"}
    assert clamp_period(src) == (src, "")
    assert clamp_period({}) == ({}, "")
    assert clamp_period({"date_from": "bad"}) == ({"date_from": "bad"}, "")


def test_clamp_period_open_end_uses_yesterday():
    args, note = clamp_period({"date_from": "2000-01-01"})
    assert note
    assert date.fromisoformat(args["date_to"]) <= date.today() + timedelta(days=1)
