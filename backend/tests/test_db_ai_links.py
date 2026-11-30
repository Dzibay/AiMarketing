"""Ссылка маркетолога со своим ref: сервис не подменяет её молча, а спрашивает и запоминает выбор за кампанией."""

import json

import pytest

from app import actions, ads, ai_agent, links, undo
from app.adgroups import upsert_adgroups
from app.ads import upsert_ads
from app.journal import list_action_logs
from tests.test_db_ai import _call, _pending, _secret, _seed, _start, _text, _turn  # noqa: F401 — _secret: автофикстура
from tests.test_db_ai_build_memory import _build, _reply

TEMPLATE = "https://shop.ru/?ref=Yandex&utm_source=yandex&utm_campaign={campaign_id}"
USE = "ref=Telegram — как в ссылке"
KEEP = "ref=Yandex — как в шаблоне проекта"


@pytest.fixture(autouse=True)
def _old_brief(monkeypatch):
    """Сборки здесь — без campaign в брифе: черновик создаёт create_campaign (запись по шагам — test_db_ai_build_sync)."""
    monkeypatch.setattr(ai_agent, "_need_campaign", lambda args, payload: None)


def _links_seed(db):
    """Проект с шаблоном ссылки; в «Поиске» и «РСЯ» — по группе с объявлениями."""
    s = _seed(db)
    with db.connection() as conn:
        conn.execute("UPDATE workspaces SET url_template = %s WHERE id = %s", (TEMPLATE, s["ws"]))
    for key, direct_id, group_id in (("search", 11, 70), ("network", 12, 80)):
        upsert_adgroups(s["user"], s["acc"], s[key], [{"adgroup_id": group_id, "campaign_id": direct_id, "name": "Окна"}])
        with db.connection() as conn:
            group = conn.execute("SELECT id FROM direct_adgroups WHERE adgroup_id = %s", (group_id,)).fetchone()["id"]
        items = [
            {"ad_id": group_id * 10 + n, "adgroup_id": group_id, "type": "TEXT_AD", "state": "ON",
             "title": f"Объявление {n}", "text": "Текст", "href": "https://shop.ru/?ref=Yandex"}
            for n in (1, 2)
        ]
        upsert_ads(s["user"], s["acc"], {group_id: group}, items)
        with db.connection() as conn:
            rows = conn.execute("SELECT id FROM direct_ads WHERE adgroup_row_id = %s ORDER BY ad_id", (group,)).fetchall()
        s[f"{key}_group"], s[f"{key}_ads"] = group, [r["id"] for r in rows]
    return s


def _choice(db, campaign_row_id):
    with db.connection() as conn:
        return conn.execute("SELECT link_params FROM direct_campaigns WHERE id = %s", (campaign_row_id,)).fetchone()["link_params"]


def _new_ad(s, href, title="Окна от завода"):
    return {"adgroup_row_id": s["search_group"], "title": title, "text": "Замер в день заказа", "href": href}


def _open(user, chat, tool):
    return [a for a in ai_agent.get_chat(user, chat)["actions"] if a["status"] == "pending" and a["tool"] == tool]


def test_own_ref_is_asked_once_and_kept_for_the_campaign(db, monkeypatch):
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    href = "https://shop.ru/tarify?ref=Telegram&utm_source=tg"
    # ref модель взяла не из слов маркетолога (их — в test_ref_named_in_chat_is_used_without_a_card).
    _fake, out = _start(user, chat, "Сделай объявление со ссылкой на тарифы", monkeypatch, _call("create_text_ad", _new_ad(s, href)))

    # Вместо действия — вопрос: какой ref ставить. Само объявление ещё не предложено.
    assert out["status"] == "waiting" and not _open(user, chat, "create_text_ad")
    card = _pending(user, chat, "ask_questions")
    assert card["label"] == "Выбор ref в ссылке" and card["kind"] == _pending(user, chat, "ask_questions")["kind"]
    [question] = card["args"]["questions"]
    assert question["question"] == "В ссылке ref=Telegram, а в шаблоне проекта — ref=Yandex. Какой ставить в ссылках кампании «Поиск»?"
    assert question["options"] == [USE, KEEP] and question["multiple"] is False
    assert _choice(db, s["search"]) == {}

    answered = ai_agent.answer_questions(user, card["id"], answers=[{"n": 1, "selected": [USE]}])
    assert answered["action"]["status"] == "done" and answered["pending"] == 0
    assert _choice(db, s["search"]) == {"own": {"ref": "Telegram"}, "asked": {"ref": ["Telegram", "Yandex"]}}

    # Модель получает ответ результатом того же вызова и повторяет его — теперь это карточка объявления.
    fake, out = _turn(user, chat, monkeypatch, _call("create_text_ad", _new_ad(s, href), "c2"))
    reply = fake.calls[0][-1]
    assert reply["role"] == "tool" and reply["tool_call_id"] == "c1"
    told = json.loads(reply["content"])
    assert told["ok"] is True and told["executed"] is False and "повтори тот же вызов" in told["note"]
    assert told["decided"] == ["ref=Telegram — закреплён за кампанией, ставь его во все её ссылки"]
    proposal = _pending(user, chat, "create_text_ad")
    # В карточке — адрес, который уйдёт в Директ: ref маркетолога, метки — в параметрах кампании.
    assert out["status"] == "waiting" and proposal["args"]["href"] == "https://shop.ru/tarify?ref=Telegram"
    assert {"what": "Ссылка", "before": "—", "after": "https://shop.ru/tarify?ref=Telegram"} in [
        {k: c[k] for k in ("what", "before", "after")} for c in proposal["changes"]
    ]

    sent = {}
    monkeypatch.setattr(ads, "create_text_ad", lambda user_id, **kw: sent.update(kw) or {"ad": {"id": 1}})
    ai_agent.decide_action(user, proposal["id"], approve=True)
    _turn(user, chat, monkeypatch, _text("Создал."))
    assert sent["href"] == "https://shop.ru/tarify?ref=Telegram"

    # Тот же ref и шаблонный — больше не вопрос: кампания живёт со своим. Новый ref — спрашиваем снова.
    again = _call("update_text_ad", {"ad_row_id": s["search_ads"][0], "href": "https://shop.ru/?ref=Yandex"}, "c3")
    _start(user, chat, "Поправь ссылку первого объявления", monkeypatch, again)
    assert _pending(user, chat, "update_text_ad")["args"]["href"] == "https://shop.ru/?ref=Telegram"
    assert not _open(user, chat, "ask_questions")
    ai_agent.decide_action(user, _pending(user, chat, "update_text_ad")["id"], approve=False)
    other = _call("update_text_ad", {"ad_row_id": s["search_ads"][0], "href": "https://shop.ru/?ref=Vk"}, "c4")
    _turn(user, chat, monkeypatch, other)
    [question] = _pending(user, chat, "ask_questions")["args"]["questions"]
    assert question["question"] == "В ссылке ref=Vk, а у кампании сейчас — ref=Telegram. Какой ставить в ссылках кампании «Поиск»?"
    assert question["options"] == ["ref=Vk — как в ссылке", "ref=Telegram — как сейчас у кампании"]

    # Проверка ссылок считает правильным ref кампании: шаблонный Yandex в её объявлениях — теперь расхождение.
    [checked] = [c for c in links.workspace_link_issues(user, s["ws"])["campaigns"] if c["campaign_row_id"] == s["search"]]
    assert checked["own_href"] == "https://shop.ru/?ref=Telegram"
    assert {a["fixed_href"] for a in checked["ads"]} == {"https://shop.ru/?ref=Telegram"}
    assert all("ref=Yandex вместо Telegram" in a["problems"] for a in checked["ads"])


def test_keeping_template_ref_and_skipping_do_not_loop(db, monkeypatch):
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    edit = {"ad_row_id": s["search_ads"][0], "href": "https://shop.ru/?ref=Telegram"}
    _start(user, chat, "Поправь ссылку", monkeypatch, _call("update_text_ad", edit))
    card = _pending(user, chat, "ask_questions")
    ai_agent.answer_questions(user, card["id"], answers=[{"n": 1, "selected": [KEEP]}])
    # Шаблонный ref остаётся, а о Telegram больше не спрашиваем: повтор сразу даёт карточку правки.
    assert _choice(db, s["search"]) == {"own": {}, "asked": {"ref": ["Telegram"]}}
    fake, _ = _turn(user, chat, monkeypatch, _call("update_text_ad", edit, "c2"))
    assert json.loads(fake.calls[0][-1]["content"])["decided"] == ["ref=Yandex остаётся; ref=Telegram из ссылки в эту кампанию не ставим"]
    proposal = _pending(user, chat, "update_text_ad")
    assert proposal["args"]["href"] == "https://shop.ru/?ref=Yandex" and not _open(user, chat, "ask_questions")
    ai_agent.decide_action(user, proposal["id"], approve=False)

    # Несколько объявлений разных кампаний одной правкой: вопрос только о кампании, где ref ещё не обсуждали.
    bulk = {"items": [
        {"ad_row_id": s["search_ads"][1], "href": "https://shop.ru/a?ref=Telegram"},
        {"ad_row_id": s["network_ads"][0], "href": "https://shop.ru/b?ref=Telegram"},
        {"ad_row_id": s["network_ads"][1], "href": "https://shop.ru/c?ref=Telegram"},
    ]}
    _turn(user, chat, monkeypatch, _call("update_text_ads", bulk, "c3"))
    card = _pending(user, chat, "ask_questions")
    assert [q["question"] for q in card["args"]["questions"]] == [
        "В ссылке ref=Telegram, а в шаблоне проекта — ref=Yandex. Какой ставить в ссылках кампании «РСЯ»?"
    ]
    # «Пропустить» — ref остаётся прежним и вопрос не повторяется.
    skipped = ai_agent.answer_questions(user, card["id"], skip=True)
    assert skipped["action"]["status"] == "rejected" and skipped["action"]["error"] == "Пропущено"
    assert _choice(db, s["network"]) == {"own": {}, "asked": {"ref": ["Telegram"]}}
    fake, _ = _turn(user, chat, monkeypatch, _call("update_text_ads", bulk, "c4"))
    told = json.loads(fake.calls[0][-1]["content"])
    assert told["skipped"] is True and told["executed"] is False
    assert [i["href"] for i in _pending(user, chat, "update_text_ads")["args"]["items"]] == [
        "https://shop.ru/a?ref=Yandex", "https://shop.ru/b?ref=Yandex", "https://shop.ru/c?ref=Yandex",
    ]


def test_ref_answered_by_text_or_message(db, monkeypatch):
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    href = "https://shop.ru/?ref=Telegram"
    _start(user, chat, "Сделай объявление", monkeypatch, _call("create_text_ad", _new_ad(s, href)))
    first = _pending(user, chat, "ask_questions")

    # Сообщение вместо выбора: действие не выполнено и выбор не записан — карточка появится снова.
    fake, _ = _start(user, chat, "А что такое ref?", monkeypatch, _call("create_text_ad", _new_ad(s, href), "c2"))
    told = _reply(fake, 0) if fake.calls[0][-1]["role"] == "tool" else json.loads(fake.calls[0][-2]["content"])
    assert told["ok"] is False and "не выбрал ref" in told["error"]
    assert _choice(db, s["search"]) == {}
    second = _pending(user, chat, "ask_questions")
    assert second["id"] != first["id"]

    # Ответ своими словами в поле карточки понимаем, если назван один из двух ref.
    ai_agent.answer_questions(user, second["id"], answers=[{"n": 1, "text": "ставь телеграмовский, Telegram"}])
    assert _choice(db, s["search"])["own"] == {"ref": "Telegram"}

    # Непонятный ответ ничего не закрепляет — модель читает его сама.
    other = _call("create_text_ad", _new_ad(s, "https://shop.ru/?ref=Vk"), "c3")
    _turn(user, chat, monkeypatch, other)
    third = _pending(user, chat, "ask_questions")
    ai_agent.answer_questions(user, third["id"], answers=[{"n": 1, "text": "а какая разница?"}])
    assert _choice(db, s["search"]) == {"own": {"ref": "Telegram"}, "asked": {"ref": ["Telegram", "Yandex"]}}
    fake, _ = _turn(user, chat, monkeypatch, _text("Разница в том, откуда придёт клиент."))
    assert "маркетолог не выбрал вариант" in json.loads(fake.calls[0][-1]["content"])["decided"][0]


def test_foreign_site_is_refused_not_replaced(db, monkeypatch):
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    sitelinks = [{"title": "Мы в Telegram", "href": "https://t.me/shop"}, {"title": "Цены", "href": "https://shop.ru/ceny?ref=Yandex"}]
    fake, out = _start(
        user, chat, "Сделай объявление", monkeypatch,
        _call("create_text_ad", _new_ad(s, "https://t.me/shop?ref=Telegram")),
        _call("update_text_ad", {"ad_row_id": s["search_ads"][0], "href": "https://other.ru/"}, "c2"),
        # Быстрая ссылка на другой сайт — можно: меняем только ссылки на сайт проекта.
        _call("create_text_ad", {**_new_ad(s, "https://shop.ru/"), "extras": {"sitelinks": sitelinks}}, "c3"),
    )
    assert "ведёт не на сайт проекта (shop.ru)" in _reply(fake, 1)["error"]
    assert "ведёт не на сайт проекта (shop.ru)" in _reply(fake, 2)["error"]
    proposal = _pending(user, chat, "create_text_ad")
    assert out["status"] == "waiting" and proposal["args"]["href"] == "https://shop.ru/?ref=Yandex"
    assert [link["href"] for link in proposal["args"]["extras"]["sitelinks"]] == ["https://t.me/shop", "https://shop.ru/ceny?ref=Yandex"]


def test_copy_keeps_source_links(db, monkeypatch):
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    args = {"campaign_row_id": s["search"], "variants": [{"name": "Б", "href": "https://shop.ru/?ref=Telegram"}]}
    fake, _ = _start(user, chat, "Сделай копию с ref=Telegram", monkeypatch, _call("create_campaign_variants", args), _text("Ок."))
    error = _reply(fake, 1)["error"]
    assert "В ссылке ref=Telegram, а у исходной кампании ref=Yandex" in error and "set_campaign_ref" in error
    assert not _open(user, chat, "ask_questions") and not _open(user, chat, "create_campaign_variants")


def test_new_campaign_gets_the_chosen_ref(db, monkeypatch):
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    _build(db, s, monkeypatch, upto="settings")
    spec = {"account_id": s["acc"], "spec": {"name": "Окна", "daily_budget_rub": 500, "negative_keywords": ["бесплатно"], "link_params": {"own": {"ref": "Hack"}}, "groups": [
        {"name": "Окна ПВХ", "region_ids": [213], "keywords": ["купить окна пвх", "окна в рассрочку"],
         "ad": {"titles": ["Окна от завода"], "texts": ["Замер в день заказа"], "href": "https://shop.ru/okna?ref=Telegram"}},
    ]}}
    _turn(user, chat, monkeypatch, _call("create_campaign", spec, "create"))
    card = _pending(user, chat, "ask_questions")
    [question] = card["args"]["questions"]
    assert question["question"] == "В ссылке ref=Telegram, а в шаблоне проекта — ref=Yandex. Какой ставить в ссылках новой кампании?"
    assert not _open(user, chat, "create_campaign")
    answered = ai_agent.answer_questions(user, card["id"], answers=[{"n": 1, "selected": [USE]}])
    assert answered["action"]["result"]["link_choice"] == {"own": {"ref": "Telegram"}, "asked": {"ref": ["Telegram", "Yandex"]}}

    _turn(user, chat, monkeypatch, _call("create_campaign", spec, "create2"))
    proposal = _pending(user, chat, "create_campaign")
    stored = proposal["args"]["spec"]
    # Выбор ставит сервис: то, что модель передала в link_params сама, отброшено.
    assert stored["link_params"] == {"own": {"ref": "Telegram"}, "asked": {"ref": ["Telegram", "Yandex"]}}
    assert stored["groups"][0]["ad"]["href"] == "https://shop.ru/okna?ref=Telegram"
    rows = {c["what"]: c["after"] for c in proposal["changes"]}
    assert rows["Группа «Окна ПВХ»"].endswith("https://shop.ru/okna?ref=Telegram")

    # Объявление без ссылки получит ссылку кампании — в карточке она показана целиком, с выбранным ref.
    ai_agent.decide_action(user, proposal["id"], approve=False)
    del spec["spec"]["groups"][0]["ad"]["href"]
    _turn(user, chat, monkeypatch, _call("create_campaign", spec, "create3"))
    proposal = _pending(user, chat, "create_campaign")
    assert proposal["args"]["spec"]["link_params"]["own"] == {"ref": "Telegram"}
    rows = {c["what"]: c["after"] for c in proposal["changes"]}
    assert rows["Группа «Окна ПВХ»"].endswith("https://shop.ru/?ref=Telegram")

    seen = {}
    row = _pending(user, chat, "create_campaign")
    with db.connection() as conn:
        draft = conn.execute("SELECT id FROM direct_campaigns WHERE campaign_id = 715000001").fetchone()["id"]
    monkeypatch.setattr(actions, "create_campaign", lambda user_id, **kw: seen.update(kw) or {"campaign": {"id": draft}, "status": "ok"})
    ai_agent.decide_action(user, row["id"], approve=True)
    _turn(user, chat, monkeypatch, _text("Черновик создан."))
    assert seen["spec"]["link_params"]["own"] == {"ref": "Telegram"}


def test_set_campaign_ref_replaces_ref_in_one_action(db, monkeypatch):
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    fake, out = _start(
        user, chat, "Замени ref на Telegram в Поиске", monkeypatch,
        _call("set_campaign_ref", {"campaign_row_ids": [s["search"]], "value": "Yandex"}),
        _call("set_campaign_ref", {"campaign_row_ids": [s["search"]], "value": "a b"}, "c2"),
        _call("set_campaign_ref", {"campaign_row_ids": [s["search"]], "value": "Telegram", "reason": "просьба"}, "c3"),
    )
    assert "уже стоит во всех ссылках" in _reply(fake, 1)["error"]
    assert "без пробелов" in _reply(fake, 2)["error"]
    proposal = _pending(user, chat, "set_campaign_ref")
    assert out["status"] == "waiting" and proposal["summary"] == "ref=Telegram в ссылках: «Поиск»; 2 объявления уйдут на модерацию"
    rows = [(c["what"], c["before"], c["after"]) for c in proposal["changes"]]
    assert rows[0] == ("«Поиск»: ref в ссылках", "Yandex", "Telegram")
    assert "адрес у 2 объявлений" in rows[1][2] and "тексты не меняются" in rows[1][2]

    fixed = []

    def fix(user_id, campaign_row_id, *, journal=True):
        # К этому моменту ref уже закреплён за кампанией: исправление идёт по её шаблону.
        fixed.append((campaign_row_id, links.template_href(links.campaign_template(user_id, campaign_row_id)), journal))
        steps = [{"op": "ad_update", "args": {"ad_row_id": s["search_ads"][0], "href": "https://shop.ru/?ref=Yandex"}}]
        return {"campaign_row_id": campaign_row_id, "name": "Поиск", "tracking_fixed": False, "groups_fixed": 0,
                "ads_fixed": 2, "sitelinks_fixed": 0, "errors": [], "status": "ok", "undo_steps": steps}

    monkeypatch.setattr(links, "fix_campaign_links", fix)
    ai_agent.decide_action(user, proposal["id"], approve=True)
    fake, _ = _turn(user, chat, monkeypatch, _text("Заменил."))
    done = json.loads(fake.calls[0][-1]["content"])
    assert done["ok"] is True and done["result"]["ads_fixed"] == 2 and done["result"]["value"] == "Telegram"
    assert fixed == [(s["search"], "https://shop.ru/?ref=Telegram", False)]
    assert _choice(db, s["search"]) == {"own": {"ref": "Telegram"}, "asked": {"ref": ["Telegram", "Yandex"]}}

    # В журнале — одна запись с откатом: прежний ref кампании и прежние адреса.
    [entry] = [e for e in list_action_logs(user) if e["action"] == "links"]
    assert entry["title"] == "Ссылки «Поиск»: ref=Telegram" and entry["undo"]["label"] == "Вернуть прежние ссылки"
    preview = undo.undo_preview(user, entry["id"])
    assert preview["available"] and any("ref" in str(step) for step in preview["steps"])
    assert undo._campaign_link_params(user, {"campaign_row_id": s["search"], "own": {"ref": None}}) == {"own": {}}
    assert _choice(db, s["search"])["own"] == {}

    # Директ не принял ни одной правки — ref за кампанией не закрепляется.
    def broken(user_id, campaign_row_id, *, journal=True):
        return {"errors": ["Объявление 701: отклонено"], "status": "error", "ads_fixed": 0, "sitelinks_fixed": 0, "undo_steps": []}

    monkeypatch.setattr(links, "fix_campaign_links", broken)
    with pytest.raises(Exception) as err:
        links.set_campaign_params(user, s["search"], {"ref": "Vk"})
    assert "отклонено" in str(getattr(err.value, "message", err.value))
    assert _choice(db, s["search"])["own"] == {}


def _network_ad(s, href):
    return {"adgroup_row_id": s["network_group"], "title": "Окна в сети", "text": "Замер в день заказа", "href": href}


def test_link_card_action_buttons_answer_the_question(db, monkeypatch):
    """Открытая до обновления вкладка рисовала вопрос о ref карточкой действия, и её кнопки отвечали
    «Ответьте в карточке вопросов» (чаты 95–97). Теперь они — ответ на вопрос."""
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    href = "https://shop.ru/?ref=Telegram"
    _start(user, chat, "Сделай объявление", monkeypatch, _call("create_text_ad", _new_ad(s, href)))
    card = _pending(user, chat, "ask_questions")
    # «Выполнить» — ref как в ссылке ИИ.
    answered = ai_agent.decide_action(user, card["id"], approve=True)
    assert answered["action"]["status"] == "done"
    assert _choice(db, s["search"]) == {"own": {"ref": "Telegram"}, "asked": {"ref": ["Telegram", "Yandex"]}}
    _turn(user, chat, monkeypatch, _call("create_text_ad", _new_ad(s, href), "c2"))
    assert _pending(user, chat, "create_text_ad")["args"]["href"] == href

    # «Сделать иначе» с комментарием, где ref назван ссылкой целиком, — тоже выбор.
    other = "https://shop.ru/?ref=X27dJxGSvlgT"
    ai_agent.decide_action(user, _pending(user, chat, "create_text_ad")["id"], approve=False)
    _turn(user, chat, monkeypatch, _call("create_text_ad", _network_ad(s, other), "c3"))
    card = _pending(user, chat, "ask_questions")
    answered = ai_agent.decide_action(user, card["id"], approve=False, comment=f"Выбираю эту REF: {other}")
    assert _choice(db, s["network"])["own"] == {"ref": "X27dJxGSvlgT"}
    # В карточке под вопросом — понятый вариант, а не «без ответа».
    use = card["args"]["link_choice"]["items"][0]["use"]
    assert answered["action"]["result"]["answers"] == [{"question": card["args"]["questions"][0]["question"], "answer": use}]
    fake, _ = _turn(user, chat, monkeypatch, _call("create_text_ad", _network_ad(s, other), "c4"))
    told = _reply(fake, 0)
    assert told["comment"] == f"Выбираю эту REF: {other}"
    assert told["decided"] == ["ref=X27dJxGSvlgT — закреплён за кампанией, ставь его во все её ссылки"]
    assert _pending(user, chat, "create_text_ad")["args"]["href"] == other

    # «Отклонить» без слов — пропуск: ref остаётся прежним, вопрос не повторяется.
    ai_agent.decide_action(user, _pending(user, chat, "create_text_ad")["id"], approve=False)
    with db.connection() as conn:
        conn.execute("UPDATE direct_campaigns SET link_params = '{}'::jsonb WHERE id = %s", (s["search"],))
    _turn(user, chat, monkeypatch, _call("create_text_ad", _new_ad(s, href), "c5"))
    card = _pending(user, chat, "ask_questions")
    skipped = ai_agent.decide_action(user, card["id"], approve=False)
    assert skipped["action"]["status"] == "rejected" and skipped["action"]["error"] == "Пропущено"
    assert _choice(db, s["search"]) == {"own": {}, "asked": {"ref": ["Telegram"]}}


def test_ref_named_in_a_chat_message_is_the_answer(db, monkeypatch):
    """Клиент написал ref в чат, а не в карточку: выбор записан, повтор действия идёт без нового вопроса.
    Раньше карточка закрывалась без выбора и появлялась снова — по кругу."""
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    href = "https://shop.ru/?ref=X27dJxGSvlgT"
    _start(user, chat, "Сделай объявление", monkeypatch, _call("create_text_ad", _new_ad(s, href)))
    card = _pending(user, chat, "ask_questions")

    fake, out = _start(user, chat, f"Выбираю эту REF: {href}", monkeypatch, _call("create_text_ad", _new_ad(s, href), "c2"))
    told = json.loads(fake.calls[0][-2]["content"])
    assert told["ok"] is True and told["answered_by_message"] is True and told["executed"] is False
    assert told["decided"] == ["ref=X27dJxGSvlgT — закреплён за кампанией, ставь его во все её ссылки"]
    closed = next(a for a in ai_agent.get_chat(user, chat)["actions"] if a["id"] == card["id"])
    assert closed["status"] == "done"
    use = card["args"]["link_choice"]["items"][0]["use"]
    assert closed["result"]["answers"] == [{"question": card["args"]["questions"][0]["question"], "answer": use}]
    assert _choice(db, s["search"]) == {"own": {"ref": "X27dJxGSvlgT"}, "asked": {"ref": ["X27dJxGSvlgT", "Yandex"]}}
    assert out["status"] == "waiting" and not _open(user, chat, "ask_questions")
    assert _pending(user, chat, "create_text_ad")["args"]["href"] == href

    # Шаблонный ref, названный в сообщении, — тоже ответ: ref остаётся прежним.
    ai_agent.decide_action(user, _pending(user, chat, "create_text_ad")["id"], approve=False)
    vk = "https://shop.ru/?ref=Vk"
    _turn(user, chat, monkeypatch, _call("create_text_ad", _network_ad(s, vk), "c3"))
    assert _open(user, chat, "ask_questions")
    _start(user, chat, "оставь Yandex", monkeypatch, _call("create_text_ad", _network_ad(s, vk), "c4"))
    assert _choice(db, s["network"]) == {"own": {}, "asked": {"ref": ["Vk"]}}
    assert _pending(user, chat, "create_text_ad")["args"]["href"] == "https://shop.ru/?ref=Yandex"


def test_parallel_calls_with_the_same_ref_give_one_card(db, monkeypatch):
    """19 объявлений одним шагом с чужим ref давали 19 одинаковых карточек выбора (чат 112). Теперь вопрос один,
    остальные вызовы ждут того же ответа; другая кампания — свой вопрос."""
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    href = "https://shop.ru/?ref=Telegram"
    step = {"content": "", "tool_calls": [
        {"id": f"p{n}", "name": "create_text_ad", "arguments": json.dumps(_new_ad(s, href, title=f"Окна {n}"))}
        for n in (1, 2, 3)
    ] + [{"id": "p4", "name": "create_text_ad", "arguments": json.dumps(_network_ad(s, href))}]}
    fake, out = _start(user, chat, "Сделай объявления", monkeypatch, step)
    assert out["status"] == "waiting"
    cards = _open(user, chat, "ask_questions")
    assert sorted(q["question"] for c in cards for q in c["args"]["questions"]) == [
        "В ссылке ref=Telegram, а в шаблоне проекта — ref=Yandex. Какой ставить в ссылках кампании «Поиск»?",
        "В ссылке ref=Telegram, а в шаблоне проекта — ref=Yandex. Какой ставить в ссылках кампании «РСЯ»?",
    ]
    first = next(c for c in cards if "«Поиск»" in c["args"]["questions"][0]["question"])
    assert first["tool_call_id"] == "p1"

    # Один ответ на «Поиск» — и повтор всех вызовов даёт карточки объявлений, без новых вопросов.
    ai_agent.answer_questions(user, first["id"], answers=[{"n": 1, "selected": [USE]}])
    other = next(c for c in cards if c["id"] != first["id"])
    ai_agent.answer_questions(user, other["id"], skip=True)
    assert _choice(db, s["search"])["own"] == {"ref": "Telegram"}
    retry = {"content": "", "tool_calls": [
        {"id": f"r{n}", "name": "create_text_ad", "arguments": json.dumps(_new_ad(s, href, title=f"Окна {n}"))}
        for n in (1, 2, 3)
    ]}
    fake, out = _turn(user, chat, monkeypatch, retry)
    waiting = [json.loads(m["content"]) for m in fake.calls[0] if m["role"] == "tool" and m["tool_call_id"] in ("p2", "p3")]
    assert len(waiting) == 2 and all(w["waiting_for_ref_choice"] and w["executed"] is False for w in waiting)
    assert out["status"] == "waiting" and not _open(user, chat, "ask_questions")
    assert [a["args"]["href"] for a in _open(user, chat, "create_text_ad")] == [href] * 3


def test_ref_named_in_chat_is_used_without_a_card(db, monkeypatch):
    """Маркетолог написал в чате, какой ref ставить (чаты 125 и 127): шаблон проекта — только по умолчанию,
    его ref ставится без карточки выбора и закрепляется за кампанией. Раньше была карточка «какой ставить»."""
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    href = "https://shop.ru/tarify?ref=CiYGaAwdeCMf&utm_source=tg"
    _fake, out = _start(
        user, chat, "Все ссылки должны быть такими: https://shop.ru/?ref=CiYGaAwdeCMf", monkeypatch,
        _call("create_text_ad", _new_ad(s, href)),
    )
    assert out["status"] == "waiting" and not _open(user, chat, "ask_questions")
    assert _pending(user, chat, "create_text_ad")["args"]["href"] == "https://shop.ru/tarify?ref=CiYGaAwdeCMf"
    assert _choice(db, s["search"]) == {"own": {"ref": "CiYGaAwdeCMf"}, "asked": {"ref": ["CiYGaAwdeCMf", "Yandex"]}}

    # Шаблонный ref в следующей ссылке модели — не его выбор: ставится ref маркетолога, без вопроса.
    ai_agent.decide_action(user, _pending(user, chat, "create_text_ad")["id"], approve=False)
    edit = _call("update_text_ad", {"ad_row_id": s["search_ads"][0], "href": "https://shop.ru/?ref=Yandex"}, "c2")
    _turn(user, chat, monkeypatch, edit)
    assert _pending(user, chat, "update_text_ad")["args"]["href"] == "https://shop.ru/?ref=CiYGaAwdeCMf"
    assert not _open(user, chat, "ask_questions")

    # Велел поставить другой — ставим его, без отказа и без подмены.
    ai_agent.decide_action(user, _pending(user, chat, "update_text_ad")["id"], approve=False)
    edit = _call("update_text_ad", {"ad_row_id": s["search_ads"][0], "href": "https://shop.ru/?ref=Vk"}, "c3")
    _start(user, chat, "В Поиске поставь ref=Vk", monkeypatch, edit)
    assert _pending(user, chat, "update_text_ad")["args"]["href"] == "https://shop.ru/?ref=Vk"
    assert not _open(user, chat, "ask_questions") and _choice(db, s["search"])["own"] == {"ref": "Vk"}


def test_keep_template_ref_said_in_chat_and_later_decisions_win(db, monkeypatch):
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    # «Оставь шаблонный» — ref из ссылки модели не ставится и вопроса нет.
    _start(user, chat, "Ссылки оставь с ref=Yandex", monkeypatch, _call("create_text_ad", _new_ad(s, "https://shop.ru/?ref=Telegram")))
    assert _pending(user, chat, "create_text_ad")["args"]["href"] == "https://shop.ru/?ref=Yandex"
    assert not _open(user, chat, "ask_questions") and _choice(db, s["search"]) == {}
    ai_agent.decide_action(user, _pending(user, chat, "create_text_ad")["id"], approve=False)

    _start(user, chat, "Нет, ставь ref=Telegram", monkeypatch, _call("create_text_ad", _new_ad(s, "https://shop.ru/?ref=Telegram"), "c2"))
    assert _choice(db, s["search"])["own"] == {"ref": "Telegram"}
    ai_agent.decide_action(user, _pending(user, chat, "create_text_ad")["id"], approve=False)

    # Потом ref кампании сменили на Vk: прежнее «ставь ref=Telegram» его не перебивает.
    def fix(user_id, campaign_row_id, *, journal=True):
        return {"campaign_row_id": campaign_row_id, "name": "Поиск", "tracking_fixed": False, "groups_fixed": 0,
                "ads_fixed": 2, "sitelinks_fixed": 0, "errors": [], "status": "ok", "undo_steps": []}

    monkeypatch.setattr(links, "fix_campaign_links", fix)
    swap = _call("set_campaign_ref", {"campaign_row_ids": [s["search"]], "value": "Vk", "reason": "просьба"}, "c3")
    _start(user, chat, "Замени ref в Поиске на Vk", monkeypatch, swap)
    ai_agent.decide_action(user, _pending(user, chat, "set_campaign_ref")["id"], approve=True)
    _turn(user, chat, monkeypatch, _text("Заменил."))
    assert _choice(db, s["search"])["own"] == {"ref": "Vk"}
    _start(user, chat, "Сделай ещё объявление", monkeypatch, _call("create_text_ad", _new_ad(s, "https://shop.ru/?ref=Telegram"), "c4"))
    assert _pending(user, chat, "create_text_ad")["args"]["href"] == "https://shop.ru/?ref=Vk"
    assert not _open(user, chat, "ask_questions") and _choice(db, s["search"])["own"] == {"ref": "Vk"}


def test_ref_named_in_chat_goes_to_the_new_campaign(db, monkeypatch):
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    _build(db, s, monkeypatch, upto="settings")
    spec = {"account_id": s["acc"], "spec": {"name": "Окна", "daily_budget_rub": 500, "negative_keywords": ["бесплатно"], "groups": [
        {"name": "Окна ПВХ", "region_ids": [213], "keywords": ["купить окна пвх", "окна в рассрочку"],
         "ad": {"titles": ["Окна от завода"], "texts": ["Замер в день заказа"], "href": "https://shop.ru/okna?ref=Telegram"}},
    ]}}
    _turn(user, chat, monkeypatch, _text("Настройки согласованы. Какую ссылку ставить?"))
    _start(user, chat, "Ссылка для кампании — https://shop.ru/okna?ref=Telegram", monkeypatch, _call("create_campaign", spec, "create"))
    assert not _open(user, chat, "ask_questions")
    stored = _pending(user, chat, "create_campaign")["args"]["spec"]
    assert stored["link_params"] == {"own": {"ref": "Telegram"}, "asked": {"ref": ["Telegram", "Yandex"]}}
    assert stored["groups"][0]["ad"]["href"] == "https://shop.ru/okna?ref=Telegram"


def test_foreign_site_given_by_the_marketer_is_used(db, monkeypatch):
    """Ссылку на другой сайт, которую маркетолог дал сам, ставим как есть — раньше это был отказ."""
    s = _links_seed(db)
    user, chat = s["user"], s["chat"]
    ad = _call("create_text_ad", _new_ad(s, "https://t.me/shop?start=ad"))
    _start(user, chat, "Сделай объявление со ссылкой на наш канал t.me/shop", monkeypatch, ad)
    assert _pending(user, chat, "create_text_ad")["args"]["href"] == "https://t.me/shop?start=ad"
    assert not _open(user, chat, "ask_questions")


def test_pin_href_params(db):
    """Ref согласованных посадочных сборки закрепляется за кампанией, только если он во всех ссылках один."""
    s = _links_seed(db)
    user, cid = s["user"], s["search"]
    assert links.pin_href_params(user, cid, ["https://shop.ru/a?ref=Tg", "https://shop.ru/b?ref=Vk"]) is None
    assert links.pin_href_params(user, cid, ["https://t.me/x?ref=Tg", None, "https://shop.ru/b", "https://shop.ru/?ref=Yandex"]) is None
    assert _choice(db, cid) == {}
    hrefs = ["https://shop.ru/a?ref=Tg", "https://www.shop.ru/b?ref=Tg&utm_source=x", "https://shop.ru/c"]
    assert links.pin_href_params(user, cid, hrefs) == {"own": {"ref": "Tg"}, "asked": {"ref": ["Tg", "Yandex"]}}
    assert links.pin_href_params(user, cid, hrefs) is None  # уже закреплён
    assert links.template_href(links.campaign_template(user, cid)) == "https://shop.ru/?ref=Tg"
    # Шаблонный ref в ссылках — кампания снова по шаблону.
    assert links.pin_href_params(user, cid, ["https://shop.ru/?ref=Yandex"]) == {"own": {}, "asked": {"ref": ["Tg", "Yandex"]}}
