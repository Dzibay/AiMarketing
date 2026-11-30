"""Объявления: версия API для add/update."""

from app import ads


def test_responsive_ads_go_to_v501(monkeypatch):
    """Комбинаторные add/update v5 отклоняет: «не поддерживается в v5, используйте v501»."""
    versions: list[tuple] = []
    monkeypatch.setattr(
        ads.direct_api, "call", lambda token, login, service, method, params, *, version="v5": versions.append((method, version)) or {}
    )
    ads._call("t", "login", "add", {"Ads": [{"AdGroupId": 1, "ResponsiveAd": {"Titles": ["Слоны"]}}]})
    ads._call("t", "login", "update", {"Ads": [{"Id": 2, "ResponsiveAd": {"Href": "https://example.com"}}]})
    ads._call("t", "login", "add", {"Ads": [{"AdGroupId": 1, "TextAd": {"Title": "Слоны"}}]})
    ads._call("t", "login", "suspend", {"SelectionCriteria": {"Ids": [2]}})
    assert versions == [("add", "v501"), ("update", "v501"), ("add", "v5"), ("suspend", "v5")]


def test_length_problem_skips_narrow_chars_in_texts():
    """В тексте и втором заголовке Директ не считает «узкие» знаки !,.;:" (до 15), в заголовке — считает (чаты 108–118)."""
    text = "Подписка HAPP для компьютера: первые 2 дня бесплатно, далее цена от 167 ₽ в месяц."
    assert len(text) == 82 and ads.direct_size(text, narrow=True) == 79
    assert ads.length_problem(text, ads.TEXT_LEN, narrow=True) == ""
    assert "в Директе до 81" in ads.length_problem("а" * 82, ads.TEXT_LEN, narrow=True)
    assert "узких" in ads.length_problem("а, " * 16, ads.TEXT_LEN, narrow=True)
    assert ads.length_problem("а" * 55 + "!.", ads.TITLE_LEN, narrow=False)
    assert ads.length_problem("а" * 54 + "!.", ads.TITLE_LEN, narrow=False) == ""
    # Ошибка clean_variants — та же мерка: 82 знака с запятой и точкой проходят.
    assert ads.clean_variants([text], ads.MAX_TEXTS, ads.TEXT_LEN) == [text]
