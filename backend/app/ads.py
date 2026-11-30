"""Объявления Яндекс Директа: текстовые (TextAd), комбинаторные (ResponsiveAd) и графические.

В ЕПК с 30.06.2026 текстово-графические объявления только редактируются, новые — комбинаторные
(RESPONSIVE_AD): до 7 заголовков, до 3 текстов, до 5 картинок. В текстовых группах новые объявления
тоже комбинаторные: TextAd Директ сам переделывает в комбинаторное, и у него остаются один заголовок
и один текст. Читаем их через ResponsiveAdFieldNames: без него Директ отдаёт комбинаторное как TextAd
с первым заголовком, текстом и картинкой, а правка через TextAd оставляет в объявлении по одному варианту.
"""

from __future__ import annotations

import json
import logging

from psycopg.types.json import Jsonb

from app import ad_extras, direct_api, links
from app.adgroups import _adgroup_row
from app.db import pool
from app.journal import campaigns_of, log_action
from app.sync_runs import finish_run, start_run
from app.yandex import YandexError, get_connection_access_token

log = logging.getLogger("app.ads")


def _call(access_token: str, client_login: str, method: str, params: dict) -> dict:
    # Комбинаторные add/update v5 отклоняет («не поддерживается в v5, используйте v501»).
    responsive = any("ResponsiveAd" in ad for ad in params.get("Ads") or [])
    return direct_api.call(access_token, client_login, "ads", method, params, version="v501" if responsive else "v5")


AD_FIELDS = ["Id", "AdGroupId", "Type", "State", "Status", "StatusClarification"]
# *Moderation — итог модерации дополнений объявления: быстрые ссылки, картинка, визитка (Status + StatusClarification).
TEXT_AD_FIELDS = [
    "Title", "Title2", "Text", "Href", "AdImageHash", "SitelinkSetId",
    "SitelinksModeration", "AdImageModeration", "VCardModeration",
]
RESPONSIVE_AD_FIELDS = ["Titles", "Texts", "Href", "AdImages", "SitelinkSetId"]
TEXT_IMAGE_AD_FIELDS = ["Href", "AdImageHash"]
# Поля ads.get для списков: без ResponsiveAdFieldNames комбинаторные теряют варианты.
AD_GET_FIELDS = {
    "FieldNames": AD_FIELDS,
    "TextAdFieldNames": TEXT_AD_FIELDS,
    "ResponsiveAdFieldNames": RESPONSIVE_AD_FIELDS,
    "TextImageAdFieldNames": TEXT_IMAGE_AD_FIELDS,
}

# Пределы Директа: заголовок до 56 символов, текст до 81, у комбинаторного до 7 заголовков и 3 текстов.
TITLE_LEN = 56
TITLE2_LEN = 30
TEXT_LEN = 81
MAX_TITLES = 7
MAX_TEXTS = 3
# «Узкие» знаки: в тексте и заголовке 2 Директ их не считает — до 81 (30) знаков без них плюс до 15 узких;
# в заголовке 1 считает все (ads.add, TextAdAdd и ResponsiveAdAdd). Сервис считал все знаки и отклонял тексты
# на 82–85 знаков, которые Директ принимает (чаты 109, 110, 116, 119).
NARROW_CHARS = frozenset('!,.;:"')
MAX_NARROW = 15


def direct_size(text: str, *, narrow: bool) -> int:
    """Длина по правилам Директа; narrow — «узкие» знаки не считаются (текст, заголовок 2)."""
    return sum(ch not in NARROW_CHARS for ch in text) if narrow else len(text)


def length_problem(text: str, length: int, *, narrow: bool) -> str:
    """Почему Директ не примет текст по длине («84 символов без «узких» !,.;:", в Директе до 81»); пусто — примет."""
    size = direct_size(text, narrow=narrow)
    if size > length:
        how = ' без «узких» !,.;:"' if narrow else ""
        return f"{size} символов{how}, в Директе до {length}"
    if narrow and len(text) - size > MAX_NARROW:
        return f'{len(text) - size} «узких» знаков !,.;:", в Директе до {MAX_NARROW}'
    return ""
# В AdGroupIds у ads.get не больше 1000 групп.
GET_GROUPS = 1000

_RESULT_KEYS = {
    "suspend": "SuspendResults",
    "resume": "ResumeResults",
    "archive": "ArchiveResults",
    "unarchive": "UnarchiveResults",
    "delete": "DeleteResults",
}


def clean_variants(values, limit: int, length: int, what: str = "вариантов") -> list[str]:
    """Варианты заголовков или текстов без пустых и повторов. Длиннее предела Директа или больше limit —
    ошибка, а не обрезка: оборванный посреди слова текст должен переписать человек или ИИ."""
    narrow = length == TEXT_LEN  # у текстов «узкие» знаки не считаются, у заголовков — считаются
    out: list[str] = []
    for value in values or []:
        text = str(value or "").strip()
        if not text or text in out:
            continue
        problem = length_problem(text, length, narrow=narrow)
        if problem:
            raise YandexError("args", f"«{text}» — {problem}: сократи")
        out.append(text)
    if len(out) > limit:
        raise YandexError("args", f"{what.capitalize()} в объявлении — не больше {limit}, передано {len(out)}")
    return out


def clean_title2(value) -> str:
    text = str(value or "").strip()
    problem = length_problem(text, TITLE2_LEN, narrow=True)
    if problem:
        raise YandexError("args", f"Заголовок 2 «{text}» — {problem}: сократи")
    return text


def _href(value: str | None) -> str:
    href = (value or "").strip()[:1024]
    if href and not href.startswith("http://") and not href.startswith("https://"):
        href = "https://" + href
    return href


def _first_error(result: dict, key: str) -> str | None:
    errors = direct_api.item_errors(result, key)
    return errors[0][1] if errors else None


def fetch_ads(access_token: str, client_login: str, adgroup_ids: list[int]) -> list[dict]:
    items: list[dict] = []
    for part in direct_api.chunks(list(adgroup_ids), GET_GROUPS):
        items.extend(
            direct_api.get_all(
                access_token, client_login, "ads", {"SelectionCriteria": {"AdGroupIds": part}, **AD_GET_FIELDS}, "Ads"
            )
        )
    return ad_extras.attach_sitelink_hrefs(access_token, client_login, parse_ads(items))


def fetch_ad(access_token: str, client_login: str, ad_id: int) -> dict | None:
    """Объявление как оно сейчас в Директе — или None, если его там нет."""
    result = _call(access_token, client_login, "get", {"SelectionCriteria": {"Ids": [int(ad_id)]}, **AD_GET_FIELDS})
    found = parse_ads(result.get("Ads") or [])
    return found[0] if found else None


def parse_ads(raw: list[dict]) -> list[dict]:
    """Объявления из ответа ads.get → строки для upsert_ads."""
    items = []
    for item in raw:
        aid = item.get("Id")
        if aid is None:
            continue
        ad_type = str(item.get("Type") or "")
        responsive = item.get("ResponsiveAd") or {}
        text_ad = item.get("TextAd") or {}
        image_ad = item.get("TextImageAd") or {}
        title2 = ""
        if responsive:
            ad_type = ad_type if ad_type and ad_type != "TEXT_AD" else "RESPONSIVE_AD"
            titles = [str(t.get("Title") or "") for t in responsive.get("Titles") or [] if t.get("Title")]
            texts = [str(t.get("Text") or "") for t in responsive.get("Texts") or [] if t.get("Text")]
            images = [
                str(i.get("ImageHash"))
                for i in (responsive.get("AdImages") or {}).get("Items") or []
                if i.get("ImageHash")
            ]
            href = responsive.get("Href")
            sitelink_set = responsive.get("SitelinkSetId")
        elif text_ad:
            titles = [str(text_ad["Title"])] if text_ad.get("Title") else []
            texts = [str(text_ad["Text"])] if text_ad.get("Text") else []
            images = [str(text_ad["AdImageHash"])] if text_ad.get("AdImageHash") else []
            title2 = str(text_ad.get("Title2") or "")
            href = text_ad.get("Href")
            sitelink_set = text_ad.get("SitelinkSetId")
        else:
            titles, texts = [], []
            images = [str(image_ad["AdImageHash"])] if image_ad.get("AdImageHash") else []
            href = image_ad.get("Href")
            sitelink_set = None
        items.append(
            {
                "ad_id": int(aid),
                "adgroup_id": int(item.get("AdGroupId") or 0),
                "type": ad_type,
                "state": str(item.get("State") or ""),
                "status": str(item.get("Status") or ""),
                # Причина отказа или пояснение статуса словами Директа.
                "status_clarification": str(item.get("StatusClarification") or "").strip(),
                "moderation": rejected_extensions(text_ad),
                "title": titles[0] if titles else "",
                "title2": title2,
                "text": texts[0] if texts else "",
                "href": str(href or ""),
                "titles": titles,
                "texts": texts,
                "image_hashes": images,
                "sitelink_set_id": int(sitelink_set or 0) or None,
            }
        )
    return items


# Дополнения объявления, у которых своя модерация, — названия для причины отказа.
EXTENSION_MODERATION = {
    "SitelinksModeration": "Быстрые ссылки",
    "AdImageModeration": "Картинка",
    "VCardModeration": "Визитка",
}


def rejected_extensions(block: dict) -> list[dict]:
    """Отклонённые дополнения объявления: [{"what": "Быстрые ссылки", "reason": "…"}]."""
    out = []
    for key, what in EXTENSION_MODERATION.items():
        mod = block.get(key) or {}
        if str(mod.get("Status") or "") == "REJECTED":
            out.append({"what": what, "reason": str(mod.get("StatusClarification") or "").strip()})
    return out


def upsert_ads(user_id: int, account_id: int, adgroup_row_by_direct_id: dict[int, int], items: list[dict]) -> int:
    count = 0
    with pool.connection() as conn:
        for item in items:
            adgroup_row_id = adgroup_row_by_direct_id.get(int(item["adgroup_id"]))
            if not adgroup_row_id:
                continue
            conn.execute(
                """
                INSERT INTO direct_ads (
                    user_id, account_id, adgroup_row_id, ad_id,
                    type, state, status, title, title2, text, href,
                    titles, texts, image_hashes, sitelink_set_id, sitelink_hrefs,
                    status_clarification, moderation, synced_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (account_id, ad_id) DO UPDATE SET
                    adgroup_row_id = EXCLUDED.adgroup_row_id,
                    type = EXCLUDED.type,
                    state = EXCLUDED.state,
                    status = EXCLUDED.status,
                    status_clarification = EXCLUDED.status_clarification,
                    moderation = EXCLUDED.moderation,
                    title = EXCLUDED.title,
                    title2 = EXCLUDED.title2,
                    text = EXCLUDED.text,
                    href = EXCLUDED.href,
                    titles = EXCLUDED.titles,
                    texts = EXCLUDED.texts,
                    image_hashes = EXCLUDED.image_hashes,
                    sitelink_set_id = EXCLUDED.sitelink_set_id,
                    -- Адреса набора не прочитались — прежние годятся, только если набор тот же.
                    sitelink_hrefs = CASE
                        WHEN EXCLUDED.sitelink_hrefs IS NOT NULL THEN EXCLUDED.sitelink_hrefs
                        WHEN direct_ads.sitelink_set_id IS NOT DISTINCT FROM EXCLUDED.sitelink_set_id
                            THEN direct_ads.sitelink_hrefs
                    END,
                    synced_at = NOW()
                """,
                (
                    user_id,
                    account_id,
                    adgroup_row_id,
                    item["ad_id"],
                    item.get("type") or "",
                    item.get("state") or "",
                    item.get("status") or "",
                    item.get("title") or "",
                    item.get("title2") or "",
                    item.get("text") or "",
                    item.get("href") or "",
                    Jsonb(list(item.get("titles") or [])),
                    Jsonb(list(item.get("texts") or [])),
                    Jsonb(list(item.get("image_hashes") or [])),
                    item.get("sitelink_set_id"),
                    Jsonb(item["sitelink_hrefs"]) if item.get("sitelink_hrefs") is not None else None,
                    str(item.get("status_clarification") or ""),
                    Jsonb(list(item.get("moderation") or [])),
                ),
            )
            count += 1
    return count


def sync_campaign_ads(user_id: int, campaign_row_id: int) -> dict:
    with pool.connection() as conn:
        groups = conn.execute(
            """
            SELECT g.id, g.adgroup_id, g.account_id, a.connection_id, a.client_login
            FROM direct_adgroups g
            JOIN direct_accounts a ON a.id = g.account_id
            WHERE g.user_id = %s AND g.campaign_row_id = %s
            """,
            (user_id, campaign_row_id),
        ).fetchall()
    if not groups:
        return {"ads": 0, "status": "ok"}
    run_id = start_run(user_id=user_id, kind="direct_ads", target_id=campaign_row_id)
    try:
        token = get_connection_access_token(groups[0]["connection_id"], user_id)
        client_login = groups[0]["client_login"]
        account_id = groups[0]["account_id"]
        map_ids = {int(g["adgroup_id"]): int(g["id"]) for g in groups}
        items = fetch_ads(token, client_login, list(map_ids.keys()))
        n = upsert_ads(user_id, account_id, map_ids, items)
        finish_run(run_id, status="ok", meta={"ads": n})
        return {"ads": n, "status": "ok"}
    except YandexError as exc:
        finish_run(run_id, status="error", error=exc.code)
        raise
    except Exception as exc:
        log.exception("sync ads")
        finish_run(run_id, status="error", error="direct")
        raise YandexError("direct") from exc


def list_ads(user_id: int, *, campaign_row_id: int | None = None, adgroup_row_id: int | None = None) -> list[dict]:
    clauses = ["ad.user_id = %s"]
    params: list = [user_id]
    if adgroup_row_id is not None:
        clauses.append("ad.adgroup_row_id = %s")
        params.append(adgroup_row_id)
    if campaign_row_id is not None:
        clauses.append("g.campaign_row_id = %s")
        params.append(campaign_row_id)
    where = " AND ".join(clauses)
    with pool.connection() as conn:
        rows = conn.execute(
            f"""
            SELECT ad.*, g.name AS adgroup_name, g.adgroup_id
            FROM direct_ads ad
            JOIN direct_adgroups g ON g.id = ad.adgroup_row_id
            WHERE {where}
            ORDER BY ad.id DESC
            """,
            params,
        ).fetchall()
    return [_public(r) for r in rows]


# Группы, куда Директ принимает комбинаторные объявления (ads.add v501); тип группы не синхронизирован —
# смотрим на тип кампании.
RESPONSIVE_GROUP_TYPES = ("TEXT_AD_GROUP", "UNIFIED_AD_GROUP")
RESPONSIVE_CAMPAIGN_TYPES = ("TEXT_CAMPAIGN", "UNIFIED_CAMPAIGN")


def new_ad_type(group: dict) -> str:
    """Тип нового объявления в группе: в текстовых группах и ЕПК — комбинаторное."""
    if group.get("type"):
        responsive = group["type"] in RESPONSIVE_GROUP_TYPES
    else:
        responsive = group.get("campaign_type") in RESPONSIVE_CAMPAIGN_TYPES
    return "RESPONSIVE_AD" if responsive else "TEXT_AD"


def create_text_ad(
    user_id: int,
    *,
    adgroup_row_id: int,
    href: str,
    title: str = "",
    text: str = "",
    title2: str = "",
    titles: list[str] | None = None,
    texts: list[str] | None = None,
    extras: dict | None = None,
) -> dict:
    """Новое объявление: в текстовых группах и ЕПК — комбинаторное со всеми вариантами (второго
    заголовка в нём нет — title2 не ставится), в остальных — TextAd с одним заголовком и текстом.
    extras — быстрые ссылки, уточнения и картинки: {sitelinks, callouts, image_hashes}."""
    group = _adgroup_row(user_id, adgroup_row_id)
    ad_type = new_ad_type(group)
    responsive = ad_type == "RESPONSIVE_AD"
    titles_n = clean_variants(titles or [title], MAX_TITLES if responsive else 1, TITLE_LEN, "заголовков")
    texts_n = clean_variants(texts or [text], MAX_TEXTS if responsive else 1, TEXT_LEN, "текстов")
    title2_n = "" if responsive else clean_title2(title2)
    href_n = _href(href)
    # Шаблон ссылки сайта — по умолчанию: чего в ссылке нет (ref, сам адрес), то из шаблона кампании; ref,
    # указанный в ссылке, остаётся (его дал маркетолог — сборка или ИИ-агент проверили это до вызова); utm —
    # в параметрах кампании. Раньше ref подменялся шаблонным молча.
    template = links.campaign_template(user_id, int(group["campaign_row_id"]))
    ad_template = template
    if template:
        href_n = links.fill_href(href_n, template)
        given = links.given_params(href_n, template)
        ad_template = links.with_own(template, given) if given else template
    if not titles_n or not texts_n or not href_n:
        raise YandexError("empty")
    extras_n = ad_extras.clean_extras(extras, ad_type)
    if ad_template and extras_n.get("sitelinks"):
        # Быстрые ссылки на тот же сайт без ref — с тем же ref, что и ссылка объявления; чужие адреса не трогаем.
        extras_n["sitelinks"] = [
            {**link, "href": links.fill_href(link["href"], ad_template)} if links.same_site(link["href"], ad_template) else link
            for link in extras_n["sitelinks"]
        ]
    token = get_connection_access_token(group["connection_id"], user_id)
    resolved = ad_extras.resolve(token, group["client_login"], extras_n) if extras_n else {}
    if responsive:
        payload = {"ResponsiveAd": {"Titles": titles_n, "Texts": texts_n, "Href": href_n, **ad_extras.add_fields(resolved, ad_type)}}
    else:
        text_ad: dict = {"Title": titles_n[0], "Text": texts_n[0], "Href": href_n, "Mobile": "NO"}
        if title2_n:
            text_ad["Title2"] = title2_n
        payload = {"TextAd": {**text_ad, **ad_extras.add_fields(resolved, ad_type)}}
    images = list(resolved.get("image_hashes") or [])
    set_id = resolved.get("sitelink_set_id")
    # Адреса набора, взятого у другого объявления, узнаем при следующей синхронизации.
    hrefs = [link["href"] for link in extras_n["sitelinks"]] if "sitelinks" in extras_n else None
    hrefs = [] if not set_id else hrefs
    result = _call(token, group["client_login"], "add", {"Ads": [{"AdGroupId": int(group["adgroup_id"]), **payload}]})
    error = _first_error(result, "AddResults")
    add = (result.get("AddResults") or [{}])[0]
    if error or not add.get("Id"):
        log.warning("ads.add fail: %s", add)
        raise YandexError("direct", error)
    ad_id = int(add["Id"])
    with pool.connection() as conn:
        row = conn.execute(
            """
            INSERT INTO direct_ads (
                user_id, account_id, adgroup_row_id, ad_id,
                type, state, status, title, title2, text, href,
                titles, texts, image_hashes, sitelink_set_id, sitelink_hrefs, synced_at
            )
            VALUES (%s, %s, %s, %s, %s, 'OFF', '', %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (account_id, ad_id) DO UPDATE SET
                type = EXCLUDED.type, title = EXCLUDED.title, title2 = EXCLUDED.title2,
                text = EXCLUDED.text, href = EXCLUDED.href, titles = EXCLUDED.titles,
                texts = EXCLUDED.texts, image_hashes = EXCLUDED.image_hashes,
                sitelink_set_id = EXCLUDED.sitelink_set_id, sitelink_hrefs = EXCLUDED.sitelink_hrefs,
                synced_at = NOW()
            RETURNING *
            """,
            (
                user_id,
                group["account_id"],
                adgroup_row_id,
                ad_id,
                ad_type,
                titles_n[0],
                title2_n,
                texts_n[0],
                href_n,
                Jsonb(titles_n),
                Jsonb(texts_n),
                Jsonb(images),
                set_id,
                Jsonb(hrefs) if hrefs is not None else None,
            ),
        ).fetchone()
    log_action(
        user_id,
        "ads",
        {
            "adgroup_row_id": adgroup_row_id,
            "campaign_row_id": group["campaign_row_id"],
            "title": titles_n[0],
            "titles": titles_n,
            "texts": texts_n,
            "href": href_n,
            **({"extras": extras_n} if extras_n else {}),
        },
        {"ad_id": ad_id},
        "ok",
        title=f"Объявление в группу «{group['name']}»: «{titles_n[0]}»",
        undo={
            "label": "Удалить объявление",
            "danger": True,
            "steps": [{"op": "ads_action", "args": {"ad_row_ids": [row["id"]], "action": "delete"}}],
        },
        targets=[f"ad:{row['id']}", f"adgroup:{adgroup_row_id}"],
    )
    return _public(row)


def _replace_first(current: list[str], value: str) -> list[str]:
    return [value] + current[1:] if current else [value]


def update_text_ad(
    user_id: int,
    ad_row_id: int,
    *,
    title: str | None = None,
    title2: str | None = None,
    text: str | None = None,
    href: str | None = None,
    titles: list[str] | None = None,
    texts: list[str] | None = None,
    extras: dict | None = None,
) -> dict:
    """Правка объявления. Комбинаторное правим через ResponsiveAd целиком — иначе Директ
    оставит в нём по одному заголовку, тексту и картинке. extras: ключ есть — заменить,
    пустой список — снять; для отката — готовые sitelink_set_id и callout_ids."""
    row = _ad_row(user_id, ad_row_id)
    token = get_connection_access_token(row["connection_id"], user_id)
    # Читаем объявление из Директа: тип в базе мог устареть (ТГО обновляются до комбинаторных),
    # а варианты — поменяться в интерфейсе Директа после синхронизации.
    current = fetch_ad(token, row["client_login"], int(row["ad_id"])) or {
        "type": row.get("type") or "",
        "title": row.get("title") or "",
        "title2": row.get("title2") or "",
        "text": row.get("text") or "",
        "href": row.get("href") or "",
        "titles": list(row.get("titles") or []),
        "texts": list(row.get("texts") or []),
    }
    cur_titles = list(current.get("titles") or ([current["title"]] if current.get("title") else []))
    cur_texts = list(current.get("texts") or ([current["text"]] if current.get("text") else []))
    responsive = current.get("type") == "RESPONSIVE_AD"
    max_titles, max_texts = (MAX_TITLES, MAX_TEXTS) if responsive else (1, 1)
    new_titles = None
    if titles is not None:
        new_titles = clean_variants(titles, max_titles, TITLE_LEN, "заголовков")
    elif title is not None:
        new_titles = clean_variants(_replace_first(cur_titles, title), max_titles, TITLE_LEN, "заголовков")
    new_texts = None
    if texts is not None:
        new_texts = clean_variants(texts, max_texts, TEXT_LEN, "текстов")
    elif text is not None:
        new_texts = clean_variants(_replace_first(cur_texts, text), max_texts, TEXT_LEN, "текстов")
    if new_titles == [] or new_texts == []:
        raise YandexError("empty")
    href_n = _href(href) if href is not None else None
    title2_n = clean_title2(title2) if title2 is not None and not responsive else None

    changes: dict = {}
    if new_titles is not None:
        changes["titles"] = new_titles
    if new_texts is not None:
        changes["texts"] = new_texts
    if title2_n is not None:
        changes["title2"] = title2_n
    if href_n is not None:
        changes["href"] = href_n
    ad_type = "RESPONSIVE_AD" if responsive else "TEXT_AD"
    extras_n = ad_extras.clean_extras(extras, ad_type)
    if not changes and not extras_n:
        raise YandexError("empty")
    refs: dict = {}
    extra_fields: dict = {}
    resolved: dict = {}
    if extras_n:
        refs = ad_extras._ad_refs(token, row["client_login"], int(row["ad_id"]))
        resolved = ad_extras.resolve(token, row["client_login"], extras_n)
        extra_fields = ad_extras.update_fields(resolved, refs, ad_type)
    if not changes and not extra_fields:
        return _public(row)

    if responsive:
        ad: dict = {}
        if new_titles is not None:
            ad["Titles"] = new_titles
        if new_texts is not None:
            ad["Texts"] = new_texts
        if href_n is not None:
            ad["Href"] = href_n
        payload = {"ResponsiveAd": {**ad, **extra_fields}}
    else:
        ad = {}
        if new_titles is not None:
            ad["Title"] = new_titles[0]
        if title2_n is not None:
            ad["Title2"] = title2_n
        if new_texts is not None:
            ad["Text"] = new_texts[0]
        if href_n is not None:
            ad["Href"] = href_n
        payload = {"TextAd": {**ad, **extra_fields}}
    result = _call(token, row["client_login"], "update", {"Ads": [{"Id": int(row["ad_id"]), **payload}]})
    error = _first_error(result, "UpdateResults")
    if error:
        log.warning("ads.update fail: %s", result)
        raise YandexError("direct", error)

    final_titles = new_titles if new_titles is not None else cur_titles
    final_texts = new_texts if new_texts is not None else cur_texts
    final_images = resolved["image_hashes"] if "image_hashes" in resolved else list(current.get("image_hashes") or [])
    if "sitelink_set_id" in resolved:
        # Откат приходит готовым id набора — его адресов не знаем до следующей синхронизации.
        set_id = resolved["sitelink_set_id"]
        hrefs = [link["href"] for link in extras_n["sitelinks"]] if "sitelinks" in extras_n else None
        hrefs = [] if not set_id else hrefs
        with pool.connection() as conn:
            conn.execute(
                "UPDATE direct_ads SET sitelink_set_id = %s, sitelink_hrefs = %s WHERE id = %s AND user_id = %s",
                (set_id, Jsonb(hrefs) if hrefs is not None else None, ad_row_id, user_id),
            )
    with pool.connection() as conn:
        updated = conn.execute(
            """
            UPDATE direct_ads SET
                type = %s, title = %s, title2 = %s, text = %s, href = %s,
                titles = %s, texts = %s, image_hashes = %s, synced_at = NOW()
            WHERE id = %s AND user_id = %s
            RETURNING *
            """,
            (
                current.get("type") or row.get("type") or "",
                final_titles[0] if final_titles else "",
                title2_n if title2_n is not None else ("" if responsive else current.get("title2") or ""),
                final_texts[0] if final_texts else "",
                href_n if href_n is not None else current.get("href") or "",
                Jsonb(final_titles),
                Jsonb(final_texts),
                Jsonb(final_images),
                ad_row_id,
                user_id,
            ),
        ).fetchone()
    previous = {
        "titles": cur_titles,
        "texts": cur_texts,
        "title2": current.get("title2") or "",
        "href": current.get("href") or "",
    }
    back = {key: previous[key] for key, value in changes.items() if value != previous[key]}
    # Откат расширений — прежними id: набор ссылок и уточнения в кабинете остаются.
    extras_back = {key: refs[key] for key in ("sitelink_set_id", "callout_ids", "image_hashes") if key in resolved}
    if extra_fields:
        back["extras"] = extras_back
        changes["extras"] = extras_n
    log_action(
        user_id,
        "ads",
        {"ad_row_ids": [ad_row_id], "campaign_row_ids": campaigns_of(user_id, "ad", [ad_row_id]), "changes": changes},
        {"ad_id": row["ad_id"]},
        "ok",
        title=f"Правка объявления «{(cur_titles or [row.get('title')])[0] or row['ad_id']}»",
        undo={
            "label": "Вернуть прежний текст",
            "steps": [{"op": "ad_update", "args": {"ad_row_id": ad_row_id, **back}}] if back else [],
        },
        targets=[f"ad:{ad_row_id}"],
    )
    return _public(updated)


def bulk_ad_action(user_id: int, *, ad_row_ids: list[int], action: str) -> dict:
    if action not in ("suspend", "resume", "archive", "unarchive", "delete"):
        raise YandexError("action")
    if not ad_row_ids:
        raise YandexError("empty")
    rows = [_ad_row(user_id, rid) for rid in ad_row_ids]
    campaign_ids = campaigns_of(user_id, "ad", [r["id"] for r in rows])
    by_login: dict[str, list[dict]] = {}
    for r in rows:
        by_login.setdefault(r["client_login"], []).append(r)
    applied = 0
    done: list[dict] = []  # строки до изменения — для отката
    failure: YandexError | None = None
    for client_login, group in by_login.items():
        try:
            ok, error = _apply_group(user_id, client_login, group, action)
        except YandexError as exc:
            failure = failure or exc
            continue
        if error:
            failure = failure or YandexError("direct", error)
        done.extend(ok)
        applied += len(ok)
    status = "ok" if failure is None else ("partial" if done else "error")
    names = ", ".join(f"«{r.get('title') or r['ad_id']}»" for r in rows[:3]) + (
        f" и ещё {len(rows) - 3}" if len(rows) > 3 else ""
    )
    log_action(
        user_id,
        "ads",
        {"ad_row_ids": [r["id"] for r in rows], "campaign_row_ids": campaign_ids, "action": action},
        {"applied": applied, "error": failure.code if failure else None, "message": failure.message if failure else None},
        status,
        title=f"{_BULK_TITLES[action]}: {names}",
        undo=_bulk_undo(action, done),
        targets=[f"ad:{r['id']}" for r in rows],
    )
    if failure is not None and not done:
        raise failure
    return {"applied": applied, "status": status, "error": failure.message if failure else None}


_STATES = {"suspend": "SUSPENDED", "resume": "ON", "archive": "ARCHIVED", "unarchive": "OFF"}
_BULK_TITLES = {
    "suspend": "Остановка объявлений",
    "resume": "Запуск объявлений",
    "archive": "Архивация объявлений",
    "unarchive": "Возврат объявлений из архива",
    "delete": "Удаление объявлений",
}


def _apply_group(user_id: int, client_login: str, group: list[dict], action: str) -> tuple[list[dict], str | None]:
    """Действие над объявлениями одного логина → (что применилось, первая ошибка Директа)."""
    token = get_connection_access_token(group[0]["connection_id"], user_id)
    result = _call(token, client_login, action, {"SelectionCriteria": {"Ids": [int(r["ad_id"]) for r in group]}})
    errors = dict(direct_api.item_errors(result, _RESULT_KEYS[action]))
    ok = [r for index, r in enumerate(group) if index not in errors]
    ids = [r["id"] for r in ok]
    if ids:
        with pool.connection() as conn:
            if action == "delete":
                conn.execute("DELETE FROM direct_ads WHERE user_id = %s AND id = ANY(%s)", (user_id, ids))
            else:
                conn.execute(
                    "UPDATE direct_ads SET state = %s, synced_at = NOW() WHERE id = ANY(%s)",
                    (_STATES[action], ids),
                )
    if errors:
        log.warning("ads.%s: %s", action, errors)
    return ok, next(iter(errors.values()), None)


def _bulk_undo(action: str, done: list[dict]) -> dict | None:
    """Обратное действие только для объявлений, что реально изменились."""

    def step(ids: list[int], what: str) -> list[dict]:
        return [{"op": "ads_action", "args": {"ad_row_ids": ids, "action": what}}] if ids else []

    every = [r["id"] for r in done]
    was_on = [r["id"] for r in done if r.get("state") == "ON"]
    if action == "suspend":
        return {"label": "Запустить снова", "steps": step(was_on, "resume")}
    if action == "resume":
        return {"label": "Остановить снова", "steps": step([r["id"] for r in done if r.get("state") == "SUSPENDED"], "suspend")}
    if action == "archive":
        return {"label": "Вернуть из архива", "steps": step(every, "unarchive") + step(was_on, "resume")}
    if action == "unarchive":
        return {"label": "Вернуть в архив", "steps": step(every, "archive")}
    return None  # удаление не откатывается


def read_ad_extras(user_id: int, ad_row_id: int) -> dict:
    """Быстрые ссылки, уточнения и картинки объявления — из Директа."""
    row = _ad_row(user_id, ad_row_id)
    token = get_connection_access_token(row["connection_id"], user_id)
    return ad_extras.read_extras(token, row["client_login"], int(row["ad_id"]))


def extras_like(user_id: int, ad_row_id: int) -> dict:
    """Расширения объявления как extras для create_text_ad и update_text_ad: те же наборы ссылок,
    уточнения и картинки кабинета, без пересоздания."""
    row = _ad_row(user_id, ad_row_id)
    token = get_connection_access_token(row["connection_id"], user_id)
    refs = ad_extras._ad_refs(token, row["client_login"], int(row["ad_id"]))
    return {key: refs[key] for key in ("sitelink_set_id", "callout_ids", "image_hashes")}


# Расширения ставятся текстовым и комбинаторным объявлениям; у графических их нет.
EXTRAS_AD_TYPES = ("TEXT_AD", "RESPONSIVE_AD")
# ads.update принимает до 1000 объявлений за вызов; пачки меньше — чтобы сбой одной не терял всё.
EXTRAS_UPDATE_BATCH = 200


def _extras_ad_rows(
    user_id: int, *, ad_row_ids: list[int] | None = None, campaign_row_id: int | None = None, adgroup_row_ids=None
) -> list[dict]:
    """Объявления с кабинетом и группой: по списку id либо все неархивные в кампании (или в её группах)."""
    where, params = ["ad.user_id = %s"], [user_id]
    if ad_row_ids is not None:
        where.append("ad.id = ANY(%s)")
        params.append(list(ad_row_ids))
    else:
        where.append("g.campaign_row_id = %s AND ad.state <> 'ARCHIVED'")
        params.append(campaign_row_id)
        if adgroup_row_ids:
            where.append("g.id = ANY(%s)")
            params.append(list(adgroup_row_ids))
    with pool.connection() as conn:
        return conn.execute(
            f"""
            SELECT ad.id, ad.ad_id, ad.type, ad.state, ad.title, ad.account_id, ad.adgroup_row_id,
                   g.name AS adgroup_name, g.campaign_row_id, a.connection_id, a.client_login, a.enabled
            FROM direct_ads ad
            JOIN direct_adgroups g ON g.id = ad.adgroup_row_id
            JOIN direct_accounts a ON a.id = ad.account_id
            WHERE {" AND ".join(where)}
            ORDER BY g.id, ad.id
            """,
            params,
        ).fetchall()


def _one_account(rows: list[dict]) -> dict:
    """Кабинет объявлений: расширения — объекты кабинета, общий набор ставится только внутри одного."""
    if len({int(r["account_id"]) for r in rows}) > 1:
        raise YandexError("extras", "Объявления из разных кабинетов — общие расширения ставятся в одном кабинете")
    if not rows[0].get("enabled"):
        raise YandexError("disabled")
    return rows[0]


def campaign_extras(user_id: int, campaign_row_id: int, adgroup_row_ids: list[int] | None = None) -> dict:
    """Расширения всех объявлений кампании одним заходом в Директ: какие наборы быстрых ссылок и уточнений
    стоят и в скольких объявлениях, где их нет. Одинаковые по содержанию наборы считаются одним."""
    rows = _extras_ad_rows(user_id, campaign_row_id=campaign_row_id, adgroup_row_ids=adgroup_row_ids)
    if not rows:
        return {"ads_total": 0, "sitelinks": [], "callouts": [], "images": []}
    account = _one_account(rows)
    token = get_connection_access_token(account["connection_id"], user_id)
    login = account["client_login"]
    refs = ad_extras.ads_refs(token, login, [r["ad_id"] for r in rows])
    sets = ad_extras.sitelink_sets(token, login, [f["sitelink_set_id"] for f in refs.values()])
    texts = ad_extras.callout_texts(token, login, [i for f in refs.values() for i in f["callout_ids"]])

    def bucket(store: dict, key, value: dict, row: dict) -> None:
        item = store.setdefault(key, {**value, "ads": 0, "ad_row_ids": [], "adgroups": []})
        item["ads"] += 1
        item["ad_row_ids"].append(int(row["id"]))
        if row["adgroup_name"] not in item["adgroups"]:
            item["adgroups"].append(row["adgroup_name"])

    sitelinks: dict = {}
    callouts: dict = {}
    images: dict = {}
    other, gone = [], []
    for row in rows:
        found = refs.get(int(row["ad_id"]))
        if found is None:
            gone.append(int(row["id"]))
            continue
        if found["type"] not in EXTRAS_AD_TYPES:
            other.append({"ad_row_id": int(row["id"]), "type": found["type"]})
            continue
        links_now = sets.get(found["sitelink_set_id"]) or []
        bucket(sitelinks, tuple((l["title"], l["href"], l["description"]) for l in links_now), {"links": links_now}, row)
        own = [texts[i] for i in found["callout_ids"] if texts.get(i)]
        bucket(callouts, tuple(sorted(own)), {"texts": own}, row)
        bucket(images, len(found["image_hashes"]), {"count": len(found["image_hashes"])}, row)

    def ordered(store: dict) -> list[dict]:
        out = sorted(store.values(), key=lambda item: -item["ads"])
        for item in out:
            names = item["adgroups"]
            item["adgroups"] = names[:10] + ([f"и ещё {len(names) - 10}"] if len(names) > 10 else [])
        return out

    out = {
        "ads_total": len(rows),
        "sitelinks": ordered(sitelinks),
        "callouts": ordered(callouts),
        "images": ordered(images),
    }
    if other:
        out["other_types"] = other
    if gone:
        out["missing_in_direct"] = gone
    return out


def set_ads_extras(user_id: int, ad_row_ids: list[int], extras: dict | None) -> dict:
    """Одни и те же быстрые ссылки, уточнения и картинки — многим объявлениям одного кабинета за один заход.

    extras: ключ есть — заменить, пустой список — снять; для отката — готовые sitelink_set_id и callout_ids.
    Набор ссылок и уточнения создаются в кабинете один раз, ads.update идёт пачками. Объявление, у которого
    всё уже так, не трогаем: лишняя правка — лишняя модерация.
    """
    ids = list(dict.fromkeys(int(i) for i in ad_row_ids or []))
    if not ids:
        raise YandexError("empty")
    rows = _extras_ad_rows(user_id, ad_row_ids=ids)
    if len(rows) < len(ids):
        raise YandexError("not-found")
    account = _one_account(rows)
    extras_n = ad_extras.clean_extras(extras, "RESPONSIVE_AD")
    if not extras_n:
        raise YandexError("empty")
    token = get_connection_access_token(account["connection_id"], user_id)
    login = account["client_login"]
    refs = ad_extras.ads_refs(token, login, [r["ad_id"] for r in rows])

    skipped: list[dict] = []
    todo: list[dict] = []
    for row in rows:
        found = refs.get(int(row["ad_id"]))
        if found is None:
            skipped.append({"ad_row_id": int(row["id"]), "title": row["title"], "reason": "объявления уже нет в Директе"})
        elif found["type"] not in EXTRAS_AD_TYPES:
            skipped.append({"ad_row_id": int(row["id"]), "title": row["title"], "reason": "у объявлений этого типа нет расширений"})
        else:
            todo.append(row)
    if not todo:
        raise YandexError("extras", "Расширения ставятся текстовым и комбинаторным объявлениям — среди выбранных таких нет")

    # Такой же набор ссылок уже стоит у одного из объявлений — берём его, а не плодим копии в кабинете.
    hrefs: list[str] | None = None
    if extras_n.get("sitelinks"):
        hrefs = [link["href"] for link in extras_n["sitelinks"]]
        known = ad_extras.sitelink_sets(token, login, [refs[int(r["ad_id"])]["sitelink_set_id"] for r in todo])
        same = next((set_id for set_id, links_now in known.items() if links_now == extras_n["sitelinks"]), None)
        if same is not None:
            extras_n = {**{k: v for k, v in extras_n.items() if k != "sitelinks"}, "sitelink_set_id": same}
    resolved = ad_extras.resolve(token, login, extras_n)
    warnings: list[str] = []
    images = resolved.get("image_hashes")
    if images and len(images) > 1 and any(refs[int(r["ad_id"])]["type"] == "TEXT_AD" for r in todo):
        warnings.append("В текстовое объявление встаёт одна картинка — им поставлена первая из списка")
    if "sitelink_set_id" in resolved and hrefs is None:
        set_id = resolved["sitelink_set_id"]
        if not set_id:
            hrefs = []
        else:
            # Откат приходит готовым id набора — адреса для проверки ссылок берём из самого набора.
            try:
                found_set = ad_extras.sitelink_sets(token, login, [set_id]).get(set_id)
                hrefs = [link["href"] for link in found_set if link["href"]] if found_set is not None else None
            except YandexError:
                hrefs = None

    batches: dict[str, list[tuple[dict, dict]]] = {"TEXT_AD": [], "RESPONSIVE_AD": []}
    unchanged = 0
    for row in todo:
        current = refs[int(row["ad_id"])]
        ad_type = current["type"]
        own = dict(resolved)
        if images is not None and ad_type == "TEXT_AD":
            own["image_hashes"] = images[:1]
        fields = ad_extras.update_fields(own, current, ad_type)
        if fields:
            batches[ad_type].append((row, fields))
        else:
            unchanged += 1

    done: list[dict] = []
    failed: list[dict] = []
    failure: YandexError | None = None
    for ad_type, key in (("TEXT_AD", "TextAd"), ("RESPONSIVE_AD", "ResponsiveAd")):
        for part in direct_api.chunks(batches[ad_type], EXTRAS_UPDATE_BATCH):
            try:
                result = _call(token, login, "update", {"Ads": [{"Id": int(r["ad_id"]), key: f} for r, f in part]})
            except YandexError as exc:
                failure = failure or exc
                failed += [{"ad_row_id": int(r["id"]), "title": r["title"], "error": exc.message or exc.code} for r, _f in part]
                continue
            errors = dict(direct_api.item_errors(result, "UpdateResults"))
            if errors:
                log.warning("ads.update extras: %s", errors)
            for index, (row, _fields) in enumerate(part):
                if index in errors:
                    failure = failure or YandexError("direct", errors[index])
                    failed.append({"ad_row_id": int(row["id"]), "title": row["title"], "error": errors[index]})
                else:
                    done.append(row)

    ok_ids = [int(r["id"]) for r in done]
    if ok_ids:
        sets_sql, params = ["synced_at = NOW()"], []
        if "sitelink_set_id" in resolved:
            sets_sql += ["sitelink_set_id = %s", "sitelink_hrefs = %s"]
            params += [resolved["sitelink_set_id"], Jsonb(hrefs) if hrefs is not None else None]
        with pool.connection() as conn:
            conn.execute(
                f"UPDATE direct_ads SET {', '.join(sets_sql)} WHERE user_id = %s AND id = ANY(%s)", (*params, user_id, ok_ids)
            )
            if images is not None:
                for ad_type in EXTRAS_AD_TYPES:
                    typed = [int(r["id"]) for r in done if refs[int(r["ad_id"])]["type"] == ad_type]
                    if typed:
                        conn.execute(
                            "UPDATE direct_ads SET image_hashes = %s WHERE user_id = %s AND id = ANY(%s)",
                            (Jsonb(images[:1] if ad_type == "TEXT_AD" else images), user_id, typed),
                        )

    status = "ok" if failure is None else ("partial" if done else "error")
    if done or failure is not None:
        # Откат — прежними id: объявления с одинаковым прошлым уходят одним шагом.
        back: dict[str, dict] = {}
        for row in done:
            current = refs[int(row["ad_id"])]
            before = {key: current[key] for key in ("sitelink_set_id", "callout_ids", "image_hashes") if key in resolved}
            step = back.setdefault(_json_key(before), {"ad_row_ids": [], "extras": before})
            step["ad_row_ids"].append(int(row["id"]))
        names = ", ".join(f"«{r.get('title') or r['ad_id']}»" for r in (done or todo)[:3])
        rest = len(done or todo) - 3
        log_action(
            user_id,
            "ads",
            {
                "ad_row_ids": ok_ids or [int(r["id"]) for r in todo],
                "campaign_row_ids": sorted({int(r["campaign_row_id"]) for r in todo}),
                "changes": {"extras": extras_n},
            },
            {
                "applied": len(done),
                "error": failure.code if failure else None,
                "message": failure.message if failure else None,
            },
            status,
            title=f"Расширения объявлений: {names}" + (f" и ещё {rest}" if rest > 0 else ""),
            undo={
                "label": "Вернуть прежние расширения",
                "steps": [{"op": "ads_extras", "args": step} for step in back.values()],
            }
            if back
            else None,
            targets=[f"ad:{i}" for i in (ok_ids or [int(r["id"]) for r in todo])],
        )
    if failure is not None and not done:
        raise failure
    return {
        "updated": len(done),
        "unchanged": unchanged,
        "status": status,
        **({"failed": failed} if failed else {}),
        **({"skipped": skipped} if skipped else {}),
        **({"warnings": warnings} if warnings else {}),
    }


def _json_key(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def campaign_images(user_id: int, campaign_row_id: int, *, limit: int = 30) -> dict:
    """Картинки для объявлений кампании: какие уже стоят в её объявлениях (и в скольких)
    и какие ещё лежат в библиотеке кабинета."""
    with pool.connection() as conn:
        account = conn.execute(
            """
            SELECT a.connection_id, a.client_login, a.enabled
            FROM direct_campaigns c JOIN direct_accounts a ON a.id = c.account_id
            WHERE c.id = %s AND c.user_id = %s
            """,
            (campaign_row_id, user_id),
        ).fetchone()
        used = conn.execute(
            """
            SELECT h.value AS hash, COUNT(*) AS ads
            FROM direct_ads ad
            JOIN direct_adgroups g ON g.id = ad.adgroup_row_id
            CROSS JOIN LATERAL jsonb_array_elements_text(ad.image_hashes) AS h(value)
            WHERE ad.user_id = %s AND g.campaign_row_id = %s
            GROUP BY h.value
            ORDER BY COUNT(*) DESC, h.value
            LIMIT 100
            """,
            (user_id, campaign_row_id),
        ).fetchall()
    if account is None:
        raise YandexError("not-found")
    if not account.get("enabled"):
        raise YandexError("disabled")
    token = get_connection_access_token(account["connection_id"], user_id)
    counts = {r["hash"]: int(r["ads"]) for r in used}
    known: dict[str, dict] = {}
    if counts:
        found, _ = ad_extras.image_library(token, account["client_login"], hashes=list(counts), limit=len(counts))
        known = {i["hash"]: i for i in found}
    library, more = ad_extras.image_library(token, account["client_login"], limit=limit + len(counts))
    return {
        "in_campaign": [{**known.get(h, {"hash": h, "name": "", "type": ""}), "ads": n} for h, n in counts.items()],
        "library": [i for i in library if i["hash"] not in counts][:limit],
        "library_more": more,
    }


def workspace_images(user_id: int, campaign_row_ids: list[int], *, account_id: int | None = None, limit: int = 40) -> dict:
    """Картинки из объявлений кампаний проекта — чтобы взять их в новую кампанию.

    → {"items": [{hash, account_id, preview_url, campaigns: [название…], ads}], "more"}; account_id — только этот кабинет.
    Чаще используемые — первыми. Превью — из библиотеки кабинета; картинку, которой там уже нет, пропускаем.
    """
    if not campaign_row_ids:
        return {"items": [], "more": False}
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT h.value AS hash, ad.account_id, COUNT(*) AS ads,
                   array_agg(DISTINCT c.name) AS campaigns
            FROM direct_ads ad
            JOIN direct_adgroups g ON g.id = ad.adgroup_row_id
            JOIN direct_campaigns c ON c.id = g.campaign_row_id
            CROSS JOIN LATERAL jsonb_array_elements_text(ad.image_hashes) AS h(value)
            WHERE ad.user_id = %s AND g.campaign_row_id = ANY(%s)
              AND (%s::bigint IS NULL OR ad.account_id = %s::bigint)
            GROUP BY h.value, ad.account_id
            ORDER BY COUNT(*) DESC, h.value
            LIMIT %s
            """,
            (user_id, list(campaign_row_ids), account_id, account_id, limit + 1),
        ).fetchall()
        accounts = {
            int(r["id"]): r
            for r in conn.execute(
                "SELECT id, connection_id, client_login, enabled FROM direct_accounts WHERE user_id = %s AND id = ANY(%s)",
                (user_id, list({int(r["account_id"]) for r in rows})),
            ).fetchall()
        }
    more = len(rows) > limit
    rows = rows[:limit]
    previews: dict[int, dict[str, str]] = {}
    for acc_id in {int(r["account_id"]) for r in rows}:
        account = accounts.get(acc_id)
        if not account or not account.get("enabled"):
            continue
        hashes = [r["hash"] for r in rows if int(r["account_id"]) == acc_id]
        try:
            token = get_connection_access_token(account["connection_id"], user_id)
            previews[acc_id] = ad_extras.image_previews(token, account["client_login"], hashes)
        except YandexError:
            log.warning("workspace_images: previews failed for account %s", acc_id)
    items = [
        {
            "hash": r["hash"],
            "account_id": int(r["account_id"]),
            "preview_url": previews[int(r["account_id"])][r["hash"]],
            "campaigns": sorted(n for n in (r["campaigns"] or []) if n),
            "ads": int(r["ads"]),
        }
        for r in rows
        if previews.get(int(r["account_id"]), {}).get(r["hash"])
    ]
    return {"items": items, "more": more}


def _ad_row(user_id: int, ad_row_id: int) -> dict:
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT ad.*, a.connection_id, a.client_login, a.enabled
            FROM direct_ads ad
            JOIN direct_accounts a ON a.id = ad.account_id
            WHERE ad.id = %s AND ad.user_id = %s
            """,
            (ad_row_id, user_id),
        ).fetchone()
    if row is None:
        raise YandexError("not-found")
    if not row.get("enabled"):
        raise YandexError("disabled")
    return row


def _public(row: dict) -> dict:
    title = row.get("title") or ""
    text = row.get("text") or ""
    return {
        "id": row["id"],
        "account_id": row["account_id"],
        "adgroup_row_id": row["adgroup_row_id"],
        "ad_id": row["ad_id"],
        "type": row.get("type") or "",
        "state": row.get("state") or "",
        "status": row.get("status") or "",
        # Причина отказа модерации словами Директа и отклонённые дополнения (быстрые ссылки, картинка…).
        "status_clarification": row.get("status_clarification") or "",
        "moderation": list(row.get("moderation") or []),
        "title": title,
        "title2": row.get("title2") or "",
        "text": text,
        "href": row.get("href") or "",
        "titles": list(row.get("titles") or ([title] if title else [])),
        "texts": list(row.get("texts") or ([text] if text else [])),
        "image_hashes": list(row.get("image_hashes") or []),
        "sitelink_set_id": row.get("sitelink_set_id"),
        "adgroup_name": row.get("adgroup_name") or "",
        "adgroup_id": row.get("adgroup_id"),
        "synced_at": row["synced_at"].isoformat() if row.get("synced_at") else None,
    }
