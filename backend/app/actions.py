"""Действия над кампаниями Директа: создание, копия, настройки, массовые операции и журнал."""

from __future__ import annotations

import base64
import json
import logging
from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import urlsplit

import httpx
from psycopg.types.json import Jsonb

from app import audiences, direct_api, links
from app.clock import today_msk
from app.db import pool
from app.direct_sync import (
    _money_to_kopecks,
    get_campaign_rows,
    insert_campaign_local,
    remove_campaign_local,
    update_campaign_local_state,
)
from app.journal import ACTION_TITLES, _workspace_for, journal_quiet, log_action
from app.strategy_info import priority_goals_from_api, uses_priority_goals
from app.yandex import YandexError, get_connection_access_token

log = logging.getLogger("app.actions")

BULK_ACTIONS = {"pause", "resume", "set_budget", "archive", "unarchive", "delete"}
BULK_LIMIT = 500
UPDATE_BATCH = 10  # campaigns.update — не более 10 кампаний за вызов
ADD_BATCH = 1000  # adgroups/keywords/ads.add — до 1000 объектов за вызов
# Поля update_campaign_settings словами — для журнала, отката и ИИ.
SETTINGS_LABELS = {
    "name": "название",
    "start_date": "дата начала",
    "end_date": "дата окончания",
    "daily_budget_rub": "дневной бюджет",
    "strategy": "стратегия",
    "negative_keywords": "минус-фразы",
    "excluded_sites": "запрещённые площадки",
    "schedule": "расписание",
    "consider_working_weekends": "рабочие выходные",
    "counter_ids": "счётчики",
    "priority_goals": "ключевые цели",
    "attribution_model": "атрибуция",
    "settings": "опции",
    "tracking_params": "параметры ссылок",
    "client_info": "информация о клиенте",
}

# --- Доступ к API ------------------------------------------------------------------------------


def _call_campaigns(access_token: str, client_login: str, method: str, params: dict) -> dict:
    # ЕПК v5 не создаёт и не правит («тип кампании не поддерживается в v5, используйте v501»);
    # существующие ЕПК v5 отдаёт как TEXT_CAMPAIGN, и TextCampaign через v5 с ними работает.
    unified = "UnifiedCampaignFieldNames" in params or any("UnifiedCampaign" in c for c in params.get("Campaigns") or [])
    return direct_api.call(access_token, client_login, "campaigns", method, params, version="v501" if unified else "v5")


def _account_creds(user_id: int, account_id: int) -> dict:
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT id, connection_id, client_login, enabled
            FROM direct_accounts
            WHERE id = %s AND user_id = %s
            """,
            (account_id, user_id),
        ).fetchone()
    if row is None:
        raise YandexError("not-found")
    if not row.get("enabled"):
        raise YandexError("disabled")
    return row


def _campaign_full(user_id: int, campaign_row_id: int) -> dict:
    with pool.connection() as conn:
        row = conn.execute(
            """
            SELECT c.id, c.account_id, c.campaign_id, c.name, c.campaign_type, c.state, c.status,
                   c.daily_budget_kopecks, c.strategy, c.link_params, a.connection_id, a.client_login, a.enabled
            FROM direct_campaigns c
            JOIN direct_accounts a ON a.id = c.account_id
            WHERE c.id = %s AND c.user_id = %s
            """,
            (campaign_row_id, user_id),
        ).fetchone()
    if row is None:
        raise YandexError("not-found")
    if not row["enabled"]:
        raise YandexError("disabled")
    return row


def _get_all(token, client_login: str, service: str, params: dict, key: str, *, version: str = "v5") -> list[dict]:
    """get с постраничной выборкой (LimitedBy)."""
    out: list[dict] = []
    offset = 0
    while True:
        result = direct_api.call(
            token, client_login, service, "get", {**params, "Page": {"Limit": 10_000, "Offset": offset}}, version=version
        )
        out.extend(result.get(key) or [])
        if result.get("LimitedBy") is None:
            return out
        offset = int(result["LimitedBy"])


def _added_id(result: dict, key: str = "AddResults") -> int:
    errors = direct_api.item_errors(result, key)
    if errors:
        raise YandexError("direct", errors[0][1])
    items = result.get(key) or []
    if not items or not items[0].get("Id"):
        raise YandexError("direct")
    return int(items[0]["Id"])


def _clean(value):
    """Директ не принимает null во вложенных структурах add — выбрасываем пустое."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_clean(v) for v in value if v is not None]
    return value


def _micros(rub) -> int:
    return int(round(float(rub) * 1_000_000))


def _rub(micros) -> float | None:
    kopecks = _money_to_kopecks(micros)
    return None if kopecks is None else kopecks / 100


# --- Справочники настроек ----------------------------------------------------------------------

CAMPAIGN_TYPES = {"TEXT_CAMPAIGN": "Текстово-графическая", "UNIFIED_CAMPAIGN": "Единая перфоманс-кампания (ЕПК)"}
_TYPE_BLOCK = {"TEXT_CAMPAIGN": "TextCampaign", "UNIFIED_CAMPAIGN": "UnifiedCampaign"}

STRATEGY_PARAMS = {
    "weekly_budget_rub": "Недельный бюджет, ₽",
    "bid_ceiling_rub": "Максимальная ставка, ₽",
    "average_cpc_rub": "Средняя цена клика, ₽",
    "average_cpa_rub": "Цена конверсии, ₽",
    "goal_id": "Цель Метрики",
}

# Автостратегии: подпись, структура в API, {параметр: (поле API, обязателен)}.
AUTO_STRATEGIES = {
    "WB_MAXIMUM_CLICKS": (
        "Максимум кликов",
        "WbMaximumClicks",
        {"weekly_budget_rub": ("WeeklySpendLimit", True), "bid_ceiling_rub": ("BidCeiling", False)},
    ),
    "WB_MAXIMUM_CONVERSION_RATE": (
        "Максимум конверсий",
        "WbMaximumConversionRate",
        {
            "weekly_budget_rub": ("WeeklySpendLimit", True),
            "goal_id": ("GoalId", True),
            "bid_ceiling_rub": ("BidCeiling", False),
        },
    ),
    "AVERAGE_CPC": (
        "Средняя цена клика",
        "AverageCpc",
        {"average_cpc_rub": ("AverageCpc", True), "weekly_budget_rub": ("WeeklySpendLimit", False)},
    ),
    "AVERAGE_CPA": (
        "Средняя цена конверсии",
        "AverageCpa",
        {
            "average_cpa_rub": ("AverageCpa", True),
            "goal_id": ("GoalId", True),
            "weekly_budget_rub": ("WeeklySpendLimit", False),
            "bid_ceiling_rub": ("BidCeiling", False),
        },
    ),
    # По нескольким целям: цена конверсии — ценности ключевых целей кампании (PriorityGoals).
    "PAY_FOR_CONVERSION_MULTIPLE_GOALS": (
        "Оплата за конверсии по нескольким целям",
        "PayForConversionMultipleGoals",
        {"weekly_budget_rub": ("WeeklySpendLimit", True)},
    ),
    "AVERAGE_CPA_MULTIPLE_GOALS": (
        "Средняя цена конверсии по нескольким целям",
        "AverageCpaMultipleGoals",
        {"weekly_budget_rub": ("WeeklySpendLimit", True), "bid_ceiling_rub": ("BidCeiling", False)},
    ),
    "PAY_FOR_CONVERSION": (
        "Оплата за конверсии",
        "PayForConversion",
        {
            "average_cpa_rub": ("Cpa", True),
            "goal_id": ("GoalId", True),
            "weekly_budget_rub": ("WeeklySpendLimit", False),
        },
    ),
}
MANUAL_LABELS = {
    "HIGHEST_POSITION": "Ручные ставки",
    "MAXIMUM_COVERAGE": "Ручные ставки",
    "SERVING_OFF": "Не показывать",
    "NETWORK_DEFAULT": "Как на поиске",
}

CAMPAIGN_SETTINGS = {
    "ADD_METRICA_TAG": ("Размечать ссылки для Метрики (yclid)", True),
    "ENABLE_SITE_MONITORING": ("Останавливать показы, если сайт недоступен", True),
}

ATTRIBUTION_MODELS = {
    "AUTO": "Автоматическая",
    "LYDC": "Последний переход из Директа",
    "LSC": "Последний значимый переход",
    "FC": "Первый переход",
    "LC": "Последний переход",
    "LYDCCD": "Последний переход из Директа (кросс-девайс)",
    "LSCCD": "Последний значимый переход (кросс-девайс)",
    "FCCD": "Первый переход (кросс-девайс)",
}
# С 21.04.2026 LSC, FC, LYDC и LYDCCD выбрать нельзя: Директ переводит их в ближайшие действующие.
ATTRIBUTION_SELECTABLE = ("AUTO", "LC", "LSCCD", "FCCD")
_ATTRIBUTION_REPLACED = {"LSC": "LSCCD", "FC": "FCCD", "LYDC": "AUTO", "LYDCCD": "AUTO"}


def attribution_for_api(value) -> str | None:
    """Модель атрибуции из формы, ИИ или исходной кампании → действующая в Директе (None — неизвестная)."""
    model = str(value or "").strip().upper()
    model = _ATTRIBUTION_REPLACED.get(model, model)
    return model if model in ATTRIBUTION_SELECTABLE else None

SCHEDULE_PRESETS = {
    "always": "Круглосуточно, без выходных",
    "workdays": "Только будни, круглосуточно",
    "workhours": "Будни, 9:00–19:00",
    "daytime": "Каждый день, 8:00–23:00",
}


def campaign_options() -> dict:
    """Справочник для формы создания/настроек и для ИИ-агента."""

    def params(kind: str) -> list[dict]:
        return [
            {"key": key, "label": STRATEGY_PARAMS[key], "required": required}
            for key, (_field, required) in AUTO_STRATEGIES[kind][2].items()
        ]

    auto = [{"id": k, "label": v[0], "manual": False, "params": params(k)} for k, v in AUTO_STRATEGIES.items()]
    manual = {"id": "HIGHEST_POSITION", "label": "Ручные ставки", "manual": True, "params": []}
    off = {"id": "SERVING_OFF", "label": "Не показывать на поиске", "manual": False, "params": []}
    no_network = {"id": "SERVING_OFF", "label": "Не показывать в сетях"}
    network_auto = [{"id": "NETWORK_DEFAULT", "label": "Показывать в сетях по стратегии поиска"}, no_network]
    # Ручных ставок в сетях нет: Директ ведёт текстовые кампании как ЕПК и MAXIMUM_COVERAGE отклоняет.
    networks = {"HIGHEST_POSITION": [no_network], "AUTO": network_auto, "SERVING_OFF": auto}
    text = {"search_strategies": [manual, *auto, off], "network_by_search": networks}
    # У ручных ставок ЕПК на поиске бюджет недельный (с 29.06.2026); v5 для ТГО HighestPosition не знает.
    weekly = {"key": "weekly_budget_rub", "label": STRATEGY_PARAMS["weekly_budget_rub"], "required": False}
    unified = {"search_strategies": [{**manual, "params": [weekly]}, *auto, off], "network_by_search": networks}
    return {
        "types": [{"id": k, "label": v} for k, v in CAMPAIGN_TYPES.items()],
        **text,
        "by_type": {"TEXT_CAMPAIGN": text, "UNIFIED_CAMPAIGN": unified},
        "settings": [{"id": k, "label": v[0], "default": v[1]} for k, v in CAMPAIGN_SETTINGS.items()],
        "attribution_models": [{"id": k, "label": ATTRIBUTION_MODELS[k]} for k in ATTRIBUTION_SELECTABLE],
        "schedule_presets": [{"id": k, "label": v} for k, v in SCHEDULE_PRESETS.items()],
        "min_daily_budget_rub": 300,
        "min_weekly_budget_rub": 300,
    }


def _auto_block(kind: str, strategy: dict) -> dict:
    label, struct, fields = AUTO_STRATEGIES[kind]
    block: dict = {}
    for key, (field, required) in fields.items():
        value = strategy.get(key)
        if value in (None, "", 0, "0"):
            if required:
                raise YandexError("strategy", f"{label}: заполните «{STRATEGY_PARAMS[key]}»")
            continue
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise YandexError("strategy", f"{label}: «{STRATEGY_PARAMS[key]}» — не число") from exc
        if number <= 0:
            raise YandexError("strategy", f"{label}: «{STRATEGY_PARAMS[key]}» должно быть больше нуля")
        block[field] = int(number) if key == "goal_id" else _micros(number)
    return {"BiddingStrategyType": kind, struct: block}


def strategy_choices() -> str:
    """Допустимые значения search и network — в тексте ошибки, чтобы ИИ не гадал, а исправил за один раз."""
    return (
        "search — HIGHEST_POSITION (ручные ставки) или автостратегия: " + ", ".join(AUTO_STRATEGIES)
        + "; network — NETWORK_DEFAULT или SERVING_OFF"
    )


def _strategy_name(value, default: str = "") -> str:
    """Название стратегии из формы или ИИ: строка в любом регистре; true, число или объект — не название."""
    if not value:
        return default
    if not isinstance(value, str):
        raise YandexError("strategy", f"Стратегия — строкой, а не {value!r}: {strategy_choices()}")
    return value.strip().upper() or default


def build_bidding_strategy(strategy: dict | None, ctype: str = "TEXT_CAMPAIGN") -> tuple[dict, bool]:
    """Стратегия из формы → BiddingStrategy API и признак ручного управления ставками.

    Ручных ставок в сетях (MAXIMUM_COVERAGE) Директ больше не принимает, а недельный бюджет
    ручных ставок ЕПК задаётся в HighestPosition.WeeklySpendLimit.
    """
    strategy = strategy or {}
    unified = ctype == "UNIFIED_CAMPAIGN"
    search = _strategy_name(strategy.get("search"), "HIGHEST_POSITION")
    network = _strategy_name(strategy.get("network"))
    if network == "MAXIMUM_COVERAGE":
        raise YandexError("strategy", "Ручных ставок в сетях в Директе нет — в сетях работает только автостратегия")
    if search == "HIGHEST_POSITION":
        network = network or "SERVING_OFF"
        if network != "SERVING_OFF":
            raise YandexError(
                "strategy",
                "При ручных ставках на поиске показов в сетях нет: network — SERVING_OFF, а для показов в сетях "
                "на поиске нужна автостратегия",
            )
        manual: dict = {"BiddingStrategyType": "HIGHEST_POSITION"}
        if unified and strategy.get("weekly_budget_rub") not in (None, "", 0, "0"):
            try:
                weekly = float(strategy["weekly_budget_rub"])
            except (TypeError, ValueError) as exc:
                raise YandexError("strategy", "Ручные ставки: недельный бюджет — не число") from exc
            if weekly <= 0:
                raise YandexError("strategy", "Ручные ставки: недельный бюджет должен быть больше нуля")
            manual["HighestPosition"] = {"WeeklySpendLimit": _micros(weekly)}
        return {"Search": manual, "Network": {"BiddingStrategyType": network}}, True
    if search in AUTO_STRATEGIES:
        network = network or "NETWORK_DEFAULT"
        if network not in ("NETWORK_DEFAULT", "SERVING_OFF"):
            raise YandexError("strategy", "При автостратегии на поиске сети работают по ней же или выключены")
        return {"Search": _auto_block(search, strategy), "Network": {"BiddingStrategyType": network}}, False
    if search == "SERVING_OFF":
        if network in AUTO_STRATEGIES:
            return {"Search": {"BiddingStrategyType": "SERVING_OFF"}, "Network": _auto_block(network, strategy)}, False
        raise YandexError("strategy", "Кампания должна показываться хотя бы на поиске или в сетях")
    raise YandexError("strategy", f"Неизвестная стратегия «{search}»: {strategy_choices()}")


def strategy_from_api(bidding: dict | None) -> dict:
    """BiddingStrategy из Директа → плоский вид формы."""
    bidding = bidding or {}
    search = bidding.get("Search") or {}
    network = bidding.get("Network") or {}
    out: dict = {
        "search": search.get("BiddingStrategyType") or "",
        "network": network.get("BiddingStrategyType") or "",
    }
    for part in (search, network):
        kind = part.get("BiddingStrategyType")
        if kind not in AUTO_STRATEGIES:
            continue
        _label, struct, fields = AUTO_STRATEGIES[kind]
        block = part.get(struct) or {}
        for key, (field, _required) in fields.items():
            value = block.get(field)
            if value is None:
                continue
            out[key] = int(value) if key == "goal_id" else _rub(value)
    weekly = manual_weekly_limit(bidding)
    if weekly:
        out["weekly_budget_rub"] = _rub(weekly)
    out["manual"] = out["search"] == "HIGHEST_POSITION" or (
        out["search"] == "SERVING_OFF" and out["network"] == "MAXIMUM_COVERAGE"
    )
    return out


def manual_weekly_limit(bidding: dict | None) -> int | None:
    """Недельный бюджет ручных ставок ЕПК в микроединицах; None — не задан (тогда работает дневной)."""
    search = (bidding or {}).get("Search") or {}
    if search.get("BiddingStrategyType") != "HIGHEST_POSITION":
        return None
    value = (search.get("HighestPosition") or {}).get("WeeklySpendLimit")
    return int(value) if value else None


def strategy_label(strategy: dict) -> str:
    search = strategy.get("search") or ""
    network = strategy.get("network") or ""
    if search == "SERVING_OFF":
        name = AUTO_STRATEGIES[network][0] if network in AUTO_STRATEGIES else MANUAL_LABELS.get(network, network)
        return f"Только сети: {name}"
    name = AUTO_STRATEGIES[search][0] if search in AUTO_STRATEGIES else MANUAL_LABELS.get(search, search)
    return name if network in ("SERVING_OFF", "") else f"{name} + сети"


def _schedule_pct(value) -> int:
    try:
        pct = int(value)
    except (TypeError, ValueError):
        return 0
    if pct <= 0:
        return 0
    return max(10, min(200, round(pct / 10) * 10))


def schedule_grid(value) -> list[list[int]] | None:
    """None — показывать всегда; иначе 7×24 процента ставки (0 — не показывать)."""
    if value in (None, "", "always"):
        return None
    if value == "workdays":
        return [[100] * 24 if day < 5 else [0] * 24 for day in range(7)]
    if value == "workhours":
        return [[100 if 9 <= h < 19 else 0 for h in range(24)] if day < 5 else [0] * 24 for day in range(7)]
    if value == "daytime":
        return [[100 if 8 <= h < 23 else 0 for h in range(24)] for _day in range(7)]
    if isinstance(value, list) and len(value) == 7 and all(isinstance(r, list) and len(r) == 24 for r in value):
        grid = [[_schedule_pct(v) for v in row] for row in value]
        if all(v == 100 for row in grid for v in row):
            return None
        weekday_hours = sum(1 for row in grid[:5] for v in row if v)
        if weekday_hours < 40:
            raise YandexError("schedule", "Директ требует не меньше 40 часов показов в будни")
        return grid
    raise YandexError("schedule", "Неверное расписание показов")


def _time_targeting(grid: list[list[int]], consider_working_weekends: bool = True) -> dict:
    return {
        "Schedule": {"Items": [",".join(str(v) for v in [day + 1, *row]) for day, row in enumerate(grid)]},
        "ConsiderWorkingWeekends": "YES" if consider_working_weekends else "NO",
    }


def _grid_from_api(time_targeting: dict | None) -> list[list[int]] | None:
    items = ((time_targeting or {}).get("Schedule") or {}).get("Items") or []
    if not items:
        return None
    grid = [[100] * 24 for _ in range(7)]
    for item in items:
        parts = [p.strip() for p in str(item).split(",")]
        try:
            day = int(parts[0]) - 1
            values = [int(p) for p in parts[1:25]]
        except (ValueError, IndexError):
            continue
        if 0 <= day < 7 and len(values) == 24:
            grid[day] = values
    return None if all(v == 100 for row in grid for v in row) else grid


def _phrases(value) -> list[str]:
    from app.adgroups import _parse_phrases

    return _parse_phrases(value)


def _negatives(value) -> list[str]:
    from app.negative_lists import _validated

    # Как в списках минус-фраз: «-слово -слово» из интерфейса Директа (минус в начале API отклоняет),
    # проверка слов и лимита длины.
    return _validated(value)


def _sites(value) -> list[str]:
    raw = value.replace(",", "\n").splitlines() if isinstance(value, str) else list(value or [])
    out: list[str] = []
    for item in raw:
        site = str(item).strip().lower()
        for prefix in ("https://", "http://", "www."):
            if site.startswith(prefix):
                site = site[len(prefix) :]
        site = site.split("/")[0]
        if site and site not in out:
            out.append(site)
    if len(out) > 1000:
        raise YandexError("limit", "Не больше 1000 запрещённых площадок")
    return out


def _settings_items(values: dict | None, *, defaults: bool) -> list[dict]:
    values = values or {}
    out = []
    for option, (_label, default) in CAMPAIGN_SETTINGS.items():
        if option in values:
            enabled = bool(values[option])
        elif defaults:
            enabled = default
        else:
            continue
        out.append({"Option": option, "Value": "YES" if enabled else "NO"})
    return out


def _date(value, field: str) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise YandexError("date", f"Неверная дата: {field}") from exc


def _name(value) -> str:
    name = str(value or "").strip()[:255]
    if not name:
        raise YandexError("empty", "Укажите название кампании")
    return name


def _counter_list(values) -> list[int]:
    out: list[int] = []
    for value in values or []:
        try:
            counter_id = int(value)
        except (TypeError, ValueError):
            continue
        if counter_id > 0 and counter_id not in out:
            out.append(counter_id)
    return out


MIN_GOAL_VALUE_MICROS = 300_000  # Директ: Value обязательно, от 0,3 ₽; 0 и пустое отклоняет


def _priority_goals(values) -> list[dict]:
    """Ключевые цели из формы или ИИ → PriorityGoals. Без ценности цель не передать: Директ требует от 0,3 ₽."""
    out = []
    for item in values or []:
        try:
            goal_id = int(item.get("goal_id"))
        except (TypeError, ValueError, AttributeError):
            continue  # строка без выбранной цели
        if goal_id <= 0:
            continue
        try:
            value = _micros(item.get("value_rub") or 0)
        except (TypeError, ValueError, OverflowError):
            value = -1
        if value < MIN_GOAL_VALUE_MICROS:
            raise YandexError(
                "goals",
                f"Укажите ценность цели {goal_id}: в priority_goals у неё value_rub — ₽ за конверсию, "
                "Директ принимает от 0,3 ₽",
            )
        out.append({"GoalId": goal_id, "Value": value})
    return out


def check_multi_goals(strategy: dict, goals: list) -> None:
    """Стратегии *_MULTIPLE_GOALS Директ принимает только с 2+ ключевыми целями — иначе ошибка уже после всего остального."""
    kinds = [str(strategy.get(k) or "").upper() for k in ("search", "network")]
    if any(k.endswith("_MULTIPLE_GOALS") for k in kinds) and len(goals) < 2:
        raise YandexError(
            "goals",
            f"Стратегии по нескольким целям нужно от 2 ключевых целей в priority_goals (сейчас {len(goals)}). "
            "Для одной цели — PAY_FOR_CONVERSION или AVERAGE_CPA с goal_id",
        )


# --- Создание ----------------------------------------------------------------------------------


def create_campaign(user_id: int, *, account_id: int, spec: dict, workspace_id: int | None = None) -> dict:
    """
    Новая кампания в выбранном кабинете (черновик). spec — см. campaign_options():
    type, name, start_date, end_date, strategy{search, network, параметры}, daily_budget_rub,
    negative_keywords, excluded_sites, schedule, settings{}, attribution_model, counter_ids,
    priority_goals[{goal_id, value_rub}], tracking_params и группы
    groups[{name, region_ids, keywords, bid_rub, ad{title, title2, text, href}, audiences[]}]
    (аудитории — см. app.audiences; группа может быть только по аудитории, без фраз).
    """
    from app.workspaces import attach_campaign, require_workspace, workspace_goals

    ctype = str(spec.get("type") or "TEXT_CAMPAIGN").upper()
    if ctype not in CAMPAIGN_TYPES:
        raise YandexError("type", "Поддерживаются текстово-графические кампании и ЕПК")
    name = _name(spec.get("name"))
    account = _account_creds(user_id, account_id)
    ws = require_workspace(user_id, workspace_id) if workspace_id else None

    today = today_msk()
    start = max(_date(spec.get("start_date"), "дата начала") or today, today)
    end = _date(spec.get("end_date"), "дата окончания")
    if end and end < start:
        raise YandexError("date", "Дата окончания раньше даты начала")

    strategy = dict(spec.get("strategy") or {})
    if ws and ws.get("goal_id") and not strategy.get("goal_id"):
        strategy["goal_id"] = ws["goal_id"]
    bidding, manual = build_bidding_strategy(strategy, ctype)

    body: dict = {"Name": name, "StartDate": start.isoformat(), "TimeZone": "Europe/Moscow"}
    if end:
        body["EndDate"] = end.isoformat()
    daily = spec.get("daily_budget_rub")
    daily_kopecks = None
    if daily not in (None, "", 0):
        if not manual:
            raise YandexError("budget", "Дневной бюджет — только для ручных ставок; у автостратегии задайте недельный")
        if manual_weekly_limit(bidding):
            raise YandexError("budget", "Задан недельный бюджет ручных ставок — дневной не нужен")
        if float(daily) <= 0:
            raise YandexError("budget")
        body["DailyBudget"] = {"Amount": _micros(daily), "Mode": "STANDARD"}
        daily_kopecks = int(round(float(daily) * 100))
    negatives = _negatives(spec.get("negative_keywords"))
    if negatives:
        body["NegativeKeywords"] = {"Items": negatives}
    sites = _sites(spec.get("excluded_sites"))
    if sites:
        body["ExcludedSites"] = {"Items": sites}
    grid = schedule_grid(spec.get("schedule"))
    if grid:
        body["TimeTargeting"] = _time_targeting(grid, spec.get("consider_working_weekends", True) is not False)

    counters = _counter_list(spec.get("counter_ids"))
    if ws and int(ws["counter_id"]) not in counters:
        counters.insert(0, int(ws["counter_id"]))
    block: dict = {"BiddingStrategy": bidding, "Settings": _settings_items(spec.get("settings"), defaults=True)}
    if counters:
        block["CounterIds"] = {"Items": counters}
    goals = _priority_goals(spec.get("priority_goals"))
    check_multi_goals(strategy, goals)
    if goals:
        block["PriorityGoals"] = {"Items": goals}
    attribution = attribution_for_api(spec.get("attribution_model"))
    if attribution:
        block["AttributionModel"] = attribution
    tracking = str(spec.get("tracking_params") or "").strip().lstrip("?")
    template = _ws_link_template(ws)
    if template:
        # Метки сайта — сразу в кампанию: в объявлениях остаётся адрес и ref.
        tracking = links.merge_tracking(tracking, template)
    if tracking:
        block["TrackingParams"] = tracking[:1024]
    body[_TYPE_BLOCK[ctype]] = block

    groups = spec_groups(spec)
    # Без региона группа показывалась бы по всей России — такого молча не делаем.
    for n, group in enumerate(groups, 1):
        if not group_regions(group):
            name = str(group.get("name") or f"Группа {n}").strip()
            raise YandexError("args", f"Группа «{name}»: укажите регионы показа — без них группу не создаём")
    flat = strategy_from_api(bidding)
    token = get_connection_access_token(account["connection_id"], user_id)
    # Аудитории проверяем до создания: неверная цель или условие не должны оставить полкампании.
    allowed = {int(g["goal_id"]) for g in workspace_goals(user_id, int(ws["id"]))} if ws else None
    audience_ctx = audiences.prepare(
        token,
        account["client_login"],
        groups,
        network=flat["network"] != "SERVING_OFF",
        allowed_goals=allowed or None,
        rights=audiences.account_rights(user_id, account_id),
    )
    result = _call_campaigns(token, account["client_login"], "add", {"Campaigns": [body]})
    campaign_id = _added_id(result)
    warnings = [text for _i, text in direct_api.item_warnings(result, "AddResults")]

    row = insert_campaign_local(
        user_id,
        account_id,
        campaign_id=campaign_id,
        name=name,
        campaign_type=ctype,
        state="OFF",
        status="DRAFT",
        strategy=flat["search"] if flat["search"] != "SERVING_OFF" else flat["network"],
        daily_budget_kopecks=daily_kopecks,
        negative_keywords=negatives,
        counter_ids=counters,
        start_date=start.isoformat(),
        bidding_strategy=bidding,
        priority_goals=priority_goals_from_api(goals),
        attribution_model=block.get("AttributionModel") or "",
    )
    if ws:
        attach_campaign(user_id, int(ws["id"]), row["id"])
    _update_local(row["id"], {"tracking_params": block.get("TrackingParams") or ""})
    # Свой ref кампании (маркетолог выбрал его вместо шаблонного) — до объявлений: их ссылки ставятся уже по нему.
    choice = links.link_choice(spec.get("link_params"))
    if choice["own"] or choice["asked"]:
        links.save_link_choice(user_id, row["id"], own=choice["own"], asked=choice["asked"])

    groups_out: list[dict] = []
    for index, group in enumerate(groups):
        try:
            # Группы, фразы и объявления — часть создания кампании, отдельных записей в журнале не нужно.
            with journal_quiet():
                group_out = _create_group(
                    user_id,
                    row["id"],
                    group,
                    manual=manual,
                    n=index + 1,
                    audiences_ctx=audience_ctx,
                    audiences_list=audience_ctx["groups"][index],
                    token=token,
                    client_login=account["client_login"],
                )
            # Чья беда — видно сразу: «Окна ПВХ: не добавлено фраз: 2».
            label = str(group.get("name") or "").strip()
            for text in group_out.pop("warnings", []):
                warnings.append(text if not label or text.startswith("Группа") else f"«{label}»: {text}")
            groups_out.append(group_out)
        except YandexError as exc:
            name = str(group.get("name") or "").strip()
            warnings.append(f"Группа{f' «{name}»' if name else ''} не создана: {exc.message or exc.code}")

    group_out = groups_out[0] if groups_out else None
    out = {"campaign": row, "group": group_out, "groups": groups_out, "warnings": warnings, "status": "ok"}
    log_action(
        user_id,
        "create",
        {"account_id": account_id, "campaign_row_id": row["id"], "name": name, "type": ctype, "strategy": strategy},
        {"campaign_id": campaign_id, "groups": groups_out, "warnings": warnings},
        "ok",
        workspace_id=int(ws["id"]) if ws else None,
        title=f"Создание кампании «{name}»",
        undo=_delete_undo(row["id"], "Удалить созданную кампанию"),
    )
    return out


def _ws_link_template(ws: dict | None) -> dict | None:
    if not ws:
        return None
    try:
        return links.parse_template(ws.get("url_template"))
    except YandexError:
        return None


def _delete_undo(campaign_row_id: int, label: str) -> dict:
    return {
        "label": label,
        "danger": True,
        "steps": [{"op": "campaigns_action", "args": {"campaign_ids": [campaign_row_id], "action": "delete"}}],
    }


MAX_NEW_GROUPS = 20


def spec_groups(spec: dict) -> list[dict]:
    """Группы новой кампании: spec.groups или одна spec.group (старый формат)."""
    raw = spec.get("groups")
    if raw in (None, "", []):
        raw = [spec["group"]] if spec.get("group") else []
    if not isinstance(raw, list) or not all(isinstance(g, dict) for g in raw):
        raise YandexError("args", "groups — список групп {name, region_ids, keywords, bid_rub, ad}")
    if len(raw) > MAX_NEW_GROUPS:
        raise YandexError("args", f"Не больше {MAX_NEW_GROUPS} групп в новой кампании")
    return raw


def group_regions(group: dict) -> list[int]:
    """Регионы группы из spec; пустой список — регион не выбран (Россию молча не ставим)."""
    return [int(r) for r in group.get("region_ids") or [] if str(r).lstrip("-").isdigit()]


def _create_group(
    user_id: int,
    campaign_row_id: int,
    group: dict,
    *,
    manual: bool,
    n: int = 1,
    audiences_ctx: dict | None = None,
    audiences_list: list[dict] | None = None,
    token=None,
    client_login: str | None = None,
) -> dict:
    from app.adgroups import create_adgroup
    from app.ads import create_text_ad
    from app.keywords import create_keywords

    warnings: list[str] = []
    regions = group_regions(group)
    adgroup = create_adgroup(
        user_id,
        campaign_row_id=campaign_row_id,
        name=str(group.get("name") or f"Группа {n}").strip()[:255] or f"Группа {n}",
        region_ids=regions,
    )
    out: dict = {"adgroup": adgroup, "keywords": 0, "ad": None}
    phrases = _phrases(group.get("keywords"))[:200]
    for part in direct_api.chunks(phrases, 100):
        try:
            res = create_keywords(
                user_id,
                adgroup_row_id=adgroup["id"],
                phrases=part,
                bid_rub=group.get("bid_rub") if manual else None,
            )
            out["keywords"] += int(res.get("created") or 0)
            if res.get("errors"):
                reason = f": {res['message']}" if res.get("message") else ""
                warnings.append(f"Не добавлено фраз: {res['errors']}{reason}")
        except YandexError as exc:
            warnings.append(f"Фразы не добавлены: {exc.message or exc.code}")
    if audiences_list and audiences_ctx is not None:
        res = audiences.attach(
            token,
            client_login,
            int(adgroup["adgroup_id"]),
            audiences_list,
            audiences_ctx,
            bid_rub=group.get("bid_rub") if manual else None,
        )
        out["audiences"] = res["attached"]
        warnings.extend(res["warnings"])
        if not out["keywords"] and not res["attached"]:
            warnings.append(f"Группа «{adgroup['name']}» осталась без фраз и аудиторий — показов не будет, пока их не добавить")
    ad = dict(group.get("ad") or {})
    template = links.campaign_template(user_id, campaign_row_id)
    if not ad.get("href") and template:
        ad["href"] = links.template_href(template)
    # Комбинаторное объявление приходит списками titles/texts, мастер кампании — одним title/text.
    if (ad.get("title") or ad.get("titles")) and (ad.get("text") or ad.get("texts")) and ad.get("href"):
        fields = dict(
            adgroup_row_id=adgroup["id"],
            title=ad.get("title") or "",
            title2=ad.get("title2") or "",
            text=ad.get("text") or "",
            href=ad["href"],
            titles=[str(t) for t in ad.get("titles") or []] or None,
            texts=[str(t) for t in ad.get("texts") or []] or None,
        )
        extras = ad.get("extras") or None
        try:
            out["ad"] = create_text_ad(user_id, **fields, extras=extras)
        except YandexError as exc:
            if not extras:
                warnings.append(f"Объявление не создано: {exc.message or exc.code}")
            else:
                # Расширения не должны стоить объявления: создаём без них и говорим, что не так.
                warnings.append(f"Быстрые ссылки, уточнения или картинки не добавлены: {exc.message or exc.code}")
                try:
                    out["ad"] = create_text_ad(user_id, **fields)
                except YandexError as exc2:
                    warnings.append(f"Объявление не создано: {exc2.message or exc2.code}")
        if out["ad"] and fields["title2"] and out["ad"]["type"] == "RESPONSIVE_AD":
            warnings.append("Второго заголовка в комбинаторном объявлении нет — добавьте его отдельным заголовком")
    out["warnings"] = warnings
    return out


def create_text_campaign(
    user_id: int,
    *,
    account_id: int,
    name: str,
    daily_budget_rub: float,
    start_date: str | None = None,
) -> dict:
    """Простая поисковая кампания с ручными ставками (старый быстрый сценарий)."""
    if daily_budget_rub is None or float(daily_budget_rub) <= 0:
        raise YandexError("budget")
    return create_campaign(
        user_id,
        account_id=account_id,
        spec={
            "type": "TEXT_CAMPAIGN",
            "name": name,
            "start_date": start_date,
            "daily_budget_rub": daily_budget_rub,
            "strategy": {"search": "HIGHEST_POSITION", "network": "SERVING_OFF"},
        },
    )


# --- Настройки ---------------------------------------------------------------------------------

_SETTINGS_FIELDS = [
    "Id",
    "Name",
    "Type",
    "State",
    "Status",
    "StartDate",
    "EndDate",
    "DailyBudget",
    "NegativeKeywords",
    "ExcludedSites",
    "TimeTargeting",
    "TimeZone",
    "ClientInfo",
]
_BLOCK_FIELDS = [
    "BiddingStrategy",
    "Settings",
    "CounterIds",
    "PriorityGoals",
    "AttributionModel",
    "TrackingParams",
    "NegativeKeywordSharedSetIds",
]


def _supported(row: dict) -> str:
    ctype = str(row.get("campaign_type") or "")
    if ctype not in _TYPE_BLOCK:
        raise YandexError("unsupported", "Настройки этого типа кампаний пока меняются только в интерфейсе Директа")
    return ctype


def _fetch_campaign(token, client_login: str, campaign_id: int, ctype: str) -> dict:
    block = _TYPE_BLOCK[ctype]
    result = _call_campaigns(
        token,
        client_login,
        "get",
        {
            "SelectionCriteria": {"Ids": [int(campaign_id)]},
            "FieldNames": _SETTINGS_FIELDS,
            f"{block}FieldNames": _BLOCK_FIELDS,
        },
    )
    items = result.get("Campaigns") or []
    if not items:
        raise YandexError("not-found", "Кампания не найдена в Директе")
    return items[0]


def _settings_out(row: dict, item: dict, ctype: str) -> dict:
    block = item.get(_TYPE_BLOCK[ctype]) or {}
    strategy = strategy_from_api(block.get("BiddingStrategy"))
    options = {
        str(s.get("Option")): s.get("Value") == "YES"
        for s in block.get("Settings") or []
        if s.get("Option") in CAMPAIGN_SETTINGS
    }
    tt = item.get("TimeTargeting") or {}
    return {
        "id": row["id"],
        "campaign_id": int(item.get("Id") or row["campaign_id"]),
        "account_id": row["account_id"],
        "client_login": row["client_login"],
        "type": ctype,
        "name": item.get("Name") or row["name"],
        "state": item.get("State") or row.get("state"),
        "status": item.get("Status") or row.get("status"),
        "start_date": item.get("StartDate"),
        "end_date": item.get("EndDate"),
        "time_zone": item.get("TimeZone"),
        "daily_budget_rub": _rub((item.get("DailyBudget") or {}).get("Amount")),
        "strategy": strategy,
        "strategy_label": strategy_label(strategy),
        "negative_keywords": _phrases(((item.get("NegativeKeywords") or {}).get("Items")) or []),
        "excluded_sites": list(((item.get("ExcludedSites") or {}).get("Items")) or []),
        "schedule": _grid_from_api(tt),
        "consider_working_weekends": tt.get("ConsiderWorkingWeekends", "YES") == "YES",
        "counter_ids": _counter_list(((block.get("CounterIds") or {}).get("Items")) or []),
        "priority_goals": [
            {"goal_id": int(g["GoalId"]), "value_rub": _rub(g.get("Value"))}
            for g in ((block.get("PriorityGoals") or {}).get("Items")) or []
            if g.get("GoalId")
        ],
        "attribution_model": block.get("AttributionModel") or "",
        "settings": options,
        "tracking_params": block.get("TrackingParams") or "",
        "client_info": item.get("ClientInfo") or "",
    }


def get_campaign_settings(user_id: int, campaign_row_id: int) -> dict:
    row = _campaign_full(user_id, campaign_row_id)
    ctype = _supported(row)
    token = get_connection_access_token(row["connection_id"], user_id)
    item = _fetch_campaign(token, row["client_login"], row["campaign_id"], ctype)
    return _settings_out(row, item, ctype)


def update_campaign_settings(user_id: int, campaign_row_id: int, changes: dict) -> dict:
    """
    Меняет только переданные поля: name, start_date, end_date ("" — снять), daily_budget_rub
    (0 — снять), strategy, negative_keywords, excluded_sites, schedule, consider_working_weekends,
    counter_ids, priority_goals, attribution_model, settings{}, tracking_params, client_info.
    """
    row = _campaign_full(user_id, campaign_row_id)
    ctype = _supported(row)
    block_name = _TYPE_BLOCK[ctype]
    patch: dict = {"Id": int(row["campaign_id"])}
    block: dict = {}
    local: dict = {}
    changed: list[str] = []

    if "name" in changes:
        patch["Name"] = local["name"] = _name(changes["name"])
        changed.append("название")
    if "start_date" in changes:
        start = _date(changes["start_date"], "дата начала")
        if start:
            patch["StartDate"] = start.isoformat()
            local["start_date"] = start.isoformat()
            changed.append("дата начала")
    if "end_date" in changes:
        end = _date(changes["end_date"], "дата окончания")
        patch["EndDate"] = end.isoformat() if end else None
        changed.append("дата окончания")
    manual = None
    weekly_manual = False
    if "strategy" in changes and changes["strategy"]:
        bidding, manual = build_bidding_strategy(changes["strategy"], ctype)
        block["BiddingStrategy"] = bidding
        flat = strategy_from_api(bidding)
        local["strategy"] = flat["search"] if flat["search"] != "SERVING_OFF" else flat["network"]
        changed.append("стратегия")
        weekly_manual = bool(manual_weekly_limit(bidding))
        if not manual or weekly_manual:
            # У автостратегий и у ручных ставок с недельным бюджетом дневного нет — Директ откажет, если он останется.
            patch["DailyBudget"] = None
            local["daily_budget_kopecks"] = None
    if "daily_budget_rub" in changes:
        daily = changes["daily_budget_rub"]
        if daily in (None, "", 0):
            patch["DailyBudget"] = None
            local["daily_budget_kopecks"] = None
        else:
            if manual is False:
                raise YandexError("budget", "Дневной бюджет — только для ручных ставок")
            if weekly_manual:
                raise YandexError("budget", "Задан недельный бюджет ручных ставок — дневной не нужен")
            if float(daily) <= 0:
                raise YandexError("budget")
            patch["DailyBudget"] = {"Amount": _micros(daily), "Mode": "STANDARD"}
            local["daily_budget_kopecks"] = int(round(float(daily) * 100))
        changed.append("дневной бюджет")
    if "negative_keywords" in changes:
        negatives = _negatives(changes["negative_keywords"])
        patch["NegativeKeywords"] = {"Items": negatives} if negatives else None
        local["negative_keywords"] = negatives
        changed.append("минус-фразы")
    if "excluded_sites" in changes:
        sites = _sites(changes["excluded_sites"])
        patch["ExcludedSites"] = {"Items": sites} if sites else None
        changed.append("запрещённые площадки")
    if "schedule" in changes:
        grid = schedule_grid(changes["schedule"])
        weekends = changes.get("consider_working_weekends", True) is not False
        patch["TimeTargeting"] = _time_targeting(grid or [[100] * 24 for _ in range(7)], weekends)
        changed.append("расписание")
    if "counter_ids" in changes:
        counters = _counter_list(changes["counter_ids"])
        if not counters:
            raise YandexError("counter", "Нужен хотя бы один счётчик Метрики")
        block["CounterIds"] = {"Items": counters}
        local["counter_ids"] = counters
        changed.append("счётчики")
    if "priority_goals" in changes:
        goals = _priority_goals(changes["priority_goals"])
        block["PriorityGoals"] = {"Items": [{**g, "Operation": "SET"} for g in goals]} if goals else None
        changed.append("ключевые цели")
    if "attribution_model" in changes:
        model = attribution_for_api(changes["attribution_model"])
        if not model:
            raise YandexError("attribution", "Неизвестная модель атрибуции")
        block["AttributionModel"] = model
        changed.append("атрибуция")
    if "settings" in changes:
        items = _settings_items(changes["settings"], defaults=False)
        if items:
            block["Settings"] = items
            changed.append("опции")
    if "tracking_params" in changes:
        tracking = str(changes["tracking_params"] or "").strip().lstrip("?")
        block["TrackingParams"] = tracking[:1024] if tracking else None
        local["tracking_params"] = tracking[:1024]
        changed.append("параметры ссылок")
    if "client_info" in changes:
        patch["ClientInfo"] = str(changes["client_info"] or "").strip()[:255] or None
        changed.append("информация о клиенте")
    if block:
        patch[block_name] = block
    if len(patch) == 1:
        raise YandexError("empty", "Нет изменений")

    token = get_connection_access_token(row["connection_id"], user_id)
    previous = _previous_settings(token, row, ctype, changes)
    result = _call_campaigns(token, row["client_login"], "update", {"Campaigns": [patch]})
    errors = direct_api.item_errors(result, "UpdateResults")
    if errors:
        raise YandexError("direct", errors[0][1])
    warnings = [text for _i, text in direct_api.item_warnings(result, "UpdateResults")]
    if "BiddingStrategy" in block:
        # Стратегию — как её вернёт Директ, с его значениями по умолчанию: иначе синк примет её за чужую правку.
        try:
            item = _fetch_campaign(token, row["client_login"], row["campaign_id"], ctype)
            fresh = (item.get(block_name) or {}).get("BiddingStrategy")
            if fresh:
                local["bidding_strategy"] = Jsonb(fresh)
        except Exception:
            log.warning("strategy refresh failed for campaign %s", campaign_row_id, exc_info=True)
    _update_local(campaign_row_id, local)
    out = {"id": campaign_row_id, "changed": changed, "warnings": warnings, "status": "ok"}
    log_action(
        user_id,
        "settings",
        {"campaign_row_id": campaign_row_id, "changes": changes},
        out,
        "ok",
        title=f"Настройки «{row['name']}»: {', '.join(changed)}",
        undo={
            "label": "Вернуть прежние настройки",
            "steps": [{"op": "campaign_settings", "args": {"campaign_row_id": campaign_row_id, "changes": previous}}]
            if previous
            else [],
        },
    )
    return out


def _previous_settings(token, row: dict, ctype: str, changes: dict) -> dict:
    """Прежние значения изменяемых полей — для отката. Пусто, если прочитать не удалось."""
    try:
        before = _settings_out(row, _fetch_campaign(token, row["client_login"], row["campaign_id"], ctype), ctype)
    except Exception:
        log.warning("settings snapshot failed for campaign %s", row["id"], exc_info=True)
        return {}
    previous: dict = {}
    for key in changes:
        if key == "start_date":
            # Дату начала в прошлом Директ не примет — её не возвращаем.
            if before.get("start_date") and before["start_date"] >= today_msk().isoformat():
                previous["start_date"] = before["start_date"]
        elif key == "end_date":
            previous["end_date"] = before.get("end_date") or ""
        elif key == "daily_budget_rub":
            previous["daily_budget_rub"] = before.get("daily_budget_rub") or 0
        elif key == "strategy":
            previous["strategy"] = before["strategy"]
            if before.get("daily_budget_rub"):
                previous["daily_budget_rub"] = before["daily_budget_rub"]
        elif key == "schedule":
            previous["schedule"] = before.get("schedule")
            previous["consider_working_weekends"] = before.get("consider_working_weekends", True)
        elif key == "settings":
            wanted = changes.get("settings") or {}
            old = {k: before["settings"][k] for k in wanted if k in before["settings"]}
            if old:
                previous["settings"] = old
        elif key == "counter_ids":
            if before.get("counter_ids"):
                previous["counter_ids"] = before["counter_ids"]
        elif key == "attribution_model":
            if before.get("attribution_model"):
                previous["attribution_model"] = before["attribution_model"]
        elif key in ("name", "negative_keywords", "excluded_sites", "priority_goals", "tracking_params", "client_info"):
            previous[key] = before.get(key)
    return previous


def _update_local(campaign_row_id: int, local: dict) -> None:
    if not local:
        return
    sets, params = [], []
    for column, value in local.items():
        if column == "negative_keywords":
            value = json.dumps(value, ensure_ascii=False)
        elif column == "counter_ids":
            value = json.dumps(value)
        sets.append(f"{column} = %s")
        params.append(value)
    params.append(campaign_row_id)
    with pool.connection() as conn:
        conn.execute(f"UPDATE direct_campaigns SET {', '.join(sets)}, synced_at = NOW() WHERE id = %s", params)


def update_campaign(
    user_id: int,
    campaign_row_id: int,
    *,
    name: str | None = None,
    daily_budget_rub: float | None = None,
    negative_keywords: list[str] | str | None = None,
) -> dict:
    """Быстрая правка названия, дневного бюджета и минус-фраз (работает для любых типов)."""
    rows = get_campaign_rows(user_id, [campaign_row_id])
    if not rows:
        raise YandexError("not-found")
    row = rows[0]
    patch: dict = {"Id": int(row["campaign_id"])}
    local: dict = {}
    if name is not None:
        patch["Name"] = local["name"] = _name(name)
    if daily_budget_rub is not None:
        if float(daily_budget_rub) <= 0:
            raise YandexError("budget")
        patch["DailyBudget"] = {"Amount": _micros(daily_budget_rub), "Mode": "STANDARD"}
        local["daily_budget_kopecks"] = int(round(float(daily_budget_rub) * 100))
    negatives = None
    if negative_keywords is not None:
        negatives = _negatives(negative_keywords)
        # Пустой список Директ принимает только как null.
        patch["NegativeKeywords"] = {"Items": negatives} if negatives else None
        local["negative_keywords"] = negatives
    if len(patch) == 1:
        raise YandexError("empty")

    token = get_connection_access_token(row["connection_id"], user_id)
    before_negatives = None
    if negatives is not None:
        from app.negative_lists import fetch_campaign_negatives

        before_negatives = fetch_campaign_negatives(token, row["client_login"], [int(row["campaign_id"])]).get(
            int(row["campaign_id"])
        )
    result = _call_campaigns(token, row["client_login"], "update", {"Campaigns": [patch]})
    errors = direct_api.item_errors(result, "UpdateResults")
    if errors:
        raise YandexError("direct", errors[0][1])
    _update_local(campaign_row_id, local)
    out = {
        "id": campaign_row_id,
        "name": local.get("name"),
        "daily_budget_kopecks": local.get("daily_budget_kopecks"),
        "negative_keywords": negatives,
        "status": "ok",
    }
    steps: list[dict] = []
    if name is not None and row["name"] != local["name"]:
        steps.append({"op": "campaign_update", "args": {"campaign_row_id": campaign_row_id, "name": row["name"]}})
    if daily_budget_rub is not None:
        steps.append({"op": "campaign_budgets", "args": {"budgets": {str(campaign_row_id): row.get("daily_budget_kopecks")}}})
    if before_negatives is not None:
        from app.negative_lists import phrase_key

        old_keys = {phrase_key(p) for p in before_negatives}
        new_keys = {phrase_key(p) for p in negatives or []}
        added = [p for p in negatives or [] if phrase_key(p) not in old_keys]
        removed = [p for p in before_negatives if phrase_key(p) not in new_keys]
        if added or removed:
            steps.append({"op": "negatives", "args": {"campaigns": {str(campaign_row_id): {"add": removed, "remove": added}}}})
    log_action(
        user_id,
        "update",
        {
            "campaign_row_id": campaign_row_id,
            "name": local.get("name"),
            "daily_budget_rub": daily_budget_rub,
            "negative_count": len(negatives) if negatives is not None else None,
        },
        out,
        "ok",
        title=f"Изменение кампании «{row['name']}»",
        undo={"label": "Вернуть как было", "steps": steps},
    )
    return out


def set_campaign_budgets(user_id: int, budgets: dict) -> dict:
    """Дневные бюджеты кампаний как есть: {row_id: копейки | None (снять)}. Для отката."""
    wanted = {int(k): (int(v) if v else None) for k, v in budgets.items()}
    rows = get_campaign_rows(user_id, list(wanted))
    grouped: dict[tuple[int, str], list[dict]] = defaultdict(list)
    for row in rows:
        grouped[(row["connection_id"], row["client_login"])].append(row)
    applied, errors, done = 0, [], set()
    for (connection_id, client_login), group in grouped.items():
        try:
            token = get_connection_access_token(connection_id, user_id)
            for chunk in direct_api.chunks(group, UPDATE_BATCH):
                body = [
                    {
                        "Id": int(r["campaign_id"]),
                        "DailyBudget": {"Amount": wanted[r["id"]] * 10_000, "Mode": "STANDARD"} if wanted[r["id"]] else None,
                    }
                    for r in chunk
                ]
                result = _call_campaigns(token, client_login, "update", {"Campaigns": body})
                item_errs = dict(direct_api.item_errors(result, "UpdateResults"))
                for index, r in enumerate(chunk):
                    if index in item_errs:
                        errors.append({"campaign_row_id": r["id"], "message": item_errs[index]})
                        continue
                    with pool.connection() as conn:
                        conn.execute(
                            "UPDATE direct_campaigns SET daily_budget_kopecks = %s, synced_at = NOW() WHERE id = %s",
                            (wanted[r["id"]], r["id"]),
                        )
                    done.add(r["id"])
                    applied += 1
        except YandexError as exc:
            errors.extend({"campaign_row_id": r["id"], "message": exc.message or exc.code} for r in group if r["id"] not in done)
    missing = set(wanted) - {r["id"] for r in rows}
    errors.extend({"campaign_row_id": i, "message": "кампания не найдена"} for i in missing)
    return {"applied": applied, "errors": errors}


# --- Массовые действия -------------------------------------------------------------------------

_SELECT_METHODS = {
    "pause": ("suspend", "SuspendResults", "SUSPENDED"),
    "resume": ("resume", "ResumeResults", "ON"),
    "archive": ("archive", "ArchiveResults", "ARCHIVED"),
    "unarchive": ("unarchive", "UnarchiveResults", "SUSPENDED"),
    "delete": ("delete", "DeleteResults", None),
}


def _new_budget(row: dict, daily_budget_rub, budget_change_pct) -> int:
    """Новый дневной бюджет в копейках: абсолютный или изменение текущего на N %."""
    if daily_budget_rub is not None:
        return int(round(float(daily_budget_rub) * 100))
    current = row.get("daily_budget_kopecks")
    if not current:
        raise YandexError("budget", "У кампании нет дневного бюджета — задайте сумму")
    return int(round(int(current) * (1 + float(budget_change_pct) / 100)))


def bulk_campaign_action(
    user_id: int,
    *,
    campaign_ids: list[int],
    action: str,
    daily_budget_rub: float | None = None,
    budget_change_pct: float | None = None,
    workspace_id: int | None = None,
) -> dict:
    """action: pause | resume | set_budget | archive | unarchive | delete. campaign_ids — id строк."""
    if action not in BULK_ACTIONS:
        raise YandexError("action")
    if not campaign_ids:
        raise YandexError("empty")
    if len(campaign_ids) > BULK_LIMIT:
        raise YandexError("limit")
    if action == "set_budget":
        if daily_budget_rub is None and budget_change_pct is None:
            raise YandexError("budget")
        if daily_budget_rub is not None and float(daily_budget_rub) <= 0:
            raise YandexError("budget")

    rows = get_campaign_rows(user_id, campaign_ids)
    if len(rows) != len(set(campaign_ids)):
        raise YandexError("not-found")
    if workspace_id is None:
        workspace_id = _workspace_for(user_id, {"campaign_ids": campaign_ids})

    grouped: dict[tuple[int, str], list[dict]] = defaultdict(list)
    for row in rows:
        grouped[(row["connection_id"], row["client_login"])].append(row)

    applied = 0
    errors: list[dict] = []
    details: list[dict] = []
    done: list[dict] = []  # строки до изменения — для отката

    def fail(row: dict, login: str, code: str, message: str = "") -> None:
        errors.append(
            {"campaign_row_id": row["id"], "name": row["name"], "client_login": login, "error": code, "message": message}
        )

    for (connection_id, client_login), group in grouped.items():
        done_before = applied
        try:
            token = get_connection_access_token(connection_id, user_id)
            if action == "set_budget":
                planned = []
                for r in group:
                    try:
                        planned.append((r, _new_budget(r, daily_budget_rub, budget_change_pct)))
                    except YandexError as exc:
                        fail(r, client_login, exc.code, exc.message or "")
                for chunk in direct_api.chunks(planned, UPDATE_BATCH):
                    body = [
                        {"Id": int(r["campaign_id"]), "DailyBudget": {"Amount": kopecks * 10_000, "Mode": "STANDARD"}}
                        for r, kopecks in chunk
                    ]
                    result = _call_campaigns(token, client_login, "update", {"Campaigns": body})
                    item_errs = dict(direct_api.item_errors(result, "UpdateResults"))
                    for index, (r, kopecks) in enumerate(chunk):
                        if index in item_errs:
                            fail(r, client_login, "direct", item_errs[index])
                        else:
                            update_campaign_local_state(r["id"], daily_budget_kopecks=kopecks)
                            done.append(r)
                            applied += 1
            else:
                method, key, state = _SELECT_METHODS[action]
                for chunk in direct_api.chunks(group, 1000):
                    ids = [int(r["campaign_id"]) for r in chunk]
                    result = _call_campaigns(token, client_login, method, {"SelectionCriteria": {"Ids": ids}})
                    item_errs = dict(direct_api.item_errors(result, key))
                    for index, r in enumerate(chunk):
                        if index in item_errs:
                            fail(r, client_login, "direct", item_errs[index])
                        elif action == "delete":
                            remove_campaign_local(r["id"])
                            applied += 1
                        else:
                            update_campaign_local_state(r["id"], state=state)
                            done.append(r)
                            applied += 1
        except YandexError as exc:
            for r in group:
                if not any(e["campaign_row_id"] == r["id"] for e in errors):
                    fail(r, client_login, exc.code, exc.message or "")
        except Exception:
            log.exception("bulk action %s", action)
            for r in group:
                if not any(e["campaign_row_id"] == r["id"] for e in errors):
                    fail(r, client_login, "direct")
        count = applied - done_before
        details.append({"client_login": client_login, "count": count, "ok": count == len(group)})

    status = "ok" if not errors else ("partial" if applied else "error")
    result = {"applied": applied, "errors": errors, "details": details, "status": status}
    names = ", ".join(f"«{r['name']}»" for r in rows[:3]) + (f" и ещё {len(rows) - 3}" if len(rows) > 3 else "")
    title = f"{ACTION_TITLES[action]}: {names}"
    if action == "set_budget":
        what = f"{daily_budget_rub:g} ₽" if daily_budget_rub is not None else f"{budget_change_pct:+g} %"
        title = f"Дневной бюджет {what}: {names}"
    log_action(
        user_id,
        action,
        {
            "campaign_ids": campaign_ids,
            "daily_budget_rub": daily_budget_rub,
            "budget_change_pct": budget_change_pct,
        },
        result,
        status,
        workspace_id=workspace_id,
        title=title,
        undo=_bulk_undo(action, done),
    )
    if status == "error":
        first = errors[0] if errors else {"error": "direct", "message": ""}
        raise YandexError(first["error"], first.get("message") or None)
    return result


def _bulk_undo(action: str, done: list[dict]) -> dict | None:
    """Обратное массовое действие только для тех кампаний, что реально изменились."""

    def step(ids: list[int], what: str) -> list[dict]:
        return [{"op": "campaigns_action", "args": {"campaign_ids": ids, "action": what}}] if ids else []

    every = [r["id"] for r in done]
    was_on = [r["id"] for r in done if r.get("state") == "ON"]
    if action == "set_budget":
        budgets = {str(r["id"]): r.get("daily_budget_kopecks") for r in done}
        return {"label": "Вернуть прежние бюджеты", "steps": [{"op": "campaign_budgets", "args": {"budgets": budgets}}]}
    if action == "pause":
        return {"label": "Запустить снова", "steps": step(was_on, "resume")}
    if action == "resume":
        return {"label": "Остановить снова", "steps": step([r["id"] for r in done if r.get("state") == "SUSPENDED"], "pause")}
    if action == "archive":
        return {"label": "Вернуть из архива", "steps": step(every, "unarchive") + step(was_on, "resume")}
    if action == "unarchive":
        return {"label": "Вернуть в архив", "steps": step(every, "archive")}
    return None  # удаление не откатывается


# --- Модерация ---------------------------------------------------------------------------------


def _mark_sent_to_moderation(user_id: int, campaign: dict, ad_ids: list[int]) -> list[int]:
    """Отправленные объявления (и кампания, если ещё не принята) — «на модерации» до следующего чтения
    из Директа: итог модерации берём только из него, а не из старого или пустого статуса строки.
    synced_at не трогаем. → id строк объявлений."""
    if not ad_ids:
        return []
    with pool.connection() as conn:
        rows = conn.execute(
            """
            UPDATE direct_ads SET status = 'MODERATION'
            WHERE user_id = %s AND account_id = %s AND ad_id = ANY(%s)
            RETURNING id
            """,
            (user_id, campaign["account_id"], ad_ids),
        ).fetchall()
        conn.execute(
            "UPDATE direct_campaigns SET status = 'MODERATION' WHERE id = %s AND user_id = %s AND status <> 'ACCEPTED'",
            (campaign["id"], user_id),
        )
    return sorted(int(r["id"]) for r in rows)


def moderate_campaign(user_id: int, campaign_row_id: int) -> dict:
    """Отправляет на модерацию все объявления-черновики кампании."""
    row = _campaign_full(user_id, campaign_row_id)
    token = get_connection_access_token(row["connection_id"], user_id)
    drafts = _get_all(
        token,
        row["client_login"],
        "ads",
        {"SelectionCriteria": {"CampaignIds": [int(row["campaign_id"])], "Statuses": ["DRAFT"]}, "FieldNames": ["Id"]},
        "Ads",
    )
    ids = [int(a["Id"]) for a in drafts if a.get("Id")]
    sent = 0
    errors: list[str] = []
    sent_ids: list[int] = []
    for chunk in direct_api.chunks(ids, 10_000):
        result = direct_api.call(token, row["client_login"], "ads", "moderate", {"SelectionCriteria": {"Ids": chunk}})
        item_errs = direct_api.item_errors(result, "ModerateResults")
        sent += len(chunk) - len(item_errs)
        errors.extend(text for _i, text in item_errs)
        failed = {i for i, _text in item_errs}
        sent_ids.extend(ad_id for i, ad_id in enumerate(chunk) if i not in failed)
    try:
        ad_rows = _mark_sent_to_moderation(user_id, row, sent_ids)
    except Exception:  # отправка в Директ уже прошла — запись в журнал важнее отметки
        log.warning("moderation mark failed for campaign %s", campaign_row_id, exc_info=True)
        ad_rows = []
    status = "ok" if not errors else ("partial" if sent else "error")
    out = {"drafts": len(ids), "sent": sent, "errors": errors[:20], "status": status}
    log_action(
        user_id,
        "moderate",
        {"campaign_row_id": campaign_row_id},
        out,
        status,
        title=f"На модерацию: «{row['name']}» — {sent} объявл.",
        # Какие объявления ушли — по ним срочное ждёт итог модерации (urgent.moderation_outcome).
        targets=[f"campaign:{campaign_row_id}", *(f"ad:{i}" for i in ad_rows)],
    )
    if status == "error":
        raise YandexError("direct", errors[0])
    return out


# --- Копия кампании ----------------------------------------------------------------------------

# Опции, которые можно передать в add; остальные Директ отдаёт только на чтение.
_COPYABLE_OPTIONS = {
    "ADD_METRICA_TAG",
    "ADD_TO_FAVORITES",
    "ENABLE_COMPANY_INFO",
    "ENABLE_SITE_MONITORING",
    "EXCLUDE_PAUSED_COMPETING_ADS",
    "ENABLE_EXTENDED_AD_TITLE",
    "CAMPAIGN_EXACT_PHRASE_MATCHING_ENABLED",
    "ENABLE_CURRENT_AREA_TARGETING",
    "ENABLE_REGULAR_AREA_TARGETING",
}
_GROUP_TYPES = {"TEXT_AD_GROUP", "UNIFIED_AD_GROUP"}


def _strategy_for_add(strategy: dict | None) -> dict:
    """campaigns.get отдаёт поля, которые campaigns.add не принимает.

    BudgetType в ответе get говорит, недельный бюджет или бюджет периода.
    В add этого поля нет: тип задаётся тем, какое поле передано — WeeklySpendLimit
    или CustomPeriodBudget, но не оба. ExplorationBudget с признаком «не свой»
    add отклоняет: бюджет по умолчанию Директ проставит сам.
    """
    out = _clean(strategy or {})
    for side in ("Search", "Network"):
        part = out.get(side)
        if not isinstance(part, dict):
            continue
        for block in part.values():
            if not isinstance(block, dict):
                continue
            kind = block.pop("BudgetType", None)
            if kind == "WEEKLY_BUDGET":
                block.pop("CustomPeriodBudget", None)
            elif kind == "CUSTOM_PERIOD_BUDGET":
                block.pop("WeeklySpendLimit", None)
            period = block.get("CustomPeriodBudget")
            if isinstance(period, dict):
                block["CustomPeriodBudget"] = _period_from_today(period)
            explore = block.get("ExplorationBudget")
            if isinstance(explore, dict) and explore.get("IsMinimumExplorationBudgetCustom") != "YES":
                block.pop("ExplorationBudget", None)
    return _clean(out)


def _period_from_today(period: dict) -> dict:
    """Период бюджета из get часто уже начался. add не принимает StartDate раньше сегодня по Москве.

    Длину периода сохраняем: копия получает такой же срок, но с сегодняшнего дня.
    """
    today = today_msk()
    start = _date(period.get("StartDate"), "начало периода бюджета")
    if start is None or start >= today:
        return period
    shifted = dict(period)
    shifted["StartDate"] = today.isoformat()
    end = _date(period.get("EndDate"), "конец периода бюджета")
    if end is not None:
        shifted["EndDate"] = (today + timedelta(days=max(0, (end - start).days))).isoformat()
    return shifted


# Стратегии с долей рекламных расходов: только у них ценность ключевой цели может браться из Метрики.
_CRR_STRATEGIES = {"AVERAGE_CRR", "PAY_FOR_CONVERSION_CRR"}


def _goals_for_add(raw, strategy: dict) -> list[dict]:
    """Ключевые цели из campaigns.get — все: без них стратегия по целям не создаётся.

    Признак «ценность из Метрики» add требует у стратегий с долей расходов, а у остальных YES отклоняет.
    """
    crr = any((strategy.get(s) or {}).get("BiddingStrategyType") in _CRR_STRATEGIES for s in ("Search", "Network"))
    out = []
    for item in ((raw or {}).get("Items")) or []:
        try:
            goal = {"GoalId": int(item["GoalId"]), "Value": int(item.get("Value") or 0)}
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if goal["GoalId"] <= 0:
            continue
        if crr:
            goal["IsMetrikaSourceOfValue"] = "YES" if item.get("IsMetrikaSourceOfValue") == "YES" else "NO"
        out.append(goal)
    return out


def _copy_body(
    item: dict, ctype: str, *, name: str, counter_id: int | None, same_account: bool = False
) -> tuple[dict, bool]:
    block_name = _TYPE_BLOCK[ctype]
    src = item.get(block_name) or {}
    strategy = _strategy_for_add(src.get("BiddingStrategy"))
    flat = strategy_from_api(strategy)
    today = today_msk()
    start = max(_date(item.get("StartDate"), "дата начала") or today, today)
    body: dict = {"Name": name, "StartDate": start.isoformat(), "TimeZone": item.get("TimeZone") or "Europe/Moscow"}
    end = _date(item.get("EndDate"), "дата окончания")
    if end and end >= start:
        body["EndDate"] = end.isoformat()
    daily = (item.get("DailyBudget") or {}).get("Amount")
    # Недельный бюджет ручных ставок ЕПК и дневной вместе Директ не принимает.
    if daily and flat["manual"] and not manual_weekly_limit(strategy):
        body["DailyBudget"] = {"Amount": int(daily), "Mode": (item.get("DailyBudget") or {}).get("Mode") or "STANDARD"}
    for key in ("NegativeKeywords", "ExcludedSites"):
        items = ((item.get(key) or {}).get("Items")) or []
        if items:
            body[key] = {"Items": items}
    tt = item.get("TimeTargeting") or {}
    if (tt.get("Schedule") or {}).get("Items"):
        body["TimeTargeting"] = _clean(
            {
                "Schedule": {"Items": tt["Schedule"]["Items"]},
                "ConsiderWorkingWeekends": tt.get("ConsiderWorkingWeekends") or "YES",
                "HolidaysSchedule": tt.get("HolidaysSchedule"),
            }
        )
    if item.get("ClientInfo"):
        body["ClientInfo"] = item["ClientInfo"]

    counters = _counter_list(((src.get("CounterIds") or {}).get("Items")) or [])
    if counter_id and counter_id not in counters:
        counters.insert(0, counter_id)
    block: dict = {
        "BiddingStrategy": strategy,
        "Settings": [
            {"Option": s["Option"], "Value": s["Value"]}
            for s in src.get("Settings") or []
            if s.get("Option") in _COPYABLE_OPTIONS and s.get("Value") in ("YES", "NO")
        ],
    }
    if counters:
        block["CounterIds"] = {"Items": counters}
    goals = _goals_for_add(src.get("PriorityGoals"), strategy)
    if goals:
        block["PriorityGoals"] = {"Items": goals}
    attribution = attribution_for_api(src.get("AttributionModel"))
    if attribution:
        block["AttributionModel"] = attribution
    if src.get("TrackingParams"):
        block["TrackingParams"] = src["TrackingParams"]
    shared = ((src.get("NegativeKeywordSharedSetIds") or {}).get("Items")) or []
    if same_account and shared:
        # Наборы минус-фраз — объекты кабинета: в своём кабинете подключаем те же.
        block["NegativeKeywordSharedSetIds"] = {"Items": shared}
    body[block_name] = block
    return body, flat["manual"]


def _add_copy(token, client_login: str, body: dict, block_name: str, warnings: list[str]) -> int:
    try:
        return _added_id(_call_campaigns(token, client_login, "add", {"Campaigns": [body]}))
    except YandexError as exc:
        block = body[block_name]
        log.warning(
            "копия кампании не создана: %s; %s",
            exc.message or exc.code,
            json.dumps(block, ensure_ascii=False, default=str)[:4000],
        )
        # Частая причина — опция или ключевые цели, недоступные в другом кабинете: пробуем проще.
        # Цели, на которых держится стратегия, не снимаем: без них Директ не примет и её саму.
        settings = [s for s in block.get("Settings") or [] if s["Option"] == "ADD_METRICA_TAG"]
        drop_goals = "PriorityGoals" in block and not uses_priority_goals(block.get("BiddingStrategy"))
        if len(settings) == len(block.get("Settings") or []) and not drop_goals:
            raise  # упрощать нечего — показываем ошибку Директа как есть
        warnings.append(f"Часть настроек не перенесена ({exc.message or exc.code})")
        block["Settings"] = settings
        if drop_goals:
            block.pop("PriorityGoals")
        return _added_id(_call_campaigns(token, client_login, "add", {"Campaigns": [body]}))


def _add_batches(
    token, client_login: str, service: str, key: str, objects: list[dict], *, version: str = "v5"
) -> tuple[list[int | None], list[str]]:
    """Добавляет пачками; возвращает новые id по порядку (None — не создан) и ошибки."""
    ids: list[int | None] = []
    errors: list[str] = []
    for chunk in direct_api.chunks(objects, ADD_BATCH):
        result = direct_api.call(token, client_login, service, "add", {key: chunk}, version=version)
        item_errs = dict(direct_api.item_errors(result, "AddResults"))
        for index, res in enumerate(result.get("AddResults") or []):
            if index in item_errs or not res.get("Id"):
                ids.append(None)
                if index in item_errs:
                    errors.append(item_errs[index])
            else:
                ids.append(int(res["Id"]))
        ids.extend([None] * (len(chunk) - len(result.get("AddResults") or [])))
    return ids, errors


def _sitelink_href(href: str, template: dict) -> str:
    """Адрес быстрой ссылки по шаблону проекта — только на сайте шаблона. Чужие адреса (ВКонтакте, Ozon,
    поддомены города) не трогаем: normalize_href заменил бы их корнем сайта."""
    from app.campaign_copy import site_host

    host = site_host(href)
    if host and host == site_host(template["host"]):
        return links.normalize_href(href, template)
    return href


def _copy_sitelinks(
    src_token,
    src_login,
    dst_token,
    dst_login,
    set_ids: set[int],
    warnings: list[str],
    *,
    transform=None,
    only_changed=False,
    failed: set[int] | None = None,
) -> dict[int, int]:
    """Наборы быстрых ссылок в кабинет копии. transform(set_id, index, link) — замены города и сайта и ссылка
    по шаблону проекта; only_changed — в своём кабинете пересоздаём только изменённые наборы; в failed —
    наборы, которые надо было создать, а Директ не принял (или их не удалось прочитать)."""
    if not set_ids:
        return {}
    sets: list[dict] = []
    try:
        sets = _get_all(
            src_token, src_login, "sitelinks", {"SelectionCriteria": {"Ids": sorted(set_ids)}, "FieldNames": ["Id", "Sitelinks"]}, "SitelinksSets"
        )
        payload = []
        for s in sets:
            links_ = [_clean({k: link.get(k) for k in ("Title", "Href", "Description")}) for link in s.get("Sitelinks") or []]
            payload.append({"Sitelinks": [transform(int(s["Id"]), i, dict(link)) for i, link in enumerate(links_)] if transform else links_})
            payload[-1]["_old"] = links_
        if only_changed:
            pairs = [(s, p) for s, p in zip(sets, payload) if p["Sitelinks"] != p["_old"]]
            sets, payload = [s for s, _p in pairs], [p for _s, p in pairs]
        for p in payload:
            p.pop("_old")
        if not payload:
            return {}
        new_ids, errors = _add_batches(dst_token, dst_login, "sitelinks", "SitelinksSets", payload)
        warnings.extend(f"Быстрые ссылки: {e}" for e in errors[:3])
        if failed is not None:
            failed.update(int(s["Id"]) for s, new in zip(sets, new_ids) if not new)
        return {int(s["Id"]): new for s, new in zip(sets, new_ids) if new}
    except YandexError as exc:
        warnings.append(f"Быстрые ссылки не скопированы: {exc.message or exc.code}")
        if failed is not None:
            failed.update({int(s["Id"]) for s in sets} or set_ids)
        return {}


def _copy_callouts(
    src_token,
    src_login,
    dst_token,
    dst_login,
    ext_ids: set[int],
    warnings: list[str],
    *,
    transform=None,
    only_changed=False,
    failed: set[int] | None = None,
) -> dict[int, int]:
    """Уточнения в кабинет копии; transform(ext_id, text) — замены; only_changed — только изменённые;
    в failed — те, что надо было создать, а Директ не принял (или их не удалось прочитать)."""
    if not ext_ids:
        return {}
    exts: list[dict] = []
    try:
        exts = _get_all(
            src_token,
            src_login,
            "adextensions",
            {"SelectionCriteria": {"Ids": sorted(ext_ids)}, "FieldNames": ["Id", "Type"], "CalloutFieldNames": ["CalloutText"]},
            "AdExtensions",
        )
        exts = [e for e in exts if (e.get("Callout") or {}).get("CalloutText")]
        texts = [
            transform(int(e["Id"]), e["Callout"]["CalloutText"]) if transform else e["Callout"]["CalloutText"] for e in exts
        ]
        if only_changed:
            pairs = [(e, t) for e, t in zip(exts, texts) if t != e["Callout"]["CalloutText"]]
            exts, texts = [e for e, _t in pairs], [t for _e, t in pairs]
        if not exts:
            return {}
        payload = [{"Callout": {"CalloutText": t}} for t in texts]
        new_ids, errors = _add_batches(dst_token, dst_login, "adextensions", "AdExtensions", payload)
        warnings.extend(f"Уточнения: {e}" for e in errors[:3])
        if failed is not None:
            failed.update(int(e["Id"]) for e, new in zip(exts, new_ids) if not new)
        return {int(e["Id"]): new for e, new in zip(exts, new_ids) if new}
    except YandexError as exc:
        warnings.append(f"Уточнения не скопированы: {exc.message or exc.code}")
        if failed is not None:
            failed.update({int(e["Id"]) for e in exts} or ext_ids)
        return {}


# Корректировки ставок: поля чтения и как элемент get превращается в элемент add.
_BID_MODIFIER_GET = {
    "FieldNames": ["Id", "CampaignId", "AdGroupId", "Level", "Type"],
    "MobileAdjustmentFieldNames": ["BidModifier", "OperatingSystemType"],
    "TabletAdjustmentFieldNames": ["BidModifier", "OperatingSystemType"],
    "DesktopAdjustmentFieldNames": ["BidModifier"],
    "DesktopOnlyAdjustmentFieldNames": ["BidModifier"],
    "DemographicsAdjustmentFieldNames": ["Gender", "Age", "BidModifier", "Enabled"],
    "RetargetingAdjustmentFieldNames": ["RetargetingConditionId", "BidModifier", "Accessible", "Enabled"],
    "RegionalAdjustmentFieldNames": ["RegionId", "BidModifier", "Enabled"],
    "VideoAdjustmentFieldNames": ["BidModifier"],
    "SmartAdAdjustmentFieldNames": ["BidModifier"],
    "SerpLayoutAdjustmentFieldNames": ["SerpLayout", "BidModifier", "Enabled"],
    "IncomeGradeAdjustmentFieldNames": ["Grade", "BidModifier", "Enabled"],
}
# Старые кабинеты могут не знать новых видов — тогда читаем основные.
_BID_MODIFIER_BASIC = {
    k: v
    for k, v in _BID_MODIFIER_GET.items()
    if k
    in (
        "FieldNames",
        "MobileAdjustmentFieldNames",
        "DesktopAdjustmentFieldNames",
        "DemographicsAdjustmentFieldNames",
        "RetargetingAdjustmentFieldNames",
        "RegionalAdjustmentFieldNames",
        "VideoAdjustmentFieldNames",
    )
}
_BID_SINGLE = {
    "MobileAdjustment": ("BidModifier", "OperatingSystemType"),
    "TabletAdjustment": ("BidModifier", "OperatingSystemType"),
    "DesktopAdjustment": ("BidModifier",),
    "DesktopOnlyAdjustment": ("BidModifier",),
    "VideoAdjustment": ("BidModifier",),
    "SmartAdAdjustment": ("BidModifier",),
}
_BID_MULTI = {
    "DemographicsAdjustment": ("DemographicsAdjustments", ("Gender", "Age", "BidModifier")),
    "RetargetingAdjustment": ("RetargetingAdjustments", ("RetargetingConditionId", "BidModifier")),
    "RegionalAdjustment": ("RegionalAdjustments", ("RegionId", "BidModifier")),
    "SerpLayoutAdjustment": ("SerpLayoutAdjustments", ("SerpLayout", "BidModifier")),
    "IncomeGradeAdjustment": ("IncomeGradeAdjustments", ("Grade", "BidModifier")),
}


def read_bid_modifiers(token, client_login: str, campaign_id: int, *, unified: bool = False) -> list[dict]:
    version = "v501" if unified else "v5"
    where = {"SelectionCriteria": {"CampaignIds": [int(campaign_id)], "Levels": ["CAMPAIGN", "AD_GROUP"]}}
    try:
        return _get_all(token, client_login, "bidmodifiers", {**where, **_BID_MODIFIER_GET}, "BidModifiers", version=version)
    except YandexError:
        return _get_all(token, client_login, "bidmodifiers", {**where, **_BID_MODIFIER_BASIC}, "BidModifiers", version=version)


def bid_modifiers_for_add(
    items: list[dict], campaign_id: int, group_map: dict[int, int], *, same: bool
) -> tuple[list[dict], int]:
    """Элементы bidmodifiers.add для копии (по одному виду на объект) и сколько корректировок пропущено.

    Выключенные корректировки не переносим; ретаргетинг — только в своём кабинете: условия живут в кабинете.
    """
    grouped: dict[tuple, dict] = {}
    skipped = 0
    for item in items:
        if item.get("AdGroupId"):
            new_group = group_map.get(int(item["AdGroupId"]))
            if not new_group:
                continue
            owner = ("AdGroupId", new_group)
        else:
            owner = ("CampaignId", int(campaign_id))
        for kind, keys in _BID_SINGLE.items():
            value = item.get(kind)
            if not value or value.get("BidModifier") is None:
                continue
            if value.get("Enabled") == "NO":
                skipped += 1
                continue
            grouped[(owner, kind)] = {owner[0]: owner[1], kind: _clean({k: value.get(k) for k in keys})}
        for kind, (plural, keys) in _BID_MULTI.items():
            value = item.get(kind)
            if not value or value.get("BidModifier") is None:
                continue
            foreign = kind == "RetargetingAdjustment" and (not same or value.get("Accessible") == "NO")
            if value.get("Enabled") == "NO" or foreign:
                skipped += 1
                continue
            entry = grouped.setdefault((owner, plural), {owner[0]: owner[1], plural: []})
            entry[plural].append(_clean({k: value.get(k) for k in keys}))
    return list(grouped.values()), skipped


def _copy_bid_modifiers(
    src_token, src_login, src_campaign_id, dst_token, dst_login, new_campaign_id, group_map, *, same, unified, warnings
) -> int:
    """Корректировки ставок оригинала (кампании и групп) — в копию. Сколько перенесено."""
    try:
        found = read_bid_modifiers(src_token, src_login, src_campaign_id, unified=unified)
    except YandexError as exc:
        warnings.append(f"Корректировки ставок не прочитаны ({exc.message or exc.code}) — проверьте их в копии")
        return 0
    payload, skipped = bid_modifiers_for_add(found, new_campaign_id, group_map, same=same)
    if skipped:
        warnings.append(f"Не перенесено корректировок ставок: {skipped} (выключенные или ретаргетинг другого кабинета)")
    done = 0
    errors: list[str] = []
    for chunk in direct_api.chunks(payload, 1000):
        try:
            result = direct_api.call(
                dst_token, dst_login, "bidmodifiers", "add", {"BidModifiers": chunk}, version="v501" if unified else "v5"
            )
        except YandexError as exc:
            errors.append(exc.message or exc.code)
            continue
        failed = dict(direct_api.item_errors(result, "AddResults"))
        errors.extend(failed.values())
        for index, entry in enumerate(chunk):
            if index not in failed:
                done += sum(len(v) if isinstance(v, list) else 1 for k, v in entry.items() if k not in ("CampaignId", "AdGroupId"))
    if errors:
        warnings.append(f"Часть корректировок ставок не перенесена: {errors[0]}")
    return done


def _keyword_list(raw) -> list[str]:
    items = raw.get("Items") if isinstance(raw, dict) else raw
    return [str(x) for x in items or [] if str(x or "").strip()]


def read_shared_sets(token, client_login: str, set_ids) -> list[dict]:
    """Наборы минус-фраз кабинета: [{Id, Name, NegativeKeywords: [...]}]."""
    if not set_ids:
        return []
    found = _get_all(
        token,
        client_login,
        "negativekeywordsharedsets",
        {"SelectionCriteria": {"Ids": sorted(int(i) for i in set_ids)}, "FieldNames": ["Id", "Name", "NegativeKeywords"]},
        "NegativeKeywordSharedSets",
    )
    return [{**s, "NegativeKeywords": _keyword_list(s.get("NegativeKeywords"))} for s in found if s.get("Id")]


def _copy_shared_sets(src_token, src_login, dst_token, dst_login, set_ids, warnings: list[str]) -> list[int]:
    """Наборы минус-фраз в другой кабинет: такой же набор там уже есть — подключаем его, нет — создаём."""
    try:
        found = read_shared_sets(src_token, src_login, set_ids)
    except YandexError as exc:
        warnings.append(f"Наборы минус-фраз не прочитаны ({exc.message or exc.code}) — подключите их к копии вручную")
        return []
    existing: dict[tuple, int] = {}
    try:
        for s in _get_all(
            dst_token,
            dst_login,
            "negativekeywordsharedsets",
            {"SelectionCriteria": {}, "FieldNames": ["Id", "Name", "NegativeKeywords"]},
            "NegativeKeywordSharedSets",
        ):
            if s.get("Id"):
                existing[(str(s.get("Name") or ""), frozenset(_keyword_list(s.get("NegativeKeywords"))))] = int(s["Id"])
    except YandexError:
        pass  # не прочитали наборы кабинета копии — просто создаём новые
    ids: list[int] = []
    todo: list[dict] = []
    for s in found:
        same_set = existing.get((str(s.get("Name") or ""), frozenset(s["NegativeKeywords"])))
        if same_set:
            ids.append(same_set)
        elif s["NegativeKeywords"]:
            todo.append({"Name": str(s.get("Name") or "Минус-фразы")[:255], "NegativeKeywords": s["NegativeKeywords"]})
    if todo:
        try:
            new_ids, errors = _add_batches(dst_token, dst_login, "negativekeywordsharedsets", "NegativeKeywordSharedSets", todo)
        except YandexError as exc:
            new_ids, errors = [], [exc.message or exc.code]
        ids += [i for i in new_ids if i]
        if errors:
            warnings.append(f"Не все наборы минус-фраз перенесены: {errors[0]}")
    return ids


# Поля для копии: без ResponsiveAdFieldNames Директ отдаёт комбинаторное объявление
# как TextAd с одним заголовком, текстом и картинкой.
_AD_COPY_FIELDS = {
    "FieldNames": ["Id", "AdGroupId", "Type", "State"],
    "TextAdFieldNames": [
        "Title",
        "Title2",
        "Text",
        "Href",
        "DisplayUrlPath",
        "Mobile",
        "SitelinkSetId",
        "AdImageHash",
        "VCardId",
        "AdExtensions",
        "TurboPageId",
        "VideoExtension",
        "BusinessId",
        "ErirAdDescription",
    ],
    "TextAdPriceExtensionFieldNames": ["Price", "OldPrice", "PriceQualifier", "PriceCurrency"],
    "ResponsiveAdFieldNames": [
        "Titles",
        "Texts",
        "Href",
        "DisplayUrlPath",
        "SitelinkSetId",
        "AdImages",
        "VideoExtensions",
        "AdExtensions",
        "PriceExtension",
        "BusinessId",
        "ErirAdDescription",
    ],
    "TextImageAdFieldNames": ["Href", "AdImageHash", "TurboPageId"],
    # Товарные объявления ЕПК читаются только с v501. Без этих полей Директ отдаёт тип без тела.
    "ShoppingAdFieldNames": [
        "FeedId",
        "GenerationScopes",
        "FeedFilterConditions",
        "TitleSources",
        "TextSources",
        "DefaultTexts",
        "ListingFeedFilterConditions",
        "ListingTitleSources",
        "ListingTextSources",
        "SitelinkSetId",
        "AdExtensions",
        "BusinessId",
    ],
}
_KEYWORD_COPY_FIELDS = {
    "FieldNames": [
        "Id",
        "AdGroupId",
        "Keyword",
        "State",
        "Bid",
        "ContextBid",
        "StrategyPriority",
        "UserParam1",
        "UserParam2",
        "AutotargetingSearchBidIsAuto",
    ],
    "AutotargetingSettingsCategoriesFieldNames": ["Exact", "Narrow", "Alternative", "Accessory", "Broader"],
    "AutotargetingSettingsBrandOptionsFieldNames": ["WithoutBrands", "WithAdvertiserBrand", "WithCompetitorsBrand"],
}
AUTOTARGETING = "---autotargeting"
# Картинки качаем только с серверов Яндекса и не больше 10 МБ; Директ советует грузить по 3 за вызов.
_IMAGE_HOSTS = (".yandex.net", ".yandex.ru", ".yandex.com", ".yastatic.net")
_IMAGE_MAX_BYTES = 10 * 1024 * 1024
_IMAGE_BATCH = 3


def _group_for_add(group: dict, campaign_id: int, *, unified: bool, region_ids: list[int] | None = None) -> dict:
    entry = {
        "Name": group.get("Name") or "Группа",
        "CampaignId": campaign_id,
        "RegionIds": region_ids or group.get("RegionIds") or [225],
        "NegativeKeywords": {"Items": group["NegativeKeywords"]["Items"]}
        if (group.get("NegativeKeywords") or {}).get("Items")
        else None,
        "TrackingParams": group.get("TrackingParams") or None,
    }
    if unified:
        # Группа ЕПК без UnifiedAdGroup.OfferRetargeting не создаётся.
        offer = (group.get("UnifiedAdGroup") or {}).get("OfferRetargeting")
        entry["UnifiedAdGroup"] = {"OfferRetargeting": offer if offer in ("YES", "NO") else "NO"}
    return _clean(entry)


def _is_autotargeting(keyword: dict) -> bool:
    return str(keyword.get("Keyword") or "").strip().lower() == AUTOTARGETING


def _keyword_for_add(keyword: dict, group_id: int, *, manual: bool, unified: bool) -> dict:
    auto = _is_autotargeting(keyword)
    entry = {
        "AdGroupId": group_id,
        "Keyword": AUTOTARGETING if auto else keyword["Keyword"],
        "UserParam1": keyword.get("UserParam1") or None,
        "UserParam2": keyword.get("UserParam2") or None,
    }
    if manual:
        entry["Bid"] = keyword.get("Bid") or None
        if not unified:
            # В ЕПК при ручных ставках сетей нет — ставка в сетях не нужна.
            entry["ContextBid"] = keyword.get("ContextBid") or None
    elif keyword.get("StrategyPriority") in ("LOW", "NORMAL", "HIGH"):
        entry["StrategyPriority"] = keyword["StrategyPriority"]
    if auto:
        if keyword.get("AutotargetingSearchBidIsAuto") in ("YES", "NO"):
            entry["AutotargetingSearchBidIsAuto"] = keyword["AutotargetingSearchBidIsAuto"]
        if keyword.get("AutotargetingSettings"):
            entry["AutotargetingSettings"] = keyword["AutotargetingSettings"]
    return _clean(entry)


_SHOPPING_KEYS = (
    "FeedId",
    "GenerationScopes",
    "FeedFilterConditions",
    "TitleSources",
    "TextSources",
    "DefaultTexts",
    "ListingFeedFilterConditions",
    "ListingTitleSources",
    "ListingTextSources",
)


def _is_shopping(ad: dict) -> bool:
    return bool(ad.get("ShoppingAd") or ad.get("ListingAd")) or str(ad.get("Type") or "") in ("SHOPPING_AD", "LISTING_AD")


def _copied_bid(keyword: dict, keyword_id: int, *, search_manual: bool, network_manual: bool) -> dict | None:
    """Ставка для keywordbids.set. keywords.add её для автотаргетинга не применяет.

    Группа создаётся уже с автотаргетингом и минимальной ставкой 0,30 ₽. Видимую ставку
    оригинала фиксируем: в новой кампании автоматическая ставка ещё ничего не посчитала.
    """
    item: dict = {"KeywordId": int(keyword_id)}
    bid = keyword.get("Bid")
    if bid and (search_manual or _is_autotargeting(keyword)):
        item["SearchBid"] = int(bid)
    if _is_autotargeting(keyword) and "SearchBid" in item:
        item["AutotargetingSearchBidIsAuto"] = "NO"
    context = keyword.get("ContextBid")
    if context and network_manual:
        item["NetworkBid"] = int(context)
    return item if "SearchBid" in item or "NetworkBid" in item else None


def _apply_copied_bids(token, client_login: str, items: list[dict], warnings: list[str]) -> None:
    if not items:
        return
    failed = False
    for chunk in direct_api.chunks(items, 10_000):
        try:
            result = direct_api.call(token, client_login, "keywordbids", "set", {"KeywordBids": chunk})
        except YandexError as exc:
            warnings.append(f"Ставки не перенесены: {exc.message or exc.code}")
            return
        errors = [text for _i, text in direct_api.item_errors(result, "SetResults")]
        if errors and not failed:
            failed = True
            warnings.append(f"Ставки: {errors[0]}")


def _ad_body(ad: dict) -> dict:
    return (
        ad.get("ResponsiveAd")
        or ad.get("TextAd")
        or ad.get("TextImageAd")
        or ad.get("ShoppingAd")
        or ad.get("ListingAd")
        or {}
    )


def _ad_image_hashes(ad: dict) -> list[str]:
    if ad.get("ResponsiveAd"):
        items = ((ad["ResponsiveAd"].get("AdImages") or {}).get("Items")) or []
        return [str(i["ImageHash"]) for i in items if i.get("ImageHash")]
    body = ad.get("TextAd") or ad.get("TextImageAd") or {}
    return [str(body["AdImageHash"])] if body.get("AdImageHash") else []


def _source_only(body: dict) -> bool:
    """Визитка, турбо-страница, видео или организация — их в другой кабинет не перенести."""
    return bool(
        body.get("VCardId")
        or body.get("TurboPageId")
        or body.get("BusinessId")
        or (body.get("VideoExtension") or {}).get("CreativeId")
        or ((body.get("VideoExtensions") or {}).get("Items"))
    )


def _price_extension(value: dict | None) -> dict | None:
    value = value or {}
    if not (value.get("Price") and value.get("PriceQualifier") and value.get("PriceCurrency")):
        return None
    return _clean({k: value.get(k) for k in ("Price", "OldPrice", "PriceQualifier", "PriceCurrency")})


def _ad_for_add(
    ad: dict,
    *,
    unified: bool,
    same: bool,
    sitelinks: dict[int, int],
    callouts: dict[int, int],
    images: dict[str, str],
) -> dict | None:
    """Объявление из ads.get → элемент ads.add без AdGroupId; None — такой вид не копируем."""

    def image(value) -> str | None:
        if not value:
            return None
        return str(value) if same else images.get(str(value))

    def sitelink(body: dict) -> int | None:
        set_id = int(body.get("SitelinkSetId") or 0)
        # В своём кабинете набор тот же, если его не пересоздавали; 0 в sitelinks — пересоздать не вышло:
        # тогда без набора, а не со старым (в нём прежний город).
        if set_id in sitelinks:
            return sitelinks[set_id] or None
        return (set_id or None) if same else None

    def extensions(body: dict) -> list[int] | None:
        ids = [
            int(e["AdExtensionId"])
            for e in body.get("AdExtensions") or []
            if e.get("AdExtensionId") and e.get("Type") in (None, "CALLOUT")
        ]
        kept = [callouts.get(i, i) for i in ids] if same else [callouts.get(i) for i in ids]
        return [i for i in kept if i] or None

    if ad.get("ResponsiveAd"):
        r = ad["ResponsiveAd"]
        entry = {
            "Titles": [str(t["Title"]) for t in r.get("Titles") or [] if t.get("Title")],
            "Texts": [str(t["Text"]) for t in r.get("Texts") or [] if t.get("Text")],
            "Href": r.get("Href") or None,
            "DisplayUrlPath": r.get("DisplayUrlPath") or None,
            "SitelinkSetId": sitelink(r),
            "AdExtensionIds": extensions(r),
            "AdImageHashes": [h for h in (image(x) for x in _ad_image_hashes(ad)) if h] or None,
            "PriceExtension": _price_extension(r.get("PriceExtension")),
            "ErirAdDescription": r.get("ErirAdDescription") or None,
        }
        if same:
            videos = ((r.get("VideoExtensions") or {}).get("Items")) or []
            entry["VideoExtensionIds"] = [int(v["CreativeId"]) for v in videos if v.get("CreativeId")] or None
            entry["BusinessId"] = r.get("BusinessId") or None
        if not entry["Titles"] or not entry["Texts"]:
            return None
        return {"ResponsiveAd": _clean(entry)}
    if ad.get("TextAd"):
        t = ad["TextAd"]
        if not t.get("Title") or not t.get("Text"):
            return None
        # В ЕПК Директ сам превратит TextAd в комбинаторное; Mobile=YES, визитку и турбо-страницу группа ЕПК не примет.
        entry = {
            "Title": t["Title"],
            "Title2": t.get("Title2") or None,
            "Text": t["Text"],
            "Href": t.get("Href") or None,
            "Mobile": "NO" if unified else (t.get("Mobile") or "NO"),
            "DisplayUrlPath": t.get("DisplayUrlPath") or None,
            "SitelinkSetId": sitelink(t),
            "AdExtensionIds": extensions(t),
            "AdImageHash": image(t.get("AdImageHash")),
            "PriceExtension": _price_extension(t.get("PriceExtension")),
            "ErirAdDescription": t.get("ErirAdDescription") or None,
        }
        if same:
            creative = (t.get("VideoExtension") or {}).get("CreativeId")
            entry["VideoExtension"] = {"CreativeId": int(creative)} if creative else None
            entry["BusinessId"] = t.get("BusinessId") or None
            if not unified:
                entry["VCardId"] = t.get("VCardId") or None
                entry["TurboPageId"] = t.get("TurboPageId") or None
        return {"TextAd": _clean(entry)}
    if ad.get("TextImageAd"):
        t = ad["TextImageAd"]
        picture = image(t.get("AdImageHash"))
        if not picture:
            return None
        entry = {"AdImageHash": picture, "Href": t.get("Href") or None}
        if same and not unified:
            entry["TurboPageId"] = t.get("TurboPageId") or None
        if not entry["Href"] and not entry.get("TurboPageId"):
            return None
        return {"TextImageAd": _clean(entry)}
    shopping = ad.get("ShoppingAd") or ad.get("ListingAd")
    if shopping or _is_shopping(ad):
        # Фид принадлежит кабинету. В другой кабинет товарное объявление не перенести.
        if not same or not (shopping or {}).get("FeedId"):
            return None
        entry = {key: shopping.get(key) for key in _SHOPPING_KEYS}
        if ad.get("ListingAd") and not shopping.get("GenerationScopes"):
            entry["GenerationScopes"] = ["LISTING"]
        entry["SitelinkSetId"] = sitelink(shopping)
        entry["AdExtensionIds"] = extensions(shopping)
        entry["BusinessId"] = shopping.get("BusinessId") or None
        cleaned = _clean(entry)
        if not cleaned.get("FeedId"):
            return None
        return {"ShoppingAd": cleaned}
    return None


def _download_image(url) -> bytes | None:
    parts = urlsplit(str(url or ""))
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host.endswith(_IMAGE_HOSTS):
        return None
    try:
        with httpx.Client(timeout=30.0, follow_redirects=False) as client:
            response = client.get(str(url))
    except httpx.HTTPError as exc:
        log.warning("image download %s: %s", host, exc)
        return None
    if response.status_code != 200 or not response.content or len(response.content) > _IMAGE_MAX_BYTES:
        return None
    return response.content


def _copy_images(src_token, src_login, dst_token, dst_login, hashes: set[str], warnings: list[str]) -> dict[str, str]:
    """Картинки живут в библиотеке кабинета: для другого кабинета скачиваем оригиналы и загружаем заново."""
    if not hashes:
        return {}
    try:
        found = _get_all(
            src_token,
            src_login,
            "adimages",
            {"SelectionCriteria": {"AdImageHashes": sorted(hashes)}, "FieldNames": ["AdImageHash", "OriginalUrl", "Name"]},
            "AdImages",
        )
    except YandexError as exc:
        warnings.append(f"Картинки не скопированы: {exc.message or exc.code}")
        return {}
    out: dict[str, str] = {}
    errors: list[str] = []
    for chunk in direct_api.chunks([i for i in found if i.get("AdImageHash")], _IMAGE_BATCH):
        items, sources = [], []
        for img in chunk:
            data = _download_image(img.get("OriginalUrl"))
            if data is None:
                continue
            name = str(img.get("Name") or img["AdImageHash"])[:255]
            items.append({"ImageData": base64.b64encode(data).decode("ascii"), "Name": name})
            sources.append(str(img["AdImageHash"]))
        if not items:
            continue
        try:
            result = direct_api.call(dst_token, dst_login, "adimages", "add", {"AdImages": items})
        except YandexError as exc:
            errors.append(exc.message or exc.code)
            continue
        item_errs = dict(direct_api.item_errors(result, "AddResults"))
        errors.extend(item_errs.values())
        for index, (source, res) in enumerate(zip(sources, result.get("AddResults") or [])):
            if index not in item_errs and res.get("AdImageHash"):
                out[source] = str(res["AdImageHash"])
    lost = len(hashes) - len(out)
    if lost:
        reason = f" ({errors[0]})" if errors else ""
        warnings.append(f"Не скопировано картинок: {lost}{reason} — объявления созданы без них")
    return out


def _replaced_keyword(entry: dict, keyword: dict, rules) -> dict:
    """Фраза копии с заменой города и сайта; автотаргетинг не трогаем."""
    if rules and keyword.get("Id") and not _is_autotargeting(keyword):
        entry["Keyword"] = rules.change(f"kw:{int(keyword['Id'])}", entry["Keyword"], "Keyword")
    return entry


def _replace_title(summary: dict | None) -> str:
    if not summary or not summary.get("applied"):
        return ""
    pairs = [
        f"{summary[a]} → {summary[b]}"
        for a, b in (("from_city", "to_city"), ("from_site", "to_site"))
        if summary.get(a) and summary.get(b) and summary[a] != summary[b]
    ]
    return f"; замены: {', '.join(pairs)}" if pairs else ""


def duplicate_campaign(
    user_id: int,
    campaign_row_id: int,
    *,
    target_account_id: int | None = None,
    name: str | None = None,
    workspace_id: int | None = None,
    progress=None,
    exclude_adgroup_ids: set[int] | None = None,
    region_ids: list[int] | None = None,
    replace: dict | None = None,
    copy_shared_sets: bool = False,
) -> dict:
    """
    Копия кампании со структурой: настройки, группы, фразы и автотаргетинг.
    region_ids — регионы показа всех групп копии (None — как в оригинале).
    replace — замены старого города и сайта (campaign_copy): {from_city, to_city, from_site, to_site, skip};
    пустые поля — по регионам оригинала и копии и сайтам проектов. None — тексты как в оригинале.
    copy_shared_sets — в другой кабинет перенести и наборы минус-фраз.
    Корректировки ставок кампании и групп переносятся (bidmodifiers).
    exclude_adgroup_ids — id групп Директа, которые не копируем (вместе с их фразами и объявлениями).
    В ответе group_map: id группы оригинала → id её копии в Директе.
    Объявления — комбинаторные, текстовые, графические и товарные. Товарные читаются и создаются
    через API v501, фид остаётся в том же кабинете. Ставки фраз и автотаргетинга задаются через
    keywordbids.set: группа создаётся со ставкой автотаргетинга 0,30 ₽, и add её не меняет.
    В другой кабинет быстрые ссылки, уточнения и картинки пересоздаются; визитки, турбо-страницы,
    видео, организации и наборы минус-фраз — нет (они живут в кабинете-источнике).
    """
    from app.adgroups import sync_campaign_adgroups
    from app.ads import sync_campaign_ads
    from app.keywords import sync_campaign_keywords
    from app import campaign_copy
    from app.workspaces import attach_campaign, campaign_workspace_id, require_workspace

    def step(n: int, text: str) -> None:
        if progress:
            progress(n, 7, text)

    src = _campaign_full(user_id, campaign_row_id)
    ctype = _supported(src)
    block_name = _TYPE_BLOCK[ctype]
    target_id = int(target_account_id or src["account_id"])
    dst = _account_creds(user_id, target_id)
    same = target_id == int(src["account_id"])
    src_token = get_connection_access_token(src["connection_id"], user_id)
    dst_token = get_connection_access_token(dst["connection_id"], user_id)
    ws_id = workspace_id or campaign_workspace_id(user_id, campaign_row_id)
    ws = require_workspace(user_id, ws_id) if ws_id else None
    new_name = _name(name or f"{src['name']} (копия)")
    warnings: list[str] = []

    step(0, "Читаю настройки кампании")
    item = _fetch_campaign(src_token, src["client_login"], src["campaign_id"], ctype)
    body, manual = _copy_body(
        item, ctype, name=new_name, counter_id=int(ws["counter_id"]) if ws else None, same_account=same
    )
    shared_sets = ((item.get(block_name) or {}).get("NegativeKeywordSharedSetIds") or {}).get("Items") or []
    shared_copied: list[int] = []
    if not same and shared_sets and copy_shared_sets:
        shared_copied = _copy_shared_sets(src_token, src["client_login"], dst_token, dst["client_login"], shared_sets, warnings)
        if shared_copied:
            body[block_name]["NegativeKeywordSharedSetIds"] = {"Items": shared_copied}
    elif not same and shared_sets:
        warnings.append("Наборы минус-фраз живут в исходном кабинете — подключите их к копии вручную")
    # Свой ref оригинала переходит к копии: её ссылки остаются такими же.
    choice = links.link_choice(src.get("link_params"))
    template = links.with_own(_ws_link_template(ws), choice["own"])
    if template:
        # Копия — сразу по шаблону ссылки сайта: метки в кампании, адреса объявлений с ref.
        body[block_name]["TrackingParams"] = links.merge_tracking(body[block_name].get("TrackingParams"), template)

    step(1, "Создаю кампанию")
    new_campaign_id = _add_copy(dst_token, dst["client_login"], body, block_name, warnings)
    flat = strategy_from_api(body[block_name]["BiddingStrategy"])
    row = insert_campaign_local(
        user_id,
        target_id,
        campaign_id=new_campaign_id,
        name=new_name,
        campaign_type=ctype,
        state="OFF",
        status="DRAFT",
        strategy=flat["search"] if flat["search"] != "SERVING_OFF" else flat["network"],
        daily_budget_kopecks=_money_to_kopecks((body.get("DailyBudget") or {}).get("Amount")),
        negative_keywords=((body.get("NegativeKeywords") or {}).get("Items")) or [],
        counter_ids=((body[block_name].get("CounterIds") or {}).get("Items")) or [],
        start_date=body["StartDate"],
        bidding_strategy=body[block_name]["BiddingStrategy"],
        priority_goals=priority_goals_from_api(body[block_name].get("PriorityGoals")),
        attribution_model=body[block_name].get("AttributionModel") or "",
        source_row_id=campaign_row_id,
    )
    if ws:
        attach_campaign(user_id, int(ws["id"]), row["id"])
    _update_local(row["id"], {"tracking_params": body[block_name].get("TrackingParams") or ""})
    if choice["own"] or choice["asked"]:
        links.save_link_choice(user_id, row["id"], own=choice["own"], asked=choice["asked"])
    out = {
        "campaign": row,
        "groups": 0,
        "group_map": {},
        "keywords": 0,
        "ads": 0,
        "warnings": warnings,
        "status": "ok",
        # Что Директ не принял: ИИ такую копию на модерацию не отправляет.
        "failed": {"ads": 0, "sitelinks": 0, "callouts": 0},
    }
    if shared_copied:
        out["shared_sets"] = len(shared_copied)
    rules = None

    try:
        step(2, "Копирую группы")
        unified = ctype == "UNIFIED_CAMPAIGN"
        group_fields: dict = {"FieldNames": ["Id", "Name", "RegionIds", "NegativeKeywords", "TrackingParams", "Type"]}
        if unified:
            group_fields["UnifiedAdGroupFieldNames"] = ["OfferRetargeting"]
        groups = _get_all(
            src_token,
            src["client_login"],
            "adgroups",
            {"SelectionCriteria": {"CampaignIds": [int(src["campaign_id"])]}, **group_fields},
            "AdGroups",
        )
        skipped = [g for g in groups if g.get("Type") not in _GROUP_TYPES]
        if skipped:
            warnings.append(f"Пропущено групп особых типов: {len(skipped)}")
        groups = [g for g in groups if g.get("Type") in _GROUP_TYPES]
        if exclude_adgroup_ids:
            groups = [g for g in groups if int(g["Id"]) not in exclude_adgroup_ids]
        if replace is not None:
            src_ws_id = campaign_workspace_id(user_id, campaign_row_id)
            src_ws = ws if src_ws_id == ws_id else (require_workspace(user_id, src_ws_id, allow_locked=True) if src_ws_id else None)
            rules = campaign_copy.rules_from(
                replace, **campaign_copy.defaults(user_id, groups, src_ws, ws, region_ids or [])
            )
        payload = [_group_for_add(g, new_campaign_id, unified=unified, region_ids=region_ids) for g in groups]
        new_group_ids, errors = _add_batches(
            dst_token, dst["client_login"], "adgroups", "AdGroups", payload, version="v501" if unified else "v5"
        )  # группы ЕПК v5 не создаёт
        warnings.extend(f"Группа: {e}" for e in errors[:5])
        group_map = {int(g["Id"]): new for g, new in zip(groups, new_group_ids) if new}
        out["groups"] = len(group_map)
        out["group_map"] = group_map

        step(3, "Копирую ключевые фразы и автотаргетинг")
        keywords = []
        if group_map:
            keywords = _get_all(
                src_token,
                src["client_login"],
                "keywords",
                {"SelectionCriteria": {"CampaignIds": [int(src["campaign_id"])]}, **_KEYWORD_COPY_FIELDS},
                "Keywords",
            )
        keywords = [k for k in keywords if int(k.get("AdGroupId") or 0) in group_map]
        phrases = [k for k in keywords if not _is_autotargeting(k)]
        autos = [k for k in keywords if _is_autotargeting(k)]
        new_kw_ids, errors = _add_batches(
            dst_token,
            dst["client_login"],
            "keywords",
            "Keywords",
            [_replaced_keyword(_keyword_for_add(k, group_map[int(k["AdGroupId"])], manual=manual, unified=unified), k, rules) for k in phrases],
        )
        warnings.extend(f"Фраза: {e}" for e in errors[:5])
        # AdGroups.add уже создаёт ---autotargeting со ставкой 0,30 ₽. Повторный add не проходит,
        # поэтому настройки и ставку пишем в существующую фразу.
        existing_auto: dict[int, int] = {}
        if autos:
            created = _get_all(
                dst_token,
                dst["client_login"],
                "keywords",
                {"SelectionCriteria": {"CampaignIds": [new_campaign_id]}, "FieldNames": ["Id", "AdGroupId", "Keyword"]},
                "Keywords",
            )
            existing_auto = {
                int(k["AdGroupId"]): int(k["Id"])
                for k in created
                if k.get("Id") and k.get("AdGroupId") and _is_autotargeting(k)
            }
        auto_ids: list[int | None] = []
        pending: list[tuple[int, dict]] = []
        updates: list[dict] = []
        # Фраза — kw, не src: src до конца функции — исходная кампания (логин, id, название).
        for kw in autos:
            new_group = group_map[int(kw["AdGroupId"])]
            found = existing_auto.get(new_group)
            if found:
                auto_ids.append(found)
                patch: dict = {
                    "Id": found,
                    "UserParam1": kw.get("UserParam1") or None,
                    "UserParam2": kw.get("UserParam2") or None,
                    "AutotargetingSettings": kw.get("AutotargetingSettings") or None,
                }
                patch = _clean(patch)
                if len(patch) > 1:
                    updates.append(patch)
            else:
                pending.append((len(auto_ids), kw))
                auto_ids.append(None)
        for chunk in direct_api.chunks(updates, 1000):
            try:
                result = direct_api.call(dst_token, dst["client_login"], "keywords", "update", {"Keywords": chunk})
            except YandexError as exc:
                warnings.append(f"Автотаргетинг: {exc.message or exc.code}")
                break
            errors = [text for _i, text in direct_api.item_errors(result, "UpdateResults")]
            warnings.extend(f"Автотаргетинг: {e}" for e in errors[:3])
        if pending:
            added, errors = _add_batches(
                dst_token,
                dst["client_login"],
                "keywords",
                "Keywords",
                [_keyword_for_add(kw, group_map[int(kw["AdGroupId"])], manual=manual, unified=unified) for _i, kw in pending],
            )
            warnings.extend(f"Автотаргетинг: {e}" for e in errors[:3])
            for (index, _kw), new_id in zip(pending, added):
                auto_ids[index] = new_id
        out["keywords"] = sum(1 for x in new_kw_ids if x)
        out["autotargeting"] = sum(1 for x in auto_ids if x)
        search_manual = flat["search"] == "HIGHEST_POSITION"
        network_manual = (not unified) and flat["network"] == "MAXIMUM_COVERAGE"
        bid_items = []
        fixed_auto_bid = False
        for kw, new_id in list(zip(phrases, new_kw_ids)) + list(zip(autos, auto_ids)):
            if not new_id:
                continue
            bid = _copied_bid(kw, new_id, search_manual=search_manual, network_manual=network_manual)
            if not bid:
                continue
            bid_items.append(bid)
            if _is_autotargeting(kw) and kw.get("AutotargetingSearchBidIsAuto") == "YES":
                fixed_auto_bid = True
        _apply_copied_bids(dst_token, dst["client_login"], bid_items, warnings)
        if fixed_auto_bid:
            warnings.append(
                "Автотаргетинг в копии зафиксирован на текущей ставке оригинала: в новой кампании автоматическая ставка ещё не считается"
            )
        suspended = [
            new for k, new in zip(phrases + autos, new_kw_ids + auto_ids) if new and k.get("State") == "SUSPENDED"
        ]
        for chunk in direct_api.chunks(suspended, 10_000):
            try:
                direct_api.call(dst_token, dst["client_login"], "keywords", "suspend", {"SelectionCriteria": {"Ids": chunk}})
            except YandexError as exc:
                warnings.append(f"Не удалось остановить фразы, выключенные в оригинале: {exc.message or exc.code}")

        step(4, "Копирую объявления")
        ads = []
        if group_map:
            try:
                ads = _get_all(
                    src_token,
                    src["client_login"],
                    "ads",
                    {"SelectionCriteria": {"CampaignIds": [int(src["campaign_id"])]}, **_AD_COPY_FIELDS},
                    "Ads",
                    version="v501",
                )
            except YandexError as exc:
                warnings.append(f"Товарные объявления не прочитаны ({exc.message or exc.code})")
                plain = {k: v for k, v in _AD_COPY_FIELDS.items() if k != "ShoppingAdFieldNames"}
                ads = _get_all(
                    src_token,
                    src["client_login"],
                    "ads",
                    {"SelectionCriteria": {"CampaignIds": [int(src["campaign_id"])]}, **plain},
                    "Ads",
                )
        ads = [a for a in ads if int(a.get("AdGroupId") or 0) in group_map and a.get("State") != "ARCHIVED"]
        sitelinks: dict[int, int] = {}
        callouts: dict[int, int] = {}
        images: dict[str, str] = {}
        bodies = [_ad_body(a) for a in ads]
        set_ids = {int(b["SitelinkSetId"]) for b in bodies if b.get("SitelinkSetId")}
        ext_ids = {
            int(e["AdExtensionId"])
            for b in bodies
            for e in b.get("AdExtensions") or []
            if e.get("AdExtensionId") and e.get("Type") in (None, "CALLOUT")
        }
        active = bool(rules and rules.active)

        def sitelink_transform(set_id: int, index: int, link: dict) -> dict:
            # Замены города и сайта, затем адрес — по шаблону ссылки проекта, как у объявлений.
            for name, key in (("Title", "SlTitle"), ("Description", "SlDescription"), ("Href", "SlHref")):
                if rules and link.get(name):
                    link[name] = rules.change(f"sl:{set_id}:{index}:{name}", link[name], key)
            if template and link.get("Href"):
                link["Href"] = _sitelink_href(link["Href"], template)
            return link

        def callout_transform(ext_id: int, text: str) -> str:
            return rules.change(f"co:{ext_id}", text, "Callout") if rules else text

        failed_sitelinks: set[int] = set()
        failed_callouts: set[int] = set()
        if not same or active or template:
            # В своём кабинете пересоздаём только наборы и уточнения, которые изменились.
            sitelinks = _copy_sitelinks(
                src_token,
                src["client_login"],
                dst_token,
                dst["client_login"],
                set_ids,
                warnings,
                transform=sitelink_transform,
                only_changed=same,
                failed=failed_sitelinks,
            )
        if not same or active:
            callouts = _copy_callouts(
                src_token,
                src["client_login"],
                dst_token,
                dst["client_login"],
                ext_ids,
                warnings,
                transform=callout_transform,
                only_changed=same,
                failed=failed_callouts,
            )
        # Не вышло пересоздать — объявления копии без набора, а не со старым (с прежним городом).
        for set_id in failed_sitelinks:
            sitelinks.setdefault(set_id, 0)
        for ext_id in failed_callouts:
            callouts.setdefault(ext_id, 0)
        out["failed"]["sitelinks"] = len(failed_sitelinks)
        out["failed"]["callouts"] = len(failed_callouts)
        if same and (failed_sitelinks or failed_callouts):
            warnings.append("Быстрые ссылки или уточнения с заменами не созданы — объявления копии без них")
        if not same:
            step(4, "Копирую картинки объявлений")
            images = _copy_images(
                src_token,
                src["client_login"],
                dst_token,
                dst["client_login"],
                {h for a in ads for h in _ad_image_hashes(a)},
                warnings,
            )
            if any(_source_only(b) for b in bodies):
                warnings.append("Визитки, турбо-страницы, видео и организации живут в исходном кабинете — добавьте их в копии вручную")
        payload = []
        v501_payload = []  # товарные и комбинаторные v5 не создаёт
        other = 0
        shopping_skipped = 0
        for a in ads:
            entry = _ad_for_add(a, unified=unified, same=same, sitelinks=sitelinks, callouts=callouts, images=images)
            if entry and rules:
                campaign_copy.apply_to_ad(entry, int(a.get("Id") or 0), rules)
            if entry and template:
                for kind in ("TextAd", "ResponsiveAd", "TextImageAd"):
                    if (entry.get(kind) or {}).get("Href"):
                        entry[kind]["Href"] = links.normalize_href(entry[kind]["Href"], template)
            if entry is None:
                if _is_shopping(a):
                    shopping_skipped += 1
                else:
                    other += 1
                continue
            ready = {"AdGroupId": group_map[int(a["AdGroupId"])], **entry}
            if "ShoppingAd" in entry or "ResponsiveAd" in entry:
                v501_payload.append(ready)
            else:
                payload.append(ready)
        if shopping_skipped and not same:
            warnings.append(
                f"Товарные объявления не скопированы ({shopping_skipped}): фид остаётся в исходном кабинете"
            )
        elif shopping_skipped:
            warnings.append(f"Не скопировано товарных объявлений: {shopping_skipped}")
        if other:
            warnings.append(f"Не скопировано объявлений других видов: {other}")
        new_ad_ids, errors = _add_batches(dst_token, dst["client_login"], "ads", "Ads", payload)
        v501_ids, v501_errors = _add_batches(
            dst_token, dst["client_login"], "ads", "Ads", v501_payload, version="v501"
        )
        warnings.extend(f"Объявление: {e}" for e in (errors + v501_errors)[:5])
        out["failed"]["ads"] = sum(1 for x in new_ad_ids + v501_ids if not x)
        out["ads"] = sum(1 for x in new_ad_ids + v501_ids if x)
        step(4, "Копирую корректировки ставок")
        out["bid_modifiers"] = _copy_bid_modifiers(
            src_token,
            src["client_login"],
            int(src["campaign_id"]),
            dst_token,
            dst["client_login"],
            new_campaign_id,
            group_map,
            same=same,
            unified=unified,
            warnings=warnings,
        )
    except YandexError as exc:
        warnings.append(f"Структура скопирована не полностью: {exc.message or exc.code}")
        out["status"] = "partial"

    if rules is not None:
        out["replace"] = rules.summary()
        warnings.extend(f"После замены: {t} — Директ может не принять" for t in out["replace"]["too_long"][:5])
        if out["replace"]["left"]:
            warnings.append("В копии остался старый город: " + ", ".join(f"«{t}»" for t in out["replace"]["left"][:5]))
    step(5, "Обновляю данные копии")
    for sync in (sync_campaign_adgroups, sync_campaign_keywords, sync_campaign_ads):
        try:
            sync(user_id, row["id"])
        except Exception:
            log.exception("sync after duplicate %s", row["id"])
    step(6, "Готово")
    log_action(
        user_id,
        "duplicate",
        {"campaign_row_id": campaign_row_id, "target_account_id": target_id, "new_campaign_row_id": row["id"]},
        {k: v for k, v in out.items() if k != "campaign"},
        out["status"],
        workspace_id=int(ws["id"]) if ws else None,
        title=f"Копия «{src['name']}» → «{new_name}» ({dst['client_login']})" + _replace_title(out.get("replace")),
        undo=_delete_undo(row["id"], "Удалить копию"),
        targets=[f"campaign:{campaign_row_id}", f"campaign:{row['id']}"],
    )
    return out
