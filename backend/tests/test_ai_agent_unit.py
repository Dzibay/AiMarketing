"""ИИ-ассистент без БД и модели: перезапуск копией, системные правила, запомненные ответы."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app import actions, ai_agent
from app.workspaces import SCHEME_FACT, fact_key, normalize_ai_access, normalize_ai_facts
from app.yandex import YandexError

SOURCE = {"id": 7, "name": "Поиск Москва", "state": "ON", "status": "ACCEPTED", "account_id": 3}


class FakeContext:
    """Context без БД: проект из словаря и одна кампания в нём."""
    general = False  # чат проекта, не общий

    def __init__(self, ws: dict | None = None):
        self.user_id = 1
        self.ws_id = 2
        self.ws = {"name": "Окна", "counter_id": 555, "accounts": [], "campaigns_count": 1, **(ws or {})}
        self.access = normalize_ai_access(self.ws.get("ai_access"))
        self.chat_id = None

    def campaign(self, campaign_row_id: int) -> dict:
        if campaign_row_id != SOURCE["id"]:
            raise YandexError("scope", f"Кампании [{campaign_row_id}] не входят в этот проект")
        return SOURCE


@pytest.fixture
def direct(monkeypatch):
    """Копия, модерация и пауза без Директа; calls — что ушло бы в Директ."""
    fake = SimpleNamespace(
        calls=[],
        copy_status="ok",
        moderation={"drafts": 2, "sent": 2, "errors": [], "status": "ok"},
        pause_error=None,
    )

    def duplicate(user_id, row_id, *, name=None, workspace_id=None, **kw):
        fake.calls.append(("copy", row_id, name, workspace_id))
        return {"campaign": {"id": 70, "name": name or f"{SOURCE['name']} (копия)"}, "groups": 1, "keywords": 5,
                "autotargeting": 0, "ads": 2, "warnings": [], "status": fake.copy_status}

    def moderate(user_id, row_id):
        fake.calls.append(("moderate", row_id))
        if isinstance(fake.moderation, Exception):
            raise fake.moderation
        return fake.moderation

    def bulk(user_id, *, campaign_ids, action, workspace_id=None, **kw):
        fake.calls.append((action, campaign_ids, workspace_id))
        if fake.pause_error:
            raise fake.pause_error
        return {"status": "ok"}

    monkeypatch.setattr(actions, "duplicate_campaign", duplicate)
    monkeypatch.setattr(actions, "moderate_campaign", moderate)
    monkeypatch.setattr(actions, "bulk_campaign_action", bulk)
    return fake


@pytest.mark.parametrize(
    "value, expected",
    [(None, True), ("", True), (True, True), (1, True), ("true", True), ("да", True),
     (False, False), (0, False), ("false", False), ("0", False), ("no", False), (" Нет ", False)],
)
def test_bool_arg(value, expected):
    assert ai_agent._bool({"flag": value}, "flag", True) is expected


def test_bool_arg_missing_uses_default():
    assert ai_agent._bool({}, "flag", False) is False


def test_restart_plan_lists_steps_and_categories():
    ctx = FakeContext()
    plan = ai_agent._p_restart(ctx, {"campaign_row_id": 7})
    assert plan.summary == (
        "Перезапуск «Поиск Москва» копией: копия «Поиск Москва (копия)» в том же кабинете → на модерацию"
        " → оригинал на паузу"
    )
    assert plan.categories == ["campaigns", "pause_resume"]

    keep = ai_agent._p_restart(ctx, {"campaign_row_id": 7, "name": "Поиск Москва 2", "pause_source": False})
    assert "копия «Поиск Москва 2»" in keep.summary
    assert keep.summary.endswith("на модерацию, оригинал работает")
    assert keep.categories == ["campaigns"]  # без паузы оригинала — категория «пауза» не нужна


def test_restart_foreign_campaign_is_refused(direct):
    with pytest.raises(YandexError):
        ai_agent._x_restart(FakeContext(), {"campaign_row_id": 8})
    assert direct.calls == []


def test_restart_pauses_source_after_copy_went_to_moderation(direct):
    out = ai_agent._x_restart(FakeContext(), {"campaign_row_id": 7})
    assert direct.calls == [("copy", 7, None, 2), ("moderate", 70), ("pause", [7], 2)]
    assert out["source_paused"] is True
    assert out["copy"] == {"campaign_row_id": 70, "name": "Поиск Москва (копия)", "status": "ok",
                           "groups": 1, "keywords": 5, "ads": 2}
    assert "note" not in out


@pytest.mark.parametrize("broken", ["partial_copy", "nothing_sent", "moderation_error"])
def test_restart_keeps_source_running_when_copy_is_not_ready(direct, broken):
    """Без готовой копии оригинал не останавливаем — иначе кампания осталась бы совсем без показов."""
    if broken == "partial_copy":
        direct.copy_status = "partial"
    elif broken == "nothing_sent":
        direct.moderation = {"drafts": 0, "sent": 0, "errors": [], "status": "ok"}
    else:
        direct.moderation = YandexError("direct", "Объявления не отправлены")
    out = ai_agent._x_restart(FakeContext(), {"campaign_row_id": 7})
    assert [call[0] for call in direct.calls] == ["copy", "moderate"]
    assert out["source_paused"] is False
    assert out["note"].startswith("Оригинал не остановлен")
    if broken == "moderation_error":
        assert out["moderation"] == {"status": "error", "error": "Объявления не отправлены"}


def test_restart_without_pause_leaves_source_alone(direct):
    out = ai_agent._x_restart(FakeContext(), {"campaign_row_id": 7, "name": " Поиск 2 ", "pause_source": "false"})
    assert direct.calls == [("copy", 7, "Поиск 2", 2), ("moderate", 70)]
    assert out["source_paused"] is False
    assert out["note"] == "Оригинал работает — остановите его, когда копия пройдёт модерацию"


def test_restart_reports_failed_pause(direct):
    direct.pause_error = YandexError("direct", "Кампания в архиве")
    out = ai_agent._x_restart(FakeContext(), {"campaign_row_id": 7})
    assert out["source_paused"] is False
    assert out["note"] == "Оригинал не остановлен: Кампания в архиве"


def test_every_tool_has_schema_and_label():
    schemas = {tool["function"]["name"] for tool in ai_agent.TOOLS}
    assert schemas == (
        set(ai_agent.READ_TOOLS)
        | set(ai_agent.WRITE_TOOLS)
        | set(ai_agent.ASK_TOOLS)
        | ai_agent.SERVICE_TOOLS
        | {ai_agent.SHOW_TOOL}
    )
    assert set(ai_agent.WRITE_TOOLS) | set(ai_agent.ASK_TOOLS) <= set(ai_agent.TOOL_LABELS)
    assert ai_agent.SUGGEST_TOOL in ai_agent.GENERAL_TOOL_NAMES
    assert ai_agent.SHOW_TOOL in ai_agent.GENERAL_TOOL_NAMES and ai_agent.SHOW_TOOL in ai_agent.TOOL_LABELS


def test_followups_from_suggest_call():
    def call(items):
        return {"id": "s", "name": "suggest_next", "arguments": json.dumps({"items": items}, ensure_ascii=False)}

    assert ai_agent._followups([{"id": "r", "name": "list_campaigns", "arguments": "{}"}]) == []
    # Последний вызов важнее; нумерация, кавычки, повторы, пустые и длинные фразы убираются, не больше трёх.
    calls = [
        call(["старое"]),
        call(["1. «Что отключить?»", "что отключить?", "", "x" * 61, "- Покажи по дням", "Сравни с прошлым", "Четвёртая"]),
    ]
    assert ai_agent._followups(calls) == ["Что отключить?", "Покажи по дням", "Сравни с прошлым"]
    assert ai_agent._followups([{"id": "s", "name": "suggest_next", "arguments": "не json"}]) == []
    assert ai_agent._followups([call("строка вместо списка")]) == []


@pytest.fixture
def no_memory(monkeypatch):
    monkeypatch.setattr(ai_agent, "memory_examples", lambda ws_id, limit: {})
    monkeypatch.setattr(ai_agent, "_running_experiments", lambda ctx: [])
    monkeypatch.setattr(ai_agent, "_image_gen_ready", lambda ctx: False)


def test_prompt_offers_scheme_hypothesis_until_marketer_confirms(no_memory):
    prompt = ai_agent._system_prompt(FakeContext())
    assert f"key {SCHEME_FACT}" in prompt
    assert "restart_campaign_copy" in prompt
    assert "Что маркетолог уже ответил" not in prompt

    fact = {"key": SCHEME_FACT, "question": "Как работает схема 0 ₽?", "answer": "Платим только за заказ"}
    prompt = ai_agent._system_prompt(FakeContext({"ai_facts": [fact, {"key": "", "answer": "без ключа"}]}))
    assert f"key {SCHEME_FACT}" not in prompt
    assert "Что маркетолог уже ответил (учитывай, не переспрашивай):\n- Как работает схема 0 ₽?: Платим только за заказ" in prompt
    assert "без ключа" not in prompt


def test_prompt_for_first_campaign_has_no_history_hypothesis(no_memory):
    prompt = ai_agent._system_prompt(FakeContext({"campaigns_count": 0}))
    assert "ещё нет ни одной кампании" in prompt and "«Максимум кликов»" in prompt
    assert "Механика конверсий за 0" not in prompt and f"key {SCHEME_FACT}" not in prompt
    assert "Вордстат не подключён" in prompt  # запасной путь анализа, когда частот нет
    with_campaigns = ai_agent._system_prompt(FakeContext())
    assert "ещё нет ни одной кампании" not in with_campaigns and f"key {SCHEME_FACT}" in with_campaigns


def test_prompt_speaks_by_user_role(no_memory):
    # Роль не выбрана — как с владельцем: простые слова без терминов.
    plain = ai_agent._system_prompt(FakeContext())
    assert "Как говорить с пользователем:\n- Пользователь — владелец бизнеса" in plain
    pro_ctx = FakeContext()
    pro_ctx.role = "pro"
    pro = ai_agent._system_prompt(pro_ctx)
    assert "специалист по контекстной рекламе" in pro and "владелец бизнеса" not in pro
    odd_ctx = FakeContext()
    odd_ctx.role = "boss"
    assert "владелец бизнеса" in ai_agent._system_prompt(odd_ctx)


def test_prompt_access_policy(no_memory):
    assert "Без согласования разрешено: ничего." in ai_agent._system_prompt(FakeContext())
    full = ai_agent._system_prompt(FakeContext({"ai_access": {"full_access": True}}))
    assert "Полный доступ: все действия выполняются сразу" in full


def test_fact_key_and_normalize_facts():
    assert fact_key("  Zero Cost  scheme ") == "zero_cost_scheme"
    assert len(fact_key("x" * 100)) == 60
    raw = [
        {"key": "Схема", "question": " Как? ", "answer": " Так ", "at": "2026-10-27T10:00:00+03:00"},
        {"key": "пусто", "answer": "  "},
        {"key": "", "answer": "без ключа"},
        "мусор",
    ]
    assert normalize_ai_facts(raw) == [
        {"key": "схема", "question": "Как?", "answer": "Так", "at": "2026-10-27T10:00:00+03:00"}
    ]
    assert normalize_ai_facts(None) == []
    assert normalize_ai_facts({"key": "x", "answer": "y"}) == []


# --- get_campaign: компактно и частями ---------------------------------------------------------


def _group(gid, name, cost=0, negatives=()):
    return {"id": gid, "name": name, "status": "ACCEPTED", "type": "TEXT_AD_GROUP", "region_ids": [213],
            "negative_keywords": list(negatives), "period_impressions": 100, "period_clicks": 10,
            "period_cost_kopecks": cost, "period_conversions": 1, "stats_from": "2026-10-21", "stats_to": "2026-10-27"}


def _ad(aid, gid, titles, texts, state="ON", **kw):
    return {"id": aid, "adgroup_row_id": gid, "type": "RESPONSIVE_AD", "state": state, "status": "ACCEPTED",
            "titles": titles, "texts": texts, "title2": "", "href": "https://okna.ru", "sitelink_set_id": None,
            "image_hashes": [], **kw}


def _kw(kid, gid, phrase, cost=0):
    return {"id": kid, "adgroup_row_id": gid, "keyword": phrase, "state": "ON", "status": "ACCEPTED", "bid_rub": 12.5,
            "period_impressions": 50, "period_clicks": 5, "period_cost_kopecks": cost, "period_conversions": 0,
            "period_cpa_rub": None, "stats_from": "2026-10-21", "stats_to": "2026-10-27"}


@pytest.fixture
def campaign_data(monkeypatch):
    """Структура кампании 7 без БД: заполни data.groups, data.ads, data.keywords, data.negatives."""
    from app import adgroups, ads, direct_sync, keywords

    data = SimpleNamespace(groups=[], ads=[], keywords=[], negatives=[])
    monkeypatch.setattr(adgroups, "list_adgroups", lambda user_id, cid: [dict(g) for g in data.groups])
    monkeypatch.setattr(ads, "list_ads", lambda user_id, campaign_row_id=None: [dict(a) for a in data.ads])
    monkeypatch.setattr(keywords, "list_keywords", lambda user_id, campaign_row_id=None: [dict(k) for k in data.keywords])
    monkeypatch.setattr(
        direct_sync, "get_campaign",
        lambda user_id, cid: {"id": cid, "name": SOURCE["name"], "strategy": "WB_MAXIMUM_CLICKS",
                              "daily_budget_kopecks": 150000, "negative_keywords": list(data.negatives)},
    )
    return data


def test_campaign_is_compact(campaign_data):
    campaign_data.groups = [_group(12, "Двери"), _group(11, "Окна", cost=50000, negatives=[f"минус {i}" for i in range(12)])]
    same = {"titles": ["Окна ПВХ за день"], "texts": ["Замер бесплатно"], "image_hashes": ["h1"], "sitelink_set_id": 5}
    campaign_data.ads = [
        _ad(104, 12, ["Двери в квартиру"], ["Установка за час"]),
        _ad(103, 11, ["Старое"], ["В архиве"], state="ARCHIVED"),
        _ad(102, 12, **same),
        _ad(101, 11, **same),
    ]
    campaign_data.keywords = [_kw(1, 12, "двери"), _kw(2, 11, "окна пвх", cost=30000)]
    campaign_data.negatives = ["бесплатно", "своими руками"]

    out = ai_agent._t_campaign(FakeContext(), {"campaign_row_id": 7})
    assert out["campaign"]["name"] == "Поиск Москва"
    assert out["campaign"]["negative_keywords"] == ["бесплатно", "своими руками"]
    assert out["stats_period"] == "2026-10-21 — 2026-10-27"
    # Группы — по расходу, с числом объявлений и фраз и первыми 10 минус-фразами.
    assert [g["id"] for g in out["adgroups"]] == [11, 12]
    first = out["adgroups"][0]
    assert (first["ads"], first["keywords"], first["negative_keywords_total"], len(first["negative_keywords"])) == (1, 1, 12, 10)
    assert "stats_from" not in first and "account_id" not in first
    # Архивные не показываем, одинаковые — ссылкой на первое такое же.
    assert out["ads_archived"] == 1 and out["ads_duplicates"] == 1 and out["ads_total"] == 3
    assert out["ads"] == [
        {"id": 101, "adgroup_row_id": 11, "state": "ON", "status": "ACCEPTED", "type": "RESPONSIVE_AD",
         "titles": ["Окна ПВХ за день"], "texts": ["Замер бесплатно"], "href": "https://okna.ru", "sitelinks": True,
         "images": 1},
        {"id": 102, "adgroup_row_id": 12, "state": "ON", "status": "ACCEPTED", "same_as": 101},
        {"id": 104, "adgroup_row_id": 12, "state": "ON", "status": "ACCEPTED", "type": "RESPONSIVE_AD",
         "titles": ["Двери в квартиру"], "texts": ["Установка за час"], "href": "https://okna.ru", "sitelinks": False,
         "images": 0},
    ]
    assert [k["keyword"] for k in out["keywords"]] == ["окна пвх", "двери"]
    assert "adgroup_name" not in out["keywords"][0] and "stats_from" not in out["keywords"][0]
    assert "not_all_shown" not in out


def test_campaign_comes_in_parts_that_fit_the_limit(campaign_data):
    """Большая кампания: каждая часть влезает в ответ без обрезки, а вместе части дают всё."""
    import re

    campaign_data.groups = [_group(i, f"Группа {i} " + "г" * 60, cost=i, negatives=["м" * 30] * 12) for i in range(1, 41)]
    campaign_data.ads = [
        _ad(1000 + i, 1 + i % 40, [f"Заголовок {i} {j} " + "з" * 40 for j in range(7)], [f"Текст {i} {j} " + "т" * 70 for j in range(3)])
        for i in range(60)
    ]
    campaign_data.keywords = [_kw(i, 1 + i % 40, f"фраза номер {i} " + "ф" * 30, cost=i) for i in range(300)]
    campaign_data.negatives = [f"минус-фраза {i}" for i in range(400)]

    seen, offset = [], 0
    while True:
        out = ai_agent._t_campaign(FakeContext(), {"campaign_row_id": 7, "ads_offset": offset})
        assert "[ответ обрезан" not in ai_agent._dump({"ok": True, **out})
        seen += [a["id"] for a in out["ads"]]
        note = out["not_all_shown"]
        assert "Об остальном выводов не делай" in note and "минус-фразы кампании" in note
        assert out["campaign"]["negative_keywords_total"] == 400
        found = re.search(r"ads_offset=(\d+)", note)
        if not found:
            break
        offset = int(found.group(1))
    # Порядок — по группам, внутри группы по id.
    assert seen == [a["id"] for a in sorted(campaign_data.ads, key=lambda a: (a["adgroup_row_id"], a["id"]))]
    assert out["ads_total"] == 60 and out["keywords_total"] == 300 and out["adgroups_total"] == 40

    past = ai_agent._t_campaign(FakeContext(), {"campaign_row_id": 7, "keywords_offset": 500})
    assert past["keywords"] == [] and "фразы: всего 300, с 501-й ничего нет" in past["not_all_shown"]


def test_campaign_only_chosen_groups(campaign_data):
    campaign_data.groups = [_group(11, "Окна"), _group(12, "Двери")]
    campaign_data.ads = [_ad(101, 11, ["Окна"], ["Текст"]), _ad(102, 12, ["Двери"], ["Текст"])]
    campaign_data.keywords = [_kw(1, 11, "окна"), _kw(2, 12, "двери")]
    out = ai_agent._t_campaign(FakeContext(), {"campaign_row_id": 7, "adgroup_row_ids": [12]})
    assert [g["id"] for g in out["adgroups"]] == [12]
    assert [a["id"] for a in out["ads"]] == [102] and [k["id"] for k in out["keywords"]] == [2]
    with pytest.raises(YandexError) as exc:
        ai_agent._t_campaign(FakeContext(), {"campaign_row_id": 7, "adgroup_row_ids": [12, 99]})
    assert exc.value.message == "В кампании нет групп [99]"


def test_dump_says_what_was_cut():
    text = ai_agent._dump({"items": ["x" * 50] * 10}, limit=100)
    assert text.startswith('{"items": ["xxx')
    assert text.endswith("… [ответ обрезан: показано 100 из 551 знаков — об остальном выводов не делай, "
                         "запроси по частям или скажи, что видел не всё]")


# --- update_text_ads: несколько объявлений одной карточкой --------------------------------------

ADS = {
    101: {"id": 101, "title": "Окна ПВХ", "type": "RESPONSIVE_AD", "account_id": 3, "adgroup_row_id": 11, "campaign_row_id": 7},
    102: {"id": 102, "title": "Двери", "type": "RESPONSIVE_AD", "account_id": 3, "adgroup_row_id": 12, "campaign_row_id": 7},
}


class AdsContext(FakeContext):
    def ads(self, ids: list[int]) -> list[dict]:
        foreign = [i for i in ids if i not in ADS]
        if foreign:
            raise YandexError("scope", f"Объявления {foreign} не входят в этот проект")
        return [ADS[i] for i in ids]


BULK = {"items": [{"ad_row_id": 101, "titles": ["Окна за день", "Окна ПВХ"]}, {"ad_row_id": 102, "texts": ["Двери за час"]}]}


def test_bulk_ads_plan_and_card(monkeypatch):
    plan = ai_agent._p_update_ads(AdsContext(), BULK)
    assert plan.summary == "Правка 2 объявлений: «Окна ПВХ», «Двери»" and plan.categories == ["ads"]

    monkeypatch.setattr(
        ai_agent, "_d_update_ad",
        lambda ctx, item: [ai_agent._ch(k, "было", " | ".join(item[k])) for k in ("titles", "texts") if k in item],
    )
    same = {"titles": ["Окна и двери"], "texts": ["Под ключ"]}
    rows = ai_agent._d_update_ads(AdsContext(), {"items": [{"ad_row_id": 101, **same}, {"ad_row_id": 102, **same}]})
    assert rows[0] == {"what": "Станут одинаковыми", "before": "—", "after": "«Окна ПВХ», «Двери»"}
    assert rows[1:] == [
        {"what": "«Окна ПВХ»: titles", "before": "было", "after": "Окна и двери"},
        {"what": "«Окна ПВХ»: texts", "before": "было", "after": "Под ключ"},
        {"what": "«Двери»: titles", "before": "было", "after": "Окна и двери"},
        {"what": "«Двери»: texts", "before": "было", "after": "Под ключ"},
    ]


@pytest.mark.parametrize(
    "args, error",
    [
        ({}, "items — непустой список правок {ad_row_id, поля}"),
        ({"items": [{"ad_row_id": 101, "title": "А"}, {"ad_row_id": 101, "text": "Б"}]},
         "Одно объявление указано дважды — собери его правки в одну запись"),
        ({"items": [{"ad_row_id": 101, "title": "А"}, {"ad_row_id": 102, "titles": []}]},
         "Объявление «Двери»: titles не может быть пустым"),
        ({"items": [{"ad_row_id": 101}]},
         "Объявление «Окна ПВХ»: Укажите, что поменять: title, title2, text, href, titles, texts или extras"),
        ({"items": [{"ad_row_id": 101, "title": "А"}] * 31}, "За раз — до 30 объявлений"),
    ],
)
def test_bulk_ads_errors(args, error):
    with pytest.raises(YandexError) as exc:
        ai_agent._p_update_ads(AdsContext(), args)
    assert exc.value.message == error


def test_bulk_ads_say_what_is_already_changed(monkeypatch):
    from app import ads

    calls = []

    def update(user_id, ad_row_id, **fields):
        calls.append((ad_row_id, fields["titles"], fields["texts"]))
        if ad_row_id == 102:
            raise YandexError("direct", "Текст не прошёл проверку")
        return {"id": ad_row_id}

    monkeypatch.setattr(ads, "update_text_ad", update)
    with pytest.raises(YandexError) as exc:
        ai_agent._x_update_ads(AdsContext(), BULK)
    assert exc.value.message == "Изменены: «Окна ПВХ»; не изменены: «Двери» — Текст не прошёл проверку"
    assert calls == [(101, ["Окна за день", "Окна ПВХ"], None), (102, None, ["Двери за час"])]

    monkeypatch.setattr(ads, "update_text_ad", lambda user_id, ad_row_id, **fields: {"id": ad_row_id})
    assert ai_agent._x_update_ads(AdsContext(), BULK) == {"updated": 2, "ads": ["«Окна ПВХ»", "«Двери»"]}


def test_campaign_number_only_for_same_names(monkeypatch):
    assert ai_agent._cname(SOURCE) == "«Поиск Москва»"
    assert ai_agent._cname({"name": "Поиск", "campaign_id": 123, "twin": False}) == "«Поиск»"
    twins = [{"name": "Поиск", "campaign_id": 123, "twin": True}, {"name": "Поиск", "campaign_id": 456, "twin": True}]
    assert ai_agent._cnames(twins) == "«Поиск» №123, «Поиск» №456"
    assert ai_agent._cnames(twins * 2) == "«Поиск» №123, «Поиск» №456, «Поиск» №123 и ещё 1"

    # В карточке — номер, в названии новой копии — нет.
    monkeypatch.setattr(FakeContext, "campaign", lambda self, cid: {**SOURCE, "campaign_id": 123, "twin": True})
    assert ai_agent._p_restart(FakeContext(), {"campaign_row_id": 7}).summary == (
        "Перезапуск «Поиск Москва» №123 копией: копия «Поиск Москва (копия)» в том же кабинете → на модерацию"
        " → оригинал на паузу"
    )


def test_negatives_card_counts_only_new(monkeypatch):
    from app import query_cleaning

    monkeypatch.setattr(ai_agent, "_campaign_negatives", lambda ctx, cid: ["бесплатно", "Своими руками"])
    monkeypatch.setattr(query_cleaning, "campaign_conflicts", lambda user_id, cid, phrases: {})
    ctx = FakeContext()
    args = {"campaign_row_id": 7, "phrases": ["своими  руками", "бу", "Бесплатно", "отзывы", "БУ"]}
    assert ai_agent._p_add_negatives(ctx, args).summary == (
        "Минус-фразы кампании «Поиск Москва»: +2 (2 уже есть): бу, отзывы"
    )
    assert ai_agent._d_add_negatives(ctx, args) == [
        {"what": "Минус-фразы кампании", "before": "2 фразы", "after": "4 фразы"},
        {"what": "Добавятся", "before": "—", "after": "бу, отзывы"},
        {"what": "Уже есть", "before": "своими  руками, Бесплатно", "after": "без изменений"},
    ]
    one = {"campaign_row_id": 7, "phrases": ["бесплатно"]}
    assert ai_agent._p_add_negatives(ctx, one).summary == "Минус-фразы кампании «Поиск Москва»: +0 — фраза уже есть"
    both = {"campaign_row_id": 7, "phrases": ["бесплатно", "своими руками"]}
    assert ai_agent._p_add_negatives(ctx, both).summary == "Минус-фразы кампании «Поиск Москва»: +0 — все 2 уже есть"


class GroupContext(FakeContext):
    def adgroup(self, adgroup_row_id: int) -> dict:
        return {"id": adgroup_row_id, "name": "Окна", "campaign_row_id": 7}


def test_keywords_card_counts_only_new(monkeypatch):
    monkeypatch.setattr(ai_agent, "_group_keywords", lambda ctx, gid: ["окна пвх", "купить окна"])
    args = {"adgroup_row_id": 5, "phrases": ["Окна ПВХ", "окна на заказ"], "bid_rub": 12}
    assert ai_agent._p_add_keywords(GroupContext(), args).summary == (
        "Фразы в группу «Окна»: +1 (1 уже есть): окна на заказ (ставка 12 ₽)"
    )
    args = {"adgroup_row_id": 5, "phrases": ["Окна ПВХ"], "bid_rub": 12}
    assert ai_agent._p_add_keywords(GroupContext(), args).summary == "Фразы в группу «Окна»: +0 — фраза уже есть"


def _table(action_id, stage, rows, status="done", approved=None):
    rows = [{"n": i + 1, "section": "", "kind": "", "checked": True, **r} for i, r in enumerate(rows)]
    result = {"approved_rows": approved if approved is not None else [r["n"] for r in rows]} if status == "done" else None
    return {"id": action_id, "tool": "propose_items", "status": status, "args": {"stage": stage, "rows": rows}, "result": result}


def test_campaign_build_only_for_new_campaign_and_latest_one():
    chat_only = [{"id": 1, "tool": "ask_questions", "status": "done", "args": {}, "result": {}}]
    assert ai_agent.campaign_build(chat_only) is None
    assert ai_agent.campaign_build([_table(1, "ads", [{"kind": "title", "cells": ["Окна"]}])]) is None

    first = [
        _table(1, "goals", [{"cells": ["Что", "Окна"]}]),
        {"id": 2, "tool": "create_campaign", "status": "done", "summary": "Окна",
         "args": {"spec": {"name": "Окна", "groups": []}}, "result": {"campaign": {"id": 5}}},
    ]
    second = [
        _table(3, "goals", [{"cells": ["Что", "Двери"]}], status="rejected"),
        _table(4, "goals", [{"cells": ["Что", "Двери"]}, {"cells": ["Гео", "Москва"], "checked": False}], status="pending"),
    ]
    assert ai_agent.campaign_build(first)["draft"]["campaign_row_id"] == 5
    build = ai_agent.campaign_build(first + second)
    assert build["draft"] is None and build["stages"][0]["status"] == "pending" and build["stages"][0]["action_id"] == 4
    # Ждущая таблица — все строки с галочками; в счёт этапа — только отмеченные.
    assert [(g["text"], g["value"], g["pending"], g["checked"]) for g in build["goals"]] == [
        ("Что", "Двери", True, True), ("Гео", "Москва", True, False),
    ]
    assert build["stages"][0]["count"] == 1 and build["goals"][0]["action_id"] == 4 and build["goals"][1]["n"] == 2
    assert {st["status"] for st in build["stages"][1:]} == {"todo"}


def test_campaign_build_new_campaign_table_starts_a_fresh_board():
    old = [
        _table(1, "goals", [{"cells": ["Что", "Окна"]}]),
        _table(2, "keywords", [{"section": "Окна", "cells": ["купить окна"]}]),
    ]
    again = _table(3, "goals", [{"cells": ["Что", "Двери"]}], status="pending")
    # Обычная таблица целей продолжает ту же сборку: согласованные ключи остаются на доске.
    assert [g["name"] for g in ai_agent.campaign_build(old + [again])["groups"]] == ["Окна"]
    fresh = {**again, "args": {**again["args"], "new_campaign": True}}
    build = ai_agent.campaign_build(old + [fresh])
    assert build["groups"] == [] and [g["value"] for g in build["goals"]] == ["Двери"]
    assert build["stages"][0]["status"] == "pending" and build["stages"][2]["status"] == "todo"
    # Отклонённая «новая кампания» прежнюю сборку не сбрасывает.
    rejected = {**fresh, "status": "rejected"}
    assert [g["name"] for g in ai_agent.campaign_build(old + [rejected])["groups"]] == ["Окна"]


def test_campaign_build_groups_by_section():
    build = ai_agent.campaign_build([
        _table(1, "analysis", [{"cells": ["Окна", "12 000"]}]),
        _table(2, "keywords", [
            {"section": "Окна", "cells": ["купить окна", "9 000", "основная"]},
            {"section": "Окна", "cells": ["окна дешево", "900"]},
            {"section": "", "kind": "negative", "cells": ["бесплатно"]},
        ], approved=[1, 3]),
        _table(3, "keywords", [{"section": "Окна", "cells": ["купить окна", "9 000"]}], status="pending"),
        _table(4, "ads", [{"section": "Окна", "kind": "title", "cells": ["Окна от завода"]}]),
    ])
    [group] = build["groups"]
    # Без повтора: новая таблица предлагает фразу заново — на доске её строка с галочкой.
    assert [(k["text"], k["note"], k["pending"]) for k in group["keywords"]] == [("купить окна", "", True)]
    assert [t["text"] for t in group["titles"]] == ["Окна от завода"] and group["texts"] == []
    assert [n["text"] for n in build["negatives"]] == ["бесплатно"]
    assert [(st["key"], st["status"]) for st in build["stages"][:4]] == [
        ("goals", "todo"), ("analysis", "done"), ("keywords", "pending"), ("negatives", "done"),
    ]


def _edits(action_id, *ops):
    return {"id": action_id, "tool": "board_edit", "status": "done", "args": {"ops": list(ops)}}


def _done_campaign():
    return [
        _table(1, "goals", [{"cells": ["Ссылка", "https://okna.ru"]}]),
        _table(2, "keywords", [
            {"section": "Окна", "cells": ["купить окна", "9 000"]},
            {"section": "Окна", "cells": ["окна дешево", "900"]},
            {"section": "Балконы", "cells": ["остекление балкона", "4 000"]},
        ]),
        _table(3, "ads", [
            {"section": "Окна", "kind": "title", "cells": ["Окна от завода"]},
            {"section": "Окна", "kind": "text", "cells": ["Замер бесплатно"]},
            {"section": "Балконы", "kind": "title", "cells": ["Балконы под ключ"]},
            {"section": "Балконы", "kind": "text", "cells": ["Монтаж за день"]},
        ]),
    ]


def test_campaign_build_later_decision_wins():
    build = ai_agent.campaign_build([
        _table(1, "analysis", [{"cells": ["Окна"]}]),
        _table(2, "keywords", [
            {"section": "Окна", "cells": ["купить окна"]}, {"section": "Окна", "cells": ["окна дешево"]},
        ]),
        # Новая таблица перенесла фразу в другую группу, а «купить окна» маркетолог в ней снял.
        _table(3, "keywords", [
            {"section": "Окна", "cells": ["купить окна"]}, {"section": "Дешёвые окна", "cells": ["окна дешево"]},
        ], approved=[2]),
    ])
    assert [(g["name"], [k["text"] for k in g["keywords"]]) for g in build["groups"]] == [("Дешёвые окна", ["окна дешево"])]


def test_campaign_build_applies_board_edits():
    build = ai_agent.campaign_build(_done_campaign() + [_edits(
        4,
        {"op": "edit", "kind": "title", "group": "Окна", "text": "Окна от завода", "to": "Окна от завода в Москве"},
        {"op": "add", "kind": "keyword", "group": "Окна", "text": "окна пвх"},
        {"op": "remove", "kind": "keyword", "group": "Окна", "text": "окна дешево"},
        {"op": "move", "kind": "keyword", "group": "Окна", "text": "купить окна", "to_group": "Балконы"},
        {"op": "add", "kind": "negative", "group": "", "text": "бесплатно"},
        {"op": "remove", "kind": "keyword", "group": "Нет такой", "text": "что-то"},  # чего нет — пропускается
    )])
    okna, balcony = build["groups"]
    assert [(k["text"], k["own"]) for k in okna["keywords"]] == [("окна пвх", True)]
    assert [(t["text"], t["own"], t["action_id"]) for t in okna["titles"]] == [("Окна от завода в Москве", True, 3)]
    assert [(k["text"], k["value"], k["own"]) for k in balcony["keywords"]] == [
        ("остекление балкона", "4 000", False), ("купить окна", "9 000", True),
    ]
    assert [n["text"] for n in build["negatives"]] == ["бесплатно"]

    # Объединение: фразы — вместе, объявление — той группы, в которую объединили.
    build = ai_agent.campaign_build(_done_campaign() + [_edits(4, {"op": "rename_group", "group": "Окна", "to": "Балконы"})])
    [group] = build["groups"]
    assert group["name"] == "Балконы" and [k["text"] for k in group["keywords"]] == [
        "остекление балкона", "купить окна", "окна дешево",
    ]
    assert [t["text"] for t in group["titles"]] == ["Балконы под ключ"]
    build = ai_agent.campaign_build(_done_campaign() + [_edits(4, {"op": "rename_group", "group": "Окна", "to": "Окна ПВХ"})])
    assert [g["name"] for g in build["groups"]] == ["Окна ПВХ", "Балконы"]


def test_campaign_build_extras_and_checks():
    build = ai_agent.campaign_build([
        _table(1, "goals", [{"cells": ["Что", "Окна"]}]),
        _table(2, "keywords", [{"section": "Окна", "cells": ["купить окна"]}]),
        _table(3, "ads", [{"section": "Окна", "kind": "title", "cells": ["Окна от завода"]}]),
        _table(4, "extras", [
            {"section": "Ссылка", "cells": ["Посадочная", "https://okna.ru/pvh"]},
            {"section": "Быстрые ссылки", "cells": ["Цены", "https://okna.ru/price", "Прайс на все окна"]},
            {"section": "Быстрые ссылки", "cells": ["Доставка", "", "По Москве"], "checked": False},
            {"cells": ["Уточнения", "Гарантия 5 лет, Монтаж за день"]},
        ], status="pending"),
    ])
    assert [(x["text"], x["href"], x["description"], x["checked"]) for x in build["sitelinks"]] == [
        ("Цены", "https://okna.ru/price", "Прайс на все окна", True), ("Доставка", "", "По Москве", False),
    ]
    assert [(c["text"], c["n"]) for c in build["callouts"]] == [("Гарантия 5 лет", 4), ("Монтаж за день", 4)]
    assert [(e["text"], e["value"]) for e in build["extras"]] == [("Посадочная", "https://okna.ru/pvh")]
    checks = {c["key"]: (c["state"], c["note"]) for c in build["checks"]}
    assert checks["stages"] == ("bad", "не пройдены: Анализ, Объявления, Настройки")  # у «Окна» нет текста
    assert checks["ads"] == ("bad", "нужны заголовок и текст: «Окна»")
    assert checks["link"] == ("ok", "https://okna.ru/pvh")
    assert checks["negatives"][0] == "warn"
    assert checks["extras"] == ("ok", "1 быстрая ссылка, 2 уточнения")
    assert build["ready"] is False


def test_campaign_build_checks_ready():
    rows = _done_campaign() + [
        _table(4, "analysis", [{"cells": ["Окна"]}]),
        _table(5, "settings", [{"cells": ["Регион", "Москва"]}, {"cells": ["Бюджет", "500 ₽"]}]),
    ]
    build = ai_agent.campaign_build(rows, link_template=True)
    checks = {c["key"]: c["state"] for c in build["checks"]}
    assert checks == {
        "stages": "ok", "keywords": "ok", "ads": "ok", "unique": "ok", "rules": "ok", "overlap": "ok", "link": "ok",
        "negatives": "warn", "extras": "warn", "settings": "warn",
        "images": "warn",  # «Картинки» не пропущены маркетологом — напоминание, что их нет
    }
    assert build["ready"] is True
    # Одинаковые объявления у групп — Директ так не пропустит.
    twin = _table(6, "ads", [
        {"section": "Балконы", "kind": "title", "cells": ["Окна от завода"]},
        {"section": "Балконы", "kind": "text", "cells": ["Замер бесплатно"]},
    ])
    edits = _edits(7, {"op": "remove", "kind": "title", "group": "Балконы", "text": "Балконы под ключ"},
                   {"op": "remove", "kind": "text", "group": "Балконы", "text": "Монтаж за день"})
    build = ai_agent.campaign_build(rows + [twin, edits])
    assert {c["key"]: c["state"] for c in build["checks"]}["unique"] == "bad" and build["ready"] is False


def test_campaign_build_from_create_card():
    spec = {"name": "Окна", "negative_keywords": ["бесплатно"], "groups": [{
        "name": "Окна", "keywords": ["купить окна", "окна пвх"],
        "ad": {"titles": ["Окна от завода"], "texts": ["Замер бесплатно"], "href": "https://okna.ru",
               "extras": {"sitelinks": [{"title": "Цены", "href": "https://okna.ru/p"}], "callouts": ["Гарантия"]}},
    }]}
    create = {"id": 5, "tool": "create_campaign", "status": "pending", "args": {"spec": spec}, "summary": "Создать"}
    edits = _edits(6, {"op": "remove", "kind": "keyword", "group": "Окна", "text": "купить окна"})
    build = ai_agent.campaign_build(_done_campaign() + [create, edits])
    [group] = build["groups"]  # карточка — то, что уйдёт в Директ; правки уже в ней
    assert [(k["text"], k["value"]) for k in group["keywords"]] == [("купить окна", "9 000"), ("окна пвх", "")]
    assert [x["text"] for x in group["sitelinks"]] == ["Цены"] and [c["text"] for c in group["callouts"]] == ["Гарантия"]
    assert build["draft"]["status"] == "pending" and build["draft"]["action_id"] == 5
    assert {c["key"]: c["state"] for c in build["checks"]}["extras"] == "ok"
    # Не прошла в Директ — снова согласованное и правки.
    build = ai_agent.campaign_build(_done_campaign() + [{**create, "status": "error", "error": "Директ"}, edits])
    assert build["draft"]["status"] == "error" and build["draft"]["error"] == "Директ"
    assert [k["text"] for k in build["groups"][0]["keywords"]] == ["окна дешево"]


def test_board_op_checks():
    with pytest.raises(YandexError):
        ai_agent._board_op({"op": "drop", "kind": "title", "text": "x"})
    with pytest.raises(YandexError):
        ai_agent._board_op({"op": "move", "kind": "title", "group": "Окна", "text": "x", "to_group": "Балконы"})
    assert ai_agent._board_op({"op": "add", "kind": "negative", "group": "Окна", "text": " -бесплатно "}) == {
        "op": "add", "group": "", "kind": "negative", "text": "-бесплатно",
    }
    build = ai_agent.campaign_build(_done_campaign())

    def check(**raw):
        op = ai_agent._board_op(raw)
        ai_agent._board_validate(build, op)
        return op

    def error(**raw):
        with pytest.raises(YandexError) as err:
            check(**raw)
        return err.value.message

    assert "длиннее 56" in error(op="add", kind="title", group="Окна", text="З" * 57)
    assert "уже есть в группе «Балконы»" in error(op="add", kind="keyword", group="Окна", text="Остекление балкона")
    assert "больше 7 слов" in error(op="edit", kind="keyword", group="Окна", text="купить окна", to="a b c d e f g h")
    assert "уже нет" in error(op="remove", kind="title", group="Окна", text="Нет такого")
    assert "другую группу" in error(op="move", kind="keyword", group="Окна", text="купить окна", to_group="Окна")
    assert "Группы «Двери» уже нет" in error(op="rename_group", group="Двери", to="Окна")
    assert "уже есть в группе «Балконы»" in error(
        op="edit", kind="keyword", group="Окна", text="купить окна", to="остекление балкона"
    )
    assert "«окна дешево» уже есть" in error(op="edit", kind="keyword", group="Окна", text="купить окна", to="окна дешево")
    # Регистр и знаки — та же строка, это не повтор.
    check(op="edit", kind="text", group="Окна", text="Замер бесплатно", to="Замер — бесплатно!")
    op = check(op="rename_group", group="Окна", to="Балконы")
    assert op["merge"] and ai_agent._board_note(op) == "объединил группу «Окна» с группой «Балконы»"
    op = check(op="edit", kind="title", group="Окна", text="Окна от завода", to="Окна с завода")
    assert ai_agent._board_note(op) == "поправил заголовок в группе «Окна»: «Окна от завода» → «Окна с завода»"
    op = check(op="move", kind="keyword", group="Окна", text="купить окна", to_group="Балконы")
    assert ai_agent._board_note(op) == "перенёс фразу «купить окна» из группы «Окна» в «Балконы»"
    assert ai_agent._board_note(check(op="add", kind="negative", text="даром")) == "добавил минус-фразу «даром»"
    many = ai_agent.campaign_build(_done_campaign() + [_edits(4, *[
        {"op": "add", "kind": "title", "group": "Окна", "text": f"Окна {i}"} for i in range(6)
    ])])
    with pytest.raises(YandexError) as err:
        ai_agent._board_validate(many, ai_agent._board_op({"op": "add", "kind": "title", "group": "Окна", "text": "Ещё"}))
    assert "уже 7 заголовков" in err.value.message


def test_board_patches_pending_table_and_spec():
    table = {"id": 7, "tool": "propose_items", "status": "pending", "args": {"stage": "ads", "rows": [
        {"n": 1, "section": "Окна", "kind": "title", "cells": ["Окна от завода", ""], "checked": True},
        {"n": 2, "section": "Окна", "kind": "text", "cells": ["Замер бесплатно", ""], "checked": True},
    ]}}
    item = {"n": 1}
    ai_agent._table_row_patch(table, {"op": "edit", "text": "Окна от завода", "to": "Окна с завода"}, item, {})
    ai_agent._table_row_patch(table, {"op": "edit", "text": "Окна с завода", "to": "Окна прямо с завода"}, item, {})
    assert table["args"]["rows"][0]["cells"][0] == "Окна прямо с завода"
    assert table["args"]["rows"][0]["edited_from"] == "Окна от завода"
    assert ai_agent._table_row_patch(table, {"op": "add", "kind": "title", "group": "Окна", "text": "Окна за день"}, None, {})
    assert not ai_agent._table_row_patch(table, {"op": "add", "kind": "title", "group": "Двери", "text": "Двери"}, None, {})
    assert table["args"]["rows"][2] == {
        "n": 3, "section": "Окна", "kind": "title", "cells": ["Окна за день", ""], "checked": True, "added": True,
    }
    with pytest.raises(YandexError) as err:
        ai_agent._table_row_patch(table, {"op": "remove", "text": "Замер бесплатно"}, {"n": 2}, {})
    assert "снимите с неё галочку" in err.value.message
    ai_agent._table_row_patch(table, {"op": "remove", "text": "Окна за день"}, {"n": 3}, {})
    assert [r["n"] for r in table["args"]["rows"]] == [1, 2]
    assert ai_agent._edited_rows(table["args"]["rows"]) == [
        "поправил заголовок (группа «Окна»): «Окна от завода» → «Окна прямо с завода»",
    ]

    spec = {"negative_keywords": "бесплатно".split(), "groups": [
        {"name": "Окна", "keywords": ["купить окна", "окна дешево"], "ad": {"title": "Окна от завода", "texts": ["Замер"]}},
        {"name": "Балконы", "keywords": ["купить балкон"]},
    ]}
    ai_agent._spec_patch(spec, {"op": "edit", "kind": "title", "group": "Окна", "text": "окна от завода", "to": "Окна с завода"})
    ai_agent._spec_patch(spec, {"op": "move", "kind": "keyword", "group": "Окна", "text": "окна дешево", "to_group": "Балконы"})
    ai_agent._spec_patch(spec, {"op": "add", "kind": "negative", "group": "", "text": "даром"})
    assert spec["groups"][0]["ad"] == {"titles": ["Окна с завода"], "texts": ["Замер"]}
    assert spec["groups"][1]["keywords"] == ["купить балкон", "окна дешево"] and spec["negative_keywords"] == ["бесплатно", "даром"]
    ai_agent._spec_patch(spec, {"op": "rename_group", "group": "Балконы", "to": "Окна", "merge": True})
    assert [g["name"] for g in spec["groups"]] == ["Окна"]
    assert spec["groups"][0]["keywords"] == ["купить окна", "купить балкон", "окна дешево"]
    with pytest.raises(YandexError):
        ai_agent._spec_patch(spec, {"op": "remove", "kind": "keyword", "group": "Окна", "text": "нет такой"})


def test_project_id_only_on_read_tools():
    """project_id — у инструментов чтения данных и get_project; у записи, вопросов и побочных чтений его нет."""
    with_project = {
        t["function"]["name"] for t in ai_agent.TOOLS if "project_id" in t["function"]["parameters"]["properties"]
    }
    # show — блок в ответе: тоже только читает статистику, в том числе соседнего проекта.
    assert with_project == set(ai_agent.CROSS_PROJECT_TOOLS) | {"get_project", ai_agent.SHOW_TOOL}
    assert set(ai_agent.CROSS_PROJECT_TOOLS) <= set(ai_agent.READ_TOOLS)
    # Пишут или стоят денег — только в текущем проекте.
    for name in ("refresh_search_queries", "remember_fact", "generate_images", "get_wordstat", "check_links"):
        assert name not in ai_agent.CROSS_PROJECT_TOOLS
    assert not set(ai_agent.CROSS_PROJECT_TOOLS) & (set(ai_agent.WRITE_TOOLS) | set(ai_agent.ASK_TOOLS))
    required = next(t for t in ai_agent.TOOLS if t["function"]["name"] == "get_project")["function"]["parameters"]["required"]
    assert required == ["project_id"]


class ProjectsContext(FakeContext):
    """Контекст с соседним проектом: читать его можно, проект чата остаётся текущим."""

    def __init__(self):
        super().__init__()
        self.other = FakeContext({"name": "Блог"})
        self.other.ws_id = 9

    def project(self, project_id: int):
        if project_id == self.ws_id:
            return self
        if project_id == self.other.ws_id:
            return self.other
        raise YandexError("not-found", f"Проект {project_id} не найден среди проектов пользователя")


def test_read_with_project_id_reads_the_other_project(monkeypatch):
    seen = []

    def read(ctx, args):
        seen.append((ctx.ws_id, dict(args)))
        return {"campaigns": [ctx.ws["name"]]}

    monkeypatch.setitem(ai_agent.READ_TOOLS, "list_campaigns", read)
    ctx = ProjectsContext()
    # Без project_id и с id текущего — текущий проект, без подписи.
    assert ai_agent._read(ctx, "list_campaigns", {}) == {"campaigns": ["Окна"]}
    assert ai_agent._read(ctx, "list_campaigns", {"project_id": 2, "date_from": "2026-10-01"}) == {"campaigns": ["Окна"]}
    # С чужим — данные того проекта, подписанные названием, а project_id инструмент не видит.
    out = ai_agent._read(ctx, "list_campaigns", {"project_id": "9"})
    assert out == {"project": {"project_id": 9, "name": "Блог"}, "campaigns": ["Блог"]}
    assert seen[-1] == (9, {})
    with pytest.raises(YandexError) as err:
        ai_agent._read(ctx, "list_campaigns", {"project_id": 77})
    assert "не найден" in err.value.message
    with pytest.raises(YandexError):
        ai_agent._read(ctx, "list_campaigns", {"project_id": "abc"})


def test_project_profile_is_compact_and_has_no_secrets():
    ctx = ProjectsContext()
    ctx.other.ws.update(
        site="blog.ru", client_name="Агентство", goal_name="Заявка", kpi_type="cpa", kpi_target=500, campaigns_count=3,
        accounts=[{"client_login": "blog-acc", "id": 4}], ai_notes="Сезон — осень",
        brief={"product": "Статьи", "geo": "Москва", "not_ours": ["вакансии"], "notes": ""},
        ai_facts=[{"key": "success", "question": "Что успех?", "answer": "Заявки дешевле 400 ₽"}],
    )
    out = ai_agent._t_project(ctx, {"project_id": 9})
    assert out["name"] == "Блог" and out["site"] == "blog.ru" and out["kpi"] == "CPA не выше 500 ₽"
    assert out["accounts"] == ["blog-acc"] and out["campaigns"] == 3
    assert out["brief"] == {"product": "Статьи", "geo": "Москва", "not_ours": ["вакансии"]}
    assert out["answers"] == [{"question": "Что успех?", "answer": "Заявки дешевле 400 ₽"}]
    assert out["notes"] == "Сезон — осень"
    # В чате проекта без project_id — профиль текущего проекта.
    assert ai_agent._t_project(ctx, {})["project_id"] == ctx.ws_id


def test_refs_note_names_projects_with_ids():
    note = ai_agent._refs_note([{"id": 9, "name": "Блог"}, {"id": 12, "name": "Магазин\nокон"}])
    assert note.startswith("\n\n[Упомянуты проекты: «Блог» (project_id 9); «Магазин окон» (project_id 12).")
    assert "менять их нельзя" in note


def test_clean_context_keeps_known_fields_only():
    ctx = ai_agent._clean_context(
        {
            "view": "campaign",
            "label": "кампания «Окна —\nпоиск» · 7 дней",
            "object": {"type": "campaign", "id": "12", "name": "Окна — поиск"},
            "period": {"from": "2026-11-09", "to": "2026-11-15"},
            "filter": "",
            "selected": [{"id": 3, "name": "A"}, {"id": "x"}, "мусор"],
            "extra": "drop",
        }
    )
    assert ctx == {
        "view": "campaign",
        "label": "кампания «Окна — поиск» · 7 дней",
        "object": {"type": "campaign", "id": 12, "name": "Окна — поиск"},
        "period": {"from": "2026-11-09", "to": "2026-11-15"},
        "selected": [{"type": "campaign", "id": 3, "name": "A"}],
    }
    assert ai_agent._clean_context({"view": "settings"}) is None
    assert ai_agent._clean_context("campaign") is None
    assert "period" not in ai_agent._clean_context({"view": "analytics", "period": {"from": "вчера", "to": "сегодня"}})


def test_context_note_goes_before_question():
    note = ai_agent._context_note(
        {
            "view": "campaign",
            "object": {"type": "campaign", "id": 12, "name": "Окна — поиск"},
            "period": {"from": "2026-11-09", "to": "2026-11-15"},
        }
    )
    assert note.startswith("[Открыто в кабинете: кампания «Окна — поиск» (campaign_row_id 12) · период 2026-11-09 — 2026-11-15.")
    assert note.endswith("]\n\n")
    picked = ai_agent._context_note(
        {"view": "campaigns", "selected": [{"type": "campaign", "id": 1, "name": "A"}, {"type": "campaign", "id": 2, "name": "B"}]}
    )
    assert "список кампаний · выбраны: «A» (campaign_row_id 1), «B» (campaign_row_id 2)" in picked
    assert ai_agent._context_note(None) == ""


class RefsConn:
    """conn.execute(...).fetchall() для _clean_refs: проекты пользователя по id."""

    def __init__(self, projects: dict[int, str], campaigns: dict | None = None, groups: dict | None = None):
        self.projects = projects
        self.campaigns = campaigns or {}
        self.groups = groups or {}

    def execute(self, sql, params):
        ids = params[1]
        if "direct_adgroups" in sql:
            rows = [{"id": i, **g} for i, g in self.groups.items() if i in ids]
        elif "direct_campaigns" in sql:
            rows = [{"id": i, **c} for i, c in self.campaigns.items() if i in ids]
        else:
            rows = [{"id": i, "name": n} for i, n in self.projects.items() if i in ids]
        return SimpleNamespace(fetchall=lambda: rows)


def test_clean_refs():
    conn = RefsConn({9: "Блог", 12: "Магазин"})
    clean = ai_agent._clean_refs
    assert clean(conn, 1, 2, None) == [] and clean(conn, 1, 2, []) == []
    # Сам проект чата и повторы отбрасываются, порядок упоминаний сохраняется.
    assert clean(conn, 1, 2, [12, 2, 9, "12"]) == [{"id": 12, "name": "Магазин"}, {"id": 9, "name": "Блог"}]
    assert clean(conn, 1, 2, [2]) == []
    with pytest.raises(YandexError) as err:
        clean(conn, 1, 2, [9, 404])
    assert err.value.code == "not-found"
    with pytest.raises(YandexError) as err:
        clean(conn, 1, 2, ["x"])
    assert err.value.code == "refs"
    with pytest.raises(YandexError) as err:
        clean(conn, 1, 2, list(range(100, 100 + ai_agent.MAX_PROJECT_REFS + 1)))
    assert err.value.code == "too-many-refs"


def test_clean_refs_typed():
    conn = RefsConn(
        {9: "Блог"},
        campaigns={5: {"name": "Окна — поиск", "workspace_id": 2}},
        groups={70: {"name": "Пластиковые", "campaign_row_id": 5, "campaign": "Окна — поиск", "workspace_id": 2}},
    )
    clean = ai_agent._clean_refs
    yesterday = (ai_agent.today_msk() - timedelta(days=1)).isoformat()
    week = (ai_agent.today_msk() - timedelta(days=7)).isoformat()
    out = clean(
        conn,
        1,
        2,
        [
            {"type": "project", "id": 9},
            {"type": "campaign", "id": 5},
            {"type": "group", "id": "70"},
            {"type": "period", "from": week, "to": yesterday, "name": "7 дней"},
            {"type": "period", "from": week, "to": yesterday},
            {"type": "campaign", "id": 5},
        ],
    )
    assert out == [
        {"id": 9, "name": "Блог"},
        {"type": "campaign", "id": 5, "name": "Окна — поиск", "project_id": 2},
        {"type": "group", "id": 70, "name": "Пластиковые", "campaign": "Окна — поиск", "campaign_row_id": 5, "project_id": 2},
        {"type": "period", "from": week, "to": yesterday, "name": "7 дней"},
    ]
    with pytest.raises(YandexError) as err:
        clean(conn, 1, 2, [{"type": "campaign", "id": 6}])
    assert err.value.code == "not-found" and "кампания" in err.value.message
    tomorrow = (ai_agent.today_msk() + timedelta(days=2)).isoformat()
    for bad in (
        {"type": "period", "from": yesterday, "to": tomorrow},
        {"type": "period", "from": yesterday, "to": week},
        {"type": "period", "from": "вчера", "to": yesterday},
        {"type": "period", "from": "2020-01-01", "to": yesterday},
        {"type": "ad", "id": 1},
    ):
        with pytest.raises(YandexError) as err:
            clean(conn, 1, 2, [bad])
        assert err.value.code == "refs", bad
    with pytest.raises(YandexError) as err:
        clean(conn, 1, 2, [{"type": "campaign", "id": i} for i in range(ai_agent.MAX_REFS + 1)])
    assert err.value.code == "too-many-refs"


def test_refs_note_typed():
    refs = [
        {"type": "campaign", "id": 5, "name": "Окна", "project_id": 2},
        {"type": "campaign", "id": 6, "name": "Двери", "project_id": 3},
        {"type": "group", "id": 70, "name": "Пластик", "campaign": "Окна", "campaign_row_id": 5, "project_id": 2},
        {"type": "period", "from": "2026-11-01", "to": "2026-11-07", "name": "Своя неделя"},
    ]
    note = ai_agent._refs_note(refs, workspace_id=2)
    assert "Упомянуты проекты" not in note
    assert "[Упомянуты кампании: «Окна» (campaign_row_id 5); «Двери» (campaign_row_id 6, project_id 3)]" in note
    assert "«Пластик» в кампании «Окна» (adgroup_row_id 70, campaign_row_id 5)" in note
    assert "«Своя неделя» (date_from 2026-11-01, date_to 2026-11-07)" in note
    # В общем чате у каждой кампании — её проект.
    assert "(campaign_row_id 5, project_id 2)" in ai_agent._refs_note(refs, general=True)


def test_prompt_says_other_projects_are_read_only(no_memory):
    prompt = ai_agent._system_prompt(FakeContext())
    assert "Менять можно только кампании и кабинеты этого проекта" in prompt
    assert "Упомянуты проекты" in prompt and "project_id" in prompt


def test_campaign_build_draft_shows_what_was_not_created():
    spec = {"name": "Окна", "groups": [{"name": "Окна", "keywords": ["купить окна"]}, {"name": "Двери", "keywords": ["двери"]}]}
    result = {
        "campaign": {"id": 9},
        "groups": [{"adgroup": {"id": 1}, "keywords": 1, "ad": {"id": 3}}],
        "warnings": ["Группа «Двери» не создана: Неверный регион", ""],
    }
    done = {"id": 5, "tool": "create_campaign", "status": "done", "args": {"spec": spec}, "summary": "Создать", "result": result}
    draft = ai_agent.campaign_build(_done_campaign() + [done])["draft"]
    assert draft["warnings"] == ["Группа «Двери» не создана: Неверный регион"]
    assert draft["made"] == {"groups": 1, "keywords": 1, "ads": 1}
    assert draft["campaign_row_id"] == 9
    # Ждущему черновику итога ещё нет.
    pending = ai_agent.campaign_build(_done_campaign() + [{**done, "status": "pending", "result": None}])["draft"]
    assert "warnings" not in pending and "made" not in pending
