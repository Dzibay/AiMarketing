"""
Шаблон ссылки сайта: проверка ссылок кампаний и исправление.

Шаблон задаётся в настройках сайта, например
https://site.ru/?ref=Yandex&utm_source=yandex&utm_medium={source_type}&utm_campaign={campaign_id}.
Делим его на две части: адрес и параметры без меток (ref=Yandex) идут в ссылку объявления,
utm-метки и параметры с подстановками {…} — в TrackingParams кампании: Директ сам добавит их
ко всем ссылкам, а правка меток не отправляет объявления на модерацию.
Проверка строгая: домен, ref и каждая метка; путь страницы (/tarify) может отличаться.
Свои метки группы Директ ставит вместо меток кампании — их проверяем так же. Быстрые ссылки
проверяем как ссылку объявления; набор в Директе не правится, поэтому создаём новый.
У кампании могут быть свои значения параметров ссылки (свой ref) — direct_campaigns.link_params:
маркетолог выбрал их вместо шаблонных, и для этой кампании правильными считаются они.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import unquote, urlsplit

from psycopg.types.json import Jsonb

from app.db import pool
from app.journal import journal_quiet, log_action
from app.yandex import YandexError

log = logging.getLogger(__name__)

MAX_LEN = 1024
# Объявления с адресом, которые правим через update_text_ad.
FIXABLE_TYPES = ("TEXT_AD", "RESPONSIVE_AD")


# --- Разбор ------------------------------------------------------------------------------------


def _pairs(query: str) -> list[tuple[str, str]]:
    """Параметры как есть, без перекодирования: {keyword} должен остаться {keyword}."""
    out = []
    for part in (query or "").lstrip("?").split("&"):
        if not part:
            continue
        key, _, value = part.partition("=")
        if key:
            out.append((key, value))
    return out


def _join(pairs: list[tuple[str, str]]) -> str:
    return "&".join(f"{k}={v}" if v != "" else k for k, v in pairs)


def _same(a: str, b: str) -> bool:
    return unquote(a) == unquote(b)


def _host(value: str) -> str:
    host = (value or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _is_tracking(key: str, value: str) -> bool:
    return key.lower().startswith("utm_") or "{" in value


def _manages_utm(t: dict) -> bool:
    """utm-метками распоряжается шаблон, только если они в нём есть; иначе свои метки кампаний не трогаем."""
    return any(k.lower().startswith("utm_") for k, _ in t["tracking"])


def _misplaced(key: str, t: dict) -> bool:
    """Параметр, которому место в параметрах кампании, а не в ссылке объявления."""
    return any(k == key for k, _ in t["tracking"]) or (_manages_utm(t) and key.lower().startswith("utm_"))


def parse_template(raw: str | None) -> dict | None:
    """Шаблон → {scheme, host, path, ad_params, tracking}; пустая строка — None."""
    text = (raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        text = "https://" + text
    if len(text) > MAX_LEN:
        raise YandexError("url-template", "Шаблон ссылки длиннее 1024 символов")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname or "." not in parts.hostname:
        raise YandexError("url-template", "Шаблон ссылки — адрес сайта вида https://site.ru/?ref=Yandex&utm_source=yandex")
    ad_params, tracking = [], []
    for key, value in _pairs(parts.query):
        (tracking if _is_tracking(key, value) else ad_params).append((key, value))
    keys = [k for k, _ in ad_params + tracking]
    dup = next((k for k in keys if keys.count(k) > 1), None)
    if dup:
        raise YandexError("url-template", f"Параметр {dup} в шаблоне повторяется")
    host = parts.netloc.split("@")[-1]
    return {
        "raw": text,
        "scheme": parts.scheme,
        "host": host,
        "path": parts.path or "/",
        "ad_params": ad_params,
        "tracking": tracking,
    }


def clean_template(raw: str | None) -> str:
    """Для сохранения в настройках: проверенный шаблон или пустая строка."""
    t = parse_template(raw)
    return t["raw"] if t else ""


def template_tracking(t: dict) -> str:
    return _join(t["tracking"])


def template_href(t: dict, path: str | None = None) -> str:
    query = _join(t["ad_params"])
    return f"{t['scheme']}://{t['host']}{path or t['path']}" + (f"?{query}" if query else "")


def merge_tracking(existing: str | None, t: dict) -> str:
    """Метки шаблона, затем прочие параметры кампании, которых в шаблоне нет."""
    ad_keys = {k for k, _ in t["ad_params"]}
    rest = [(k, v) for k, v in _pairs(existing or "") if k not in ad_keys and not _misplaced(k, t)]
    return _join(t["tracking"] + rest)[:MAX_LEN]


def normalize_href(href: str | None, t: dict) -> str:
    """Ссылка объявления по шаблону: тот же путь, параметры шаблона, без меток шаблона (они в кампании)."""
    href = (href or "").strip()
    if not href:
        return template_href(t)
    if "://" not in href:
        href = "https://" + href
    parts = urlsplit(href)
    if _host(parts.hostname or "") != _host(t["host"]):
        return template_href(t)
    ad_keys = {k for k, _ in t["ad_params"]}
    rest = [(k, v) for k, v in _pairs(parts.query) if k not in ad_keys and not _misplaced(k, t)]
    query = _join(t["ad_params"] + rest)
    out = f"{t['scheme']}://{t['host']}{parts.path or '/'}" + (f"?{query}" if query else "")
    if parts.fragment:
        out += f"#{parts.fragment}"
    return out[:MAX_LEN]


# --- Свои параметры кампании -------------------------------------------------------------------


def link_choice(raw) -> dict:
    """direct_campaigns.link_params → {"own": {параметр: значение}, "asked": {параметр: [значения]}}.

    own — значения, которые маркетолог выбрал для кампании вместо шаблонных; asked — о каких значениях
    его уже спрашивали (повторно не спрашиваем).
    """
    data = raw if isinstance(raw, dict) else {}
    own = data.get("own") if isinstance(data.get("own"), dict) else {}
    asked = data.get("asked") if isinstance(data.get("asked"), dict) else {}
    return {
        "own": {str(k): str(v) for k, v in own.items() if str(v or "").strip()},
        "asked": {str(k): list(dict.fromkeys(str(v) for v in vs)) for k, vs in asked.items() if isinstance(vs, list)},
    }


def merge_link_choice(choice: dict | None, *, own: dict | None = None, asked: dict | None = None) -> dict:
    """Выбор с новыми ответами: own со значением None или "" — вернуть параметр к шаблону."""
    base = link_choice(choice)
    for key, value in (own or {}).items():
        if value in (None, ""):
            base["own"].pop(str(key), None)
        else:
            base["own"][str(key)] = str(value)
    for key, values in (asked or {}).items():
        merged = [*base["asked"].get(str(key), []), *(str(v) for v in values)]
        base["asked"][str(key)] = list(dict.fromkeys(merged))[-20:]
    return base


def with_own(t: dict | None, own: dict | None) -> dict | None:
    """Шаблон для кампании: параметры ссылки со значениями, которые выбраны для неё вместо шаблонных."""
    if not t or not own:
        return t
    params = [(k, str(own[k]) if own.get(k) not in (None, "") else v) for k, v in t["ad_params"]]
    keys = {k for k, _ in params}
    # Параметра в шаблоне может и не быть (шаблон без ref) — у кампании он всё равно свой.
    params += [(str(k), str(v)) for k, v in own.items() if k not in keys and v not in (None, "") and not _misplaced(str(k), t)]
    # Метки (utm), которые маркетолог дал для кампании в ТЗ, — вместо шаблонных: они уходят в её параметры.
    tracking = [(k, str(own[k]) if own.get(k) not in (None, "") else v) for k, v in t["tracking"]]
    tags = {k for k, _ in tracking}
    tracking += [
        (str(k), str(v)) for k, v in own.items() if k not in tags and k not in keys and v not in (None, "") and _misplaced(str(k), t)
    ]
    if params == t["ad_params"] and tracking == t["tracking"]:
        return t
    return {**t, "ad_params": params, "tracking": tracking}


def _split(href: str | None):
    href = (href or "").strip()
    if not href:
        return None
    return urlsplit(href if "://" in href else "https://" + href)


def same_site(href: str | None, t: dict) -> bool:
    """Ссылка ведёт на сайт шаблона (www не в счёт)."""
    parts = _split(href)
    return parts is not None and _host(parts.hostname or "") == _host(t["host"])


def given_params(href: str | None, t: dict) -> dict[str, str]:
    """Значения параметров шаблона (ref и т. п.), указанные в ссылке на сайт шаблона: {параметр: значение}."""
    if not same_site(href, t):
        return {}
    keys = {k for k, _ in t["ad_params"]}
    out: dict[str, str] = {}
    for key, value in _pairs(_split(href).query):
        if key in keys and value:
            out.setdefault(key, value)
    return out


def given_tracking(href: str | None, t: dict) -> dict[str, str]:
    """Метки (utm и др.), указанные в ссылке на сайт шаблона: им место в параметрах кампании. {метка: значение}"""
    if not same_site(href, t):
        return {}
    out: dict[str, str] = {}
    for key, value in _pairs(_split(href).query):
        if value and _misplaced(key, t):
            out.setdefault(key, value)
    return out


def own_values(t: dict, params: dict[str, str]) -> dict[str, str | None]:
    """Что записать в own кампании: значение как в шаблоне — None (параметр по шаблону)."""
    wanted = dict(t["ad_params"] + t["tracking"])
    return {k: None if k in wanted and _same(v, wanted[k]) else v for k, v in params.items()}


def fill_href(href: str | None, t: dict) -> str:
    """Ссылка, которую дали явно, с шаблоном по умолчанию.

    Шаблон — только для того, чего в ссылке нет: пустая ссылка — ссылка шаблона, нет ref — ref шаблона; ref и
    путь, указанные в ссылке, остаются как есть. utm-метки шаблона уходят в параметры кампании. Ссылка на
    другой сайт остаётся как есть: её дали намеренно (проверку, что её дал маркетолог, делает ИИ-агент).
    """
    href = (href or "").strip()
    if not href:
        return template_href(t)
    if not same_site(href, t):
        return (href if "://" in href else "https://" + href)[:MAX_LEN]
    given = given_params(href, t)
    return normalize_href(href, with_own(t, given) if given else t)


def foreign_params(href: str | None, t: dict) -> list[tuple[str, str, str]]:
    """Параметры ссылки, которыми распоряжается шаблон, но значение в ссылке своё:
    [(параметр, значение в ссылке, значение по шаблону)]. Чужой домен и пустые значения — не сюда."""
    if not same_site(href, t):
        return []
    wanted = dict(t["ad_params"])
    out: list[tuple[str, str, str]] = []
    for key, value in _pairs(_split(href).query):
        if key in wanted and value and not _same(value, wanted[key]) and (key, value, wanted[key]) not in out:
            out.append((key, value, wanted[key]))
    return out


def campaign_link_choice(user_id: int, campaign_row_id: int) -> dict:
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT link_params FROM direct_campaigns WHERE id = %s AND user_id = %s", (campaign_row_id, user_id)
        ).fetchone()
    return link_choice(row["link_params"] if row else None)


def save_link_choice(user_id: int, campaign_row_id: int, *, own: dict | None = None, asked: dict | None = None) -> dict:
    """Дописывает выбор маркетолога в кампанию; → что теперь хранится."""
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT link_params FROM direct_campaigns WHERE id = %s AND user_id = %s FOR UPDATE",
            (campaign_row_id, user_id),
        ).fetchone()
        if row is None:
            raise YandexError("not-found")
        choice = merge_link_choice(row["link_params"], own=own, asked=asked)
        conn.execute("UPDATE direct_campaigns SET link_params = %s WHERE id = %s", (Jsonb(choice), campaign_row_id))
    return choice


# --- Проверка ----------------------------------------------------------------------------------


def _param_check(pairs: list[tuple[str, str]], wanted: list[tuple[str, str]]) -> tuple[list[str], list[str]]:
    """Расхождения с шаблоном и параметры, которые в них виноваты (их подсвечивает интерфейс)."""
    out, bad = [], []
    for key, value in wanted:
        found = [v for k, v in pairs if k == key]
        if not found:
            out.append(f"нет {key}={value}")
            continue
        if len(found) > 1:
            out.append(f"{key} указан {len(found)} раза")
        elif not _same(found[0], value):
            out.append(f"{key}={found[0] or '(пусто)'} вместо {value}")
        else:
            continue
        bad.append(key)
    return out, bad


def _href_check(href: str | None, t: dict) -> tuple[list[str], list[str]]:
    href = (href or "").strip()
    if not href:
        return [], []
    if "://" not in href:
        href = "https://" + href
    parts = urlsplit(href)
    if _host(parts.hostname or "") != _host(t["host"]):
        return [f"домен {parts.hostname or '?'} вместо {t['host']}"], []
    pairs = _pairs(parts.query)
    out, bad = _param_check(pairs, t["ad_params"])
    tags = list(dict.fromkeys(k for k, _ in pairs if _misplaced(k, t)))
    if tags:
        out.append(f"метки в ссылке объявления ({', '.join(tags)}) — они должны быть в параметрах кампании")
    return out, bad + tags


def _tracking_check(tracking: str | None, t: dict) -> tuple[list[str], list[str]]:
    pairs = _pairs(tracking or "")
    out, bad = _param_check(pairs, t["tracking"])
    ad_keys = {k for k, _ in t["ad_params"]}
    dup = list(dict.fromkeys(k for k, _ in pairs if k in ad_keys))
    if dup:
        out.append(f"{', '.join(dup)} и в параметрах кампании, и в ссылке")
    return out, bad + dup


def href_problems(href: str | None, t: dict) -> list[str]:
    return _href_check(href, t)[0]


def tracking_problems(tracking: str | None, t: dict) -> list[str]:
    return _tracking_check(tracking, t)[0]


def sitelink_problems(hrefs: list[str] | None, t: dict) -> list[str]:
    out: list[str] = []
    for href in hrefs or []:
        for problem in href_problems(href, t):
            if problem not in out:
                out.append(problem)
    return out


def check_campaign(t: dict, tracking: str | None, ads: list[dict], groups: list[dict] | None = None) -> dict:
    """
    ads — [{id, ad_id, type, state, href, title, sitelink_hrefs}], groups — [{id, adgroup_id, name,
    tracking_params}]. None вместо меток или адресов быстрых ссылок — ещё не загружены.
    """
    campaign, campaign_bad = _tracking_check(tracking, t) if tracking is not None else ([], [])
    bad_groups = []
    for g in groups or []:
        own = (g.get("tracking_params") or "").strip()
        problems, bad = _tracking_check(own, t) if own else ([], [])
        if problems:
            bad_groups.append(
                {
                    "adgroup_row_id": g["id"],
                    "adgroup_id": g.get("adgroup_id"),
                    "name": g.get("name") or "",
                    "tracking": own,
                    "fixed_tracking": merge_tracking(own, t),
                    "problems": problems,
                    "bad_params": bad,
                }
            )
    bad_ads = []
    for ad in ads:
        if (ad.get("state") or "") == "ARCHIVED":
            continue
        problems, bad = _href_check(ad.get("href"), t)
        links = sitelink_problems(ad.get("sitelink_hrefs"), t)
        if problems or links:
            bad_ads.append(
                {
                    "ad_row_id": ad["id"],
                    "ad_id": ad.get("ad_id"),
                    "title": ad.get("title") or "",
                    "href": ad.get("href") or "",
                    "fixed_href": normalize_href(ad.get("href"), t) if problems else ad.get("href") or "",
                    "problems": problems,
                    "bad_params": bad,
                    "sitelink_problems": links,
                    "sitelink_href": next((h for h in ad.get("sitelink_hrefs") or [] if href_problems(h, t)), ""),
                    "fixable": (ad.get("type") or "") in FIXABLE_TYPES,
                }
            )
    return {
        "tracking_unknown": tracking is None,
        "tracking": tracking or "",
        "fixed_tracking": merge_tracking(tracking, t),
        "campaign_problems": campaign,
        "campaign_bad_params": campaign_bad,
        "groups": bad_groups,
        "ads": bad_ads,
        "ad_links": group_ad_links(bad_ads),
        "ok": not campaign and not bad_groups and not bad_ads,
    }


def group_ad_links(bad_ads: list[dict]) -> list[dict]:
    """Объявления с одной и той же ссылкой и теми же расхождениями — одной строкой, частые сверху."""
    out: dict[tuple, dict] = {}
    for ad in bad_ads:
        key = (ad["href"], tuple(ad["problems"]), tuple(ad["sitelink_problems"]), ad["fixable"])
        item = out.get(key)
        if item is None:
            item = out[key] = {
                **{k: ad[k] for k in ("href", "fixed_href", "problems", "bad_params", "sitelink_problems", "sitelink_href", "fixable")},
                "count": 0,
                "titles": [],
            }
        item["count"] += 1
        title = ad["title"] or str(ad["ad_id"] or "")
        if title and title not in item["titles"] and len(item["titles"]) < 3:
            item["titles"].append(title)
    return sorted(out.values(), key=lambda item: -item["count"])


def _reasons(checked: list[dict], limit: int = 6) -> list[dict]:
    """Почему кампании не по шаблону: каждое расхождение и в скольких кампаниях оно есть."""
    counts: dict[tuple[str, str], int] = {}
    for res in checked:
        seen = {("Параметры кампании", p) for p in res["campaign_problems"]}
        seen |= {("Метки групп", p) for g in res["groups"] for p in g["problems"]}
        seen |= {("Ссылки объявлений", p) for a in res["ads"] for p in a["problems"]}
        seen |= {("Быстрые ссылки", p) for a in res["ads"] for p in a["sitelink_problems"]}
        for key in seen:
            counts[key] = counts.get(key, 0) + 1
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return [{"where": where, "text": text, "campaigns": n} for (where, text), n in top]


def _ws_template(user_id: int, workspace_id: int) -> dict | None:
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT url_template FROM workspaces WHERE id = %s AND user_id = %s", (workspace_id, user_id)
        ).fetchone()
    if row is None:
        raise YandexError("not-found")
    try:
        return parse_template(row["url_template"])
    except YandexError:
        return None


def _campaign_link_row(user_id: int, campaign_row_id: int) -> tuple[dict | None, dict]:
    """(шаблон сайта кампании без её своих значений или None, её выбор link_params)."""
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT w.url_template, c.link_params FROM workspace_campaigns wc
            JOIN workspaces w ON w.id = wc.workspace_id
            JOIN direct_campaigns c ON c.id = wc.campaign_row_id
            WHERE wc.campaign_row_id = %s AND wc.user_id = %s
            """,
            (campaign_row_id, user_id),
        ).fetchone()
    if row is None:
        return None, link_choice(None)
    try:
        t = parse_template(row["url_template"])
    except YandexError:
        t = None
    return t, link_choice(row["link_params"])


def campaign_template(user_id: int, campaign_row_id: int) -> dict | None:
    """Шаблон сайта, к которому привязана кампания, с её своими параметрами ссылки; None — шаблона нет."""
    t, choice = _campaign_link_row(user_id, campaign_row_id)
    return with_own(t, choice["own"])


def pin_href_params(
    user_id: int, campaign_row_id: int, hrefs: list[str | None], tag_hrefs: list[str | None] | None = None
) -> dict | None:
    """Закрепляет за кампанией ref (и другие параметры шаблона) из ссылок, которые маркетолог согласовал сам
    (посадочная в брифе сборки): дальше этот ref ставится в её объявления, а проверка ссылок считает его
    правильным. Так же — метки (utm) из этих ссылок и из tag_hrefs (быстрые ссылки сборки): их значения из ТЗ
    идут в параметры кампании вместо шаблонных, а не теряются. Параметр закрепляется, только если во всех
    ссылках он один; значение как в шаблоне — вернуть шаблонный. → что теперь хранится, None — ничего не
    изменилось."""
    t, choice = _campaign_link_row(user_id, campaign_row_id)
    if t is None:
        return None
    values: dict[str, list[str]] = {}
    for href in hrefs:
        for key, value in given_params(href, t).items():
            if not any(_same(value, v) for v in values.setdefault(key, [])):
                values[key].append(value)
    tags: dict[str, list[str]] = {}
    for href in [*hrefs, *(tag_hrefs or [])]:
        for key, value in given_tracking(href, t).items():
            if not any(_same(value, v) for v in tags.setdefault(key, [])):
                tags[key].append(value)
    picked = {k: vs[0] for k, vs in values.items() if len(vs) == 1}
    picked.update({k: vs[0] for k, vs in tags.items() if len(vs) == 1 and k not in picked})
    wanted = dict(t["ad_params"])
    own = {k: v for k, v in own_values(t, picked).items() if (choice["own"].get(k) or None) != v}
    if not own:
        return None
    asked = {k: [v, wanted[k]] for k, v in own.items() if v and k in wanted}
    return save_link_choice(user_id, campaign_row_id, own=own, asked=asked)


def campaign_tracking(user_id: int, campaign_row_id: int, current: str | None) -> str | None:
    """Метки кампании по её шаблону (с метками из ТЗ); None — менять нечего."""
    t = campaign_template(user_id, campaign_row_id)
    if t is None:
        return None
    fixed = merge_tracking(current, t)
    return None if fixed == (current or "") else fixed


def adgroup_template(user_id: int, adgroup_row_id: int) -> dict | None:
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT campaign_row_id FROM direct_adgroups WHERE id = %s AND user_id = %s", (adgroup_row_id, user_id)
        ).fetchone()
    return campaign_template(user_id, int(row["campaign_row_id"])) if row else None


def _campaign_rows(user_id: int, workspace_id: int, campaign_row_ids: list[int] | None) -> list[dict]:
    clauses = ["wc.workspace_id = %s", "wc.user_id = %s", "COALESCE(c.state, '') <> 'ARCHIVED'"]
    params: list = [workspace_id, user_id]
    if campaign_row_ids:
        clauses.append("c.id = ANY(%s)")
        params.append([int(i) for i in campaign_row_ids])
    with pool.connection() as conn:
        return conn.execute(
            f"""
            SELECT c.id, c.campaign_id, c.name, c.state, c.status, c.tracking_params, c.link_params
            FROM workspace_campaigns wc
            JOIN direct_campaigns c ON c.id = wc.campaign_row_id
            WHERE {' AND '.join(clauses)}
            ORDER BY c.name, c.id
            """,
            params,
        ).fetchall()


def _campaign_ads(user_id: int, campaign_row_ids: list[int]) -> dict[int, list[dict]]:
    if not campaign_row_ids:
        return {}
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT ad.id, ad.ad_id, ad.type, ad.state, ad.href, ad.title, ad.sitelink_set_id, ad.sitelink_hrefs,
                g.campaign_row_id
            FROM direct_ads ad
            JOIN direct_adgroups g ON g.id = ad.adgroup_row_id
            WHERE ad.user_id = %s AND g.campaign_row_id = ANY(%s)
            ORDER BY ad.id
            """,
            (user_id, campaign_row_ids),
        ).fetchall()
    out: dict[int, list[dict]] = {}
    for r in rows:
        out.setdefault(int(r["campaign_row_id"]), []).append(r)
    return out


def _campaign_groups(user_id: int, campaign_row_ids: list[int]) -> dict[int, list[dict]]:
    if not campaign_row_ids:
        return {}
    with pool.connection() as conn:
        rows = conn.execute(
            """
            SELECT id, adgroup_id, name, tracking_params, campaign_row_id
            FROM direct_adgroups
            WHERE user_id = %s AND campaign_row_id = ANY(%s)
            ORDER BY id
            """,
            (user_id, campaign_row_ids),
        ).fetchall()
    out: dict[int, list[dict]] = {}
    for r in rows:
        out.setdefault(int(r["campaign_row_id"]), []).append(r)
    return out


def workspace_link_issues(user_id: int, workspace_id: int, campaign_row_ids: list[int] | None = None) -> dict:
    """Кампании сайта, у которых ссылки не по шаблону. Считается по данным последней синхронизации."""
    t = _ws_template(user_id, workspace_id)
    if t is None:
        return {"configured": False, "template": "", "campaigns": [], "bad": 0, "unknown": 0}
    campaigns = _campaign_rows(user_id, workspace_id, campaign_row_ids)
    row_ids = [int(c["id"]) for c in campaigns]
    ads = _campaign_ads(user_id, row_ids)
    groups = _campaign_groups(user_id, row_ids)
    items, checked, unknown = [], [], 0
    for c in campaigns:
        # У кампании может быть свой ref — тогда правильным для неё считается он, а не шаблонный.
        own = with_own(t, link_choice(c.get("link_params"))["own"])
        res = check_campaign(own, c.get("tracking_params"), ads.get(int(c["id"]), []), groups.get(int(c["id"]), []))
        unknown += int(res["tracking_unknown"])
        if res["ok"]:
            continue
        checked.append(res)
        items.append(
            {
                "campaign_row_id": c["id"],
                "campaign_id": c["campaign_id"],
                "name": c["name"],
                "state": c.get("state") or "",
                "status": c.get("status") or "",
                "own_href": template_href(own) if own is not t else "",
                **res,
                "ads_total": len(res["ads"]),
                "ads_fixable": sum(1 for a in res["ads"] if a["fixable"]),
                "ads": res["ads"][:30],
                "ad_links_total": len(res["ad_links"]),
                "ad_links": res["ad_links"][:10],
                "groups_total": len(res["groups"]),
                "groups": res["groups"][:30],
            }
        )
    return {
        "configured": True,
        "template": t["raw"],
        "ad_href": template_href(t),
        "tracking": template_tracking(t),
        "campaigns": items,
        "reasons": _reasons(checked),
        "checked": len(campaigns),
        "bad": len(items),
        "unknown": unknown,
    }


# --- Исправление -------------------------------------------------------------------------------


def fix_campaign_links(user_id: int, campaign_row_id: int, *, journal: bool = True) -> dict:
    """
    Метки кампании и групп, адреса объявлений и быстрых ссылок — по шаблону сайта. Метки правятся
    без модерации, исправленное объявление Директ отправит на модерацию заново.
    Откат — прежние метки, адреса и наборы быстрых ссылок.
    """
    from app import ad_extras
    from app.actions import get_campaign_rows, get_campaign_settings, update_campaign_settings
    from app.adgroups import fetch_adgroups, update_adgroup
    from app.ads import update_text_ad
    from app.yandex import get_connection_access_token

    t = campaign_template(user_id, campaign_row_id)
    if t is None:
        raise YandexError("url-template", "У сайта не задан шаблон ссылки — укажите его в настройках сайта")
    rows = get_campaign_rows(user_id, [campaign_row_id])
    if not rows:
        raise YandexError("not-found")
    name = rows[0]["name"]
    out: dict = {
        "campaign_row_id": campaign_row_id,
        "name": name,
        "tracking_fixed": False,
        "groups_fixed": 0,
        "ads_fixed": 0,
        "sitelinks_fixed": 0,
        "errors": [],
    }
    undo_steps: list[dict] = []

    # Метки и быстрые ссылки читаем из Директа: правка поверх устаревших данных затёрла бы чужие изменения.
    current = get_campaign_settings(user_id, campaign_row_id).get("tracking_params") or ""
    with pool.connection() as conn:
        conn.execute("UPDATE direct_campaigns SET tracking_params = %s WHERE id = %s", (current, campaign_row_id))
        acc = conn.execute(
            """
            SELECT c.campaign_id, a.connection_id, a.client_login FROM direct_campaigns c
            JOIN direct_accounts a ON a.id = c.account_id WHERE c.id = %s AND c.user_id = %s
            """,
            (campaign_row_id, user_id),
        ).fetchone()
    token = get_connection_access_token(acc["connection_id"], user_id)
    login = acc["client_login"]
    live_groups = {g["adgroup_id"]: g["tracking_params"] for g in fetch_adgroups(token, login, int(acc["campaign_id"]))}
    groups = []
    with pool.connection() as conn:
        for g in _campaign_groups(user_id, [campaign_row_id]).get(campaign_row_id, []):
            if int(g["adgroup_id"]) in live_groups:
                g = {**g, "tracking_params": live_groups[int(g["adgroup_id"])]}
                conn.execute("UPDATE direct_adgroups SET tracking_params = %s WHERE id = %s", (g["tracking_params"], g["id"]))
                groups.append(g)
    ads = _campaign_ads(user_id, [campaign_row_id]).get(campaign_row_id, [])
    sets = ad_extras.sitelink_sets(token, login, [a["sitelink_set_id"] for a in ads if a.get("sitelink_set_id")])
    ads = [
        {**a, "sitelink_hrefs": [s["href"] for s in sets[a["sitelink_set_id"]]]} if a.get("sitelink_set_id") in sets else a
        for a in ads
    ]
    set_of = {int(a["id"]): a.get("sitelink_set_id") for a in ads}
    res = check_campaign(t, current, ads, groups)
    # Один исправленный набор на прежний: объявления с общим набором получают общий новый.
    new_sets: dict[int, tuple[int, list[str]]] = {}

    with journal_quiet():
        if res["campaign_problems"] and res["fixed_tracking"] != current:
            try:
                update_campaign_settings(user_id, campaign_row_id, {"tracking_params": res["fixed_tracking"]})
                out["tracking_fixed"] = True
                undo_steps.append(
                    {"op": "campaign_settings", "args": {"campaign_row_id": campaign_row_id, "changes": {"tracking_params": current}}}
                )
            except YandexError as exc:
                out["errors"].append(f"Метки кампании: {exc.message or exc.code}")
        for g in res["groups"]:
            try:
                update_adgroup(user_id, g["adgroup_row_id"], tracking_params=g["fixed_tracking"])
                out["groups_fixed"] += 1
                undo_steps.append(
                    {"op": "adgroup_update", "args": {"adgroup_row_id": g["adgroup_row_id"], "tracking_params": g["tracking"]}}
                )
            except YandexError as exc:
                out["errors"].append(f"Метки группы «{g['name']}»: {exc.message or exc.code}")
        for ad in res["ads"]:
            if not ad["fixable"]:
                out["errors"].append(f"Объявление {ad['ad_id']}: такой тип правьте в кабинете Директа")
                continue
            old_set = set_of.get(int(ad["ad_row_id"]))
            fields: dict = {}
            back: dict = {"ad_row_id": ad["ad_row_id"]}
            if ad["fixed_href"] != ad["href"]:
                fields["href"], back["href"] = ad["fixed_href"], ad["href"]
            try:
                if ad["sitelink_problems"] and old_set in sets:
                    if old_set not in new_sets:
                        fixed = [{**s, "href": normalize_href(s["href"], t)} for s in sets[old_set]]
                        new_sets[old_set] = (ad_extras.create_sitelink_set(token, login, fixed), [s["href"] for s in fixed])
                    fields["extras"] = {"sitelink_set_id": new_sets[old_set][0]}
                    back["extras"] = {"sitelink_set_id": old_set}
                if not fields:
                    continue
                update_text_ad(user_id, ad["ad_row_id"], **fields)
            except YandexError as exc:
                out["errors"].append(f"Объявление {ad['ad_id']}: {exc.message or exc.code}")
                continue
            if "href" in fields:
                out["ads_fixed"] += 1
            if "extras" in fields:
                out["sitelinks_fixed"] += 1
                with pool.connection() as conn:
                    conn.execute(
                        "UPDATE direct_ads SET sitelink_hrefs = %s WHERE id = %s", (Jsonb(new_sets[old_set][1]), ad["ad_row_id"])
                    )
            undo_steps.append({"op": "ad_update", "args": back})

    out["status"] = "ok" if not out["errors"] else ("partial" if undo_steps else "error")
    if journal and undo_steps:
        log_action(
            user_id,
            "links",
            {
                "campaign_row_id": campaign_row_id,
                "tracking": res["fixed_tracking"],
                "groups": len(res["groups"]),
                "ads": len(res["ads"]),
            },
            out,
            "ok" if not out["errors"] else "partial",
            title=f"Ссылки «{name}» по шаблону сайта",
            undo={"label": "Вернуть прежние ссылки", "steps": undo_steps},
        )
    out["undo_steps"] = undo_steps
    return out


_PARAM_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]{0,49}")
_VALUE_RE = re.compile(r"[^\s&#?=]{1,100}")


def clean_params(params) -> dict[str, str]:
    """{параметр: значение} для ссылки кампании: без пробелов и служебных знаков адреса."""
    if not isinstance(params, dict) or not params:
        raise YandexError("args", "Укажите параметр ссылки и его значение, например ref и Telegram")
    out: dict[str, str] = {}
    for key, value in params.items():
        key, value = str(key or "").strip(), str(value if value is not None else "").strip()
        if not _PARAM_RE.fullmatch(key):
            raise YandexError("args", f"Имя параметра «{key}» — латиница, цифры и подчёркивание")
        if not _VALUE_RE.fullmatch(value):
            raise YandexError("args", f"Значение {key} — без пробелов и знаков & # ? =, до 100 символов")
        out[key] = value
    return out


def campaign_params_plan(user_id: int, campaign_row_id: int, params) -> dict:
    """Что станет с параметрами ссылки кампании: {own — что записать (None — как в шаблоне), template — шаблон
    кампании после замены, before — значения сейчас}. Меток (utm) здесь быть не может — они в параметрах кампании."""
    params = clean_params(params)
    t, choice = _campaign_link_row(user_id, campaign_row_id)
    if t is None:
        raise YandexError("url-template", "У сайта не задан шаблон ссылки — укажите его в настройках сайта")
    now = dict(with_own(t, choice["own"])["ad_params"])
    for key, value in params.items():
        if _misplaced(key, t) or _is_tracking(key, value):
            raise YandexError("args", f"{key} — метка: она задаётся в параметрах кампании, а не в ссылке объявления")
    own = own_values(t, params)
    after = merge_link_choice(choice, own=own)["own"]
    return {
        "own": own,
        "params": params,
        "before": {key: now.get(key, "") for key in params},
        "previous_own": {key: choice["own"].get(key) for key in params},
        "template": with_own(t, after),
    }


def campaign_params_effect(user_id: int, campaign_row_id: int, plan: dict) -> dict:
    """Сколько ссылок перепишет замена параметра (plan — из campaign_params_plan): по данным последней синхронизации."""
    ads = [a for a in _campaign_ads(user_id, [campaign_row_id]).get(campaign_row_id, []) if (a.get("state") or "") != "ARCHIVED"]
    res = check_campaign(plan["template"], None, ads)
    return {
        "ads_total": len(ads),
        "ads": sum(1 for a in res["ads"] if a["fixable"] and a["fixed_href"] != a["href"]),
        "sitelinks": sum(1 for a in res["ads"] if a["fixable"] and a["sitelink_problems"]),
        # Объявления, которые Директ отправит на модерацию: у них меняется адрес или набор быстрых ссылок.
        "touched": sum(1 for a in res["ads"] if a["fixable"]),
        "manual": sum(1 for a in res["ads"] if not a["fixable"]),
    }


def set_campaign_params(user_id: int, campaign_row_id: int, params) -> dict:
    """
    Свой параметр ссылки у кампании (ref=Telegram): значение закрепляется за ней, адреса объявлений и
    быстрых ссылок переписываются под него; тексты не меняются. Значение как в шаблоне — вернуть шаблонное.
    Откат — прежнее значение и прежние адреса.
    """
    from app.actions import get_campaign_rows

    plan = campaign_params_plan(user_id, campaign_row_id, params)
    rows = get_campaign_rows(user_id, [campaign_row_id])
    if not rows:
        raise YandexError("not-found")
    name = rows[0]["name"]
    save_link_choice(
        user_id,
        campaign_row_id,
        own=plan["own"],
        asked={key: [v for v in (value, plan["before"][key]) if v] for key, value in plan["params"].items()},
    )
    try:
        out = fix_campaign_links(user_id, campaign_row_id, journal=False)
    except YandexError:
        # Ссылки не тронуты — и выбор возвращаем: иначе кампания числилась бы с ref, которого в ней нет.
        save_link_choice(user_id, campaign_row_id, own=plan["previous_own"])
        raise
    steps = out.pop("undo_steps", [])
    if out["status"] == "error":
        save_link_choice(user_id, campaign_row_id, own=plan["previous_own"])
        raise YandexError("links", "; ".join(out["errors"]) or "Ссылки не изменены")
    back = {"op": "campaign_link_params", "args": {"campaign_row_id": campaign_row_id, "own": plan["previous_own"]}}
    label = ", ".join(f"{k}={v}" for k, v in plan["params"].items())
    log_action(
        user_id,
        "links",
        {"campaign_row_id": campaign_row_id, "params": plan["params"]},
        out,
        "ok" if not out["errors"] else "partial",
        title=f"Ссылки «{name}»: {label}",
        undo={"label": "Вернуть прежние ссылки", "steps": [back, *steps]},
    )
    out["params"] = plan["params"]
    out["note"] = "Изменённые объявления и быстрые ссылки Директ заново отправит на модерацию; тексты не менялись."
    return out


def fix_links(user_id: int, campaign_row_ids: list[int], progress=None) -> dict:
    items = []
    for n, rid in enumerate(campaign_row_ids):
        if progress:
            progress(n, len(campaign_row_ids), "Исправляю ссылки")
        try:
            items.append(fix_campaign_links(user_id, int(rid)))
        except YandexError as exc:
            items.append({"campaign_row_id": rid, "status": "error", "errors": [exc.message or exc.code]})
    for item in items:
        item.pop("undo_steps", None)
    return {
        "items": items,
        "tracking_fixed": sum(1 for i in items if i.get("tracking_fixed")),
        "groups_fixed": sum(int(i.get("groups_fixed") or 0) for i in items),
        "ads_fixed": sum(int(i.get("ads_fixed") or 0) for i in items),
        "sitelinks_fixed": sum(int(i.get("sitelinks_fixed") or 0) for i in items),
        "note": "Исправленные объявления и быстрые ссылки Директ заново отправит на модерацию; метки модерацию не требуют.",
    }
