"""Индикатор «Память разговора»: окно модели и замер заполненности контекста."""

import pytest

from app import ai, ai_agent
from app.yandex import YandexError


def test_context_window_by_model_name():
    assert ai.context_window("claude-sonnet-4-5") == 200_000
    assert ai.context_window("openai/gpt-4.1-mini") == 1_000_000
    assert ai.context_window("gpt-4o") == 128_000
    assert ai.context_window("yandexgpt/latest") == 32_000
    assert ai.context_window("something-new") == ai.DEFAULT_CONTEXT_WINDOW


def test_context_window_override_wins():
    assert ai.context_window("gpt-4o", 64_000) == 64_000
    assert ai.context_window("gpt-4o", None) == 128_000


def test_window_field_bounds():
    assert ai._window_field(None, "x") is None
    assert ai._window_field("", "x") is None
    assert ai._window_field("200000", "x") == 200_000
    for bad in (100, 10**9, "abc"):
        with pytest.raises(YandexError):
            ai._window_field(bad, "x")


def _messages():
    return [
        {"role": "system", "content": "s" * 400},
        {"role": "user", "content": "u" * 100},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "name": "read", "arguments": {}}]},
        {"role": "tool", "content": "t" * 300},
        {"role": "user", "content": [{"type": "text", "text": "x" * 50}, {"type": "image_url", "image_url": {"url": "u"}}]},
        {"role": "user", "content": "m" * 200},
    ]


def test_context_meter_splits_tokens_by_parts():
    meter = ai_agent.context_meter(_messages(), [{"name": "read"}], 10_000, 100_000, tail=1)
    assert meter["tokens"] == 10_000
    assert meter["window"] == 100_000
    parts = meter["parts"]
    assert set(parts) == set(ai_agent.CONTEXT_PARTS)
    assert abs(sum(parts.values()) - 10_000) <= len(parts)
    assert parts["images"] > parts["data"] > parts["board"] > 0
    assert parts["talk"] > 0 and parts["base"] > 0


def test_context_meter_without_window_uses_default():
    meter = ai_agent.context_meter([{"role": "user", "content": "hi"}], None, 50, 0)
    assert meter["window"] == ai.DEFAULT_CONTEXT_WINDOW
    assert meter["parts"]["talk"] == 50


@pytest.fixture(autouse=True)
def _no_classes(monkeypatch):
    """Без базы: классов нет — проценты по окну замера."""
    monkeypatch.setattr(ai, "_windows_cache", {"at": 0.0, "data": None})
    monkeypatch.setattr(ai, "model_classes", lambda: [])


def test_percent_follows_the_window_the_admin_sets_now(monkeypatch):
    # Замер сделан при окне 128 тыс.; админ вписал 256 тыс. — проценты в чате пересчитаны без нового хода.
    classes = [
        {"id": "standard", "model": "gpt-6.1-sol", "context_window": 256_000},
        {"id": "fast", "model": "gpt-6-luna", "context_window": None},
    ]
    monkeypatch.setattr(ai, "model_classes", lambda: classes)
    raw = {"tokens": 64_000, "window": 128_000, "model": "gpt-6.1-sol", "parts": {}}
    assert ai_agent.context_out(raw)["pct"] == 25
    # Старый замер без модели — по классу чата; пустой класс — класс чата по умолчанию.
    old = {"tokens": 64_000, "window": 128_000, "parts": {}}
    assert ai_agent.context_out(old, "standard")["pct"] == 25
    assert ai_agent.context_out(old)["pct"] == ai_agent.context_out(old, ai.TASKS["chat"]["class"])["pct"]
    # Резервная модель, не основная ни у одного класса, — окно замера.
    assert ai_agent.context_out({**raw, "model": "gpt-other"})["pct"] == 50
    # Сохранение классов сбрасывает кэш окон.
    ai.class_windows()
    classes[0]["context_window"] = 64_000
    assert ai_agent.context_out(raw)["pct"] == 25

    class Conn:
        def execute(self, *a, **kw):
            raise AssertionError("не дойдёт")

    try:
        ai._save_classes(Conn(), [{"id": "x"}])
    except Exception:
        pass
    assert ai_agent.context_out(raw)["pct"] == 100


def test_context_out_gives_percent_only():
    out = ai_agent.context_out({"tokens": 64_000, "window": 100_000, "parts": {"base": 30_000, "talk": 34_000}, "at": "t"})
    assert out == {
        "pct": 64,
        "parts": {"base": 30.0, "board": 0, "talk": 34.0, "data": 0, "images": 0},
        "at": "t",
    }
    assert "tokens" not in out and "window" not in out


def test_context_out_caps_and_empty():
    assert ai_agent.context_out(None) is None
    assert ai_agent.context_out({"tokens": 0, "window": 1000}) is None
    assert ai_agent.context_out({"tokens": 5000, "window": 1000})["pct"] == 100


# --- Бюджет истории и аварийный режим (шаг 4) ---------------------------------------------------------


def _talk(n_turns: int, read_chars: int = 3000) -> tuple[list[dict], list[tuple[int, int]], list[int]]:
    out, starts, old_reads = [], [], []
    for t in range(n_turns):
        starts.append((len(out), 100 + t))
        out.append({"role": "user", "content": f"вопрос {t} " + "в" * 200})
        out.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": f"c{t}", "type": "function", "function": {"name": "list_campaigns", "arguments": "{}"}}],
            }
        )
        if t < n_turns - 1:
            old_reads.append(len(out))
        out.append({"role": "tool", "tool_call_id": f"c{t}", "content": "д" * read_chars})
        out.append({"role": "assistant", "content": "ответ " + "о" * 300})
    return out, starts, old_reads


def test_fit_history_keeps_everything_when_it_fits():
    out, starts, old_reads = _talk(3)
    assert ai_agent._fit_history(out, starts, old_reads, 10**6) == out


def test_fit_history_shrinks_old_reads_before_dropping_talk():
    out, starts, old_reads = _talk(3)
    full = ai.estimate_tokens(out)
    fitted = ai_agent._fit_history(out, starts, old_reads, full - 1000)
    assert len(fitted) == len(out)  # реплики все на месте
    assert fitted[0]["content"] == out[0]["content"]
    assert len(fitted[2]["content"]) <= ai_agent.TIGHT_RESULT_CHARS + 200
    assert fitted[-2]["content"] == out[-2]["content"]  # чтение текущего хода не тронуто


def test_fit_history_drops_old_turns_from_the_start():
    out, starts, old_reads = _talk(6)
    info = {}
    fitted = ai_agent._fit_history(out, starts, old_reads, 700, info)
    assert fitted[0]["role"] == "user"
    assert fitted[-1] == out[-1]
    assert len(fitted) < len(out)
    assert info["first_id"] == 100 + (len(out) - len(fitted)) // 4


def test_fit_history_never_drops_the_last_user_message():
    out, starts, old_reads = _talk(3, read_chars=50_000)
    fitted = ai_agent._fit_history(out, starts, old_reads, 10)
    assert fitted[0] == out[starts[-1][0]]


def test_squeeze_turn_keeps_last_step_and_writes():
    big = "д" * 5000
    history = [
        {"role": "user", "content": "собери"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "a", "type": "function", "function": {"name": "list_campaigns", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "a", "content": big},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "w", "type": "function", "function": {"name": "propose_items", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "w", "content": big},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "b", "type": "function", "function": {"name": "list_campaigns", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "b", "content": big},
    ]
    out = ai_agent._squeeze_turn(history)
    assert len(out[2]["content"]) < 2000  # старое чтение укорочено
    assert out[4]["content"] == big  # запись не трогаем
    assert out[6]["content"] == big  # последний шаг полный


# --- Сводка чата (шаг 5) ---------------------------------------------------------------------------------

from datetime import datetime, timezone


def _row(i, role, content="", **kw):
    return {"id": i, "role": role, "content": content, "created_at": datetime(2026, 12, 5, 14, i, tzinfo=timezone.utc), **kw}


def test_search_words_strip_endings_and_short_words():
    assert ai_agent._search_words("Бюджета и ставки на сайт") == ["бюдже", "став", "сайт"]
    assert ai_agent._search_words("и на") == []


def test_summary_line_kinds():
    assert ai_agent._summary_line(_row(1, "user", "Не трогай бренд")) == "[05.12 14:01] Маркетолог: Не трогай бренд"
    line = ai_agent._summary_line(_row(2, "assistant", "Смотрю", tool_calls=[{"name": "list_campaigns"}]))
    assert line == "[05.12 14:02] ИИ: Смотрю → Список кампаний"
    read = ai_agent._summary_line(_row(3, "tool", "д" * 1000, tool_name="list_campaigns"))
    assert len(read) < ai_agent.SUMMARY_READ_CHARS + 40
    assert ai_agent._summary_line(_row(4, "error", "упало")) == ""


def test_summary_input_drops_reads_first_and_keeps_marketer_words(monkeypatch):
    monkeypatch.setattr(ai_agent, "SUMMARY_INPUT_CHARS", 2500)
    rows = [
        _row(1, "user", "Важное указание: без слова «дёшево»"),
        _row(2, "assistant", "о" * 1200, tool_calls=[{"name": "list_campaigns"}]),
        _row(3, "tool", "д" * 5000, tool_name="get_campaign"),
        _row(4, "assistant", "к" * 1200),
    ]
    text = ai_agent._summary_input(rows)
    assert "без слова «дёшево»" in text
    assert "ддд" not in text
    assert len(text) <= 2500


def test_summary_block_only_when_summary():
    assert ai_agent._summary_block({"summary": None}) == ""
    block = ai_agent._summary_block({"summary": "Цель\nПродажи", "summary_at": datetime(2026, 12, 5, 14, 32)})
    assert "сводка до 05.12.2026 14:32" in block and "search_chat_history" in block and "Продажи" in block


def test_summary_facts_filters_campaign_params(monkeypatch):
    saved = []
    monkeypatch.setattr(ai_agent, "save_ai_facts", lambda u, w, items, scope: saved.extend(items) or ([], scope))
    n = ai_agent._summary_facts(
        1,
        7,
        [
            {"key": "Banned Words", "question": "Запреты", "answer": "без «дёшево»"},
            {"key": "budget", "answer": "5000"},
            {"key": "tone", "answer": ""},
            "мусор",
        ],
    )
    assert n == 1 and saved == [{"key": "banned_words", "question": "Запреты", "answer": "без «дёшево»"}]
    assert ai_agent._summary_facts(1, None, [{"key": "x", "answer": "y"}]) == 0


def test_context_after_summary_moves_talk_into_base():
    raw = {"tokens": 80_000, "window": 100_000, "parts": {"base": 30_000, "talk": 30_000, "data": 20_000}}
    out = ai_agent._context_after_summary(raw, removed_chars=100_000, summary_chars=2_500, cut=55)
    assert out["tokens"] == 80_000 - 40_000 + 1_000
    assert out["parts"]["talk"] == 30_000 - 24_000 and out["parts"]["data"] == 20_000 - 16_000
    assert out["parts"]["base"] == 31_000 and out["from"] == 55
    assert ai_agent._context_after_summary(None, 10, 10, 1) is None


def test_chat_history_tool_is_read_only_and_everywhere():
    assert "search_chat_history" in ai_agent.READ_TOOLS
    assert "search_chat_history" in ai_agent.GENERAL_TOOL_NAMES
    assert ai_agent.TOOL_LABELS["search_chat_history"]
    assert any(t["function"]["name"] == "search_chat_history" for t in ai_agent.GENERAL_TOOLS)


# --- Новый чат с итогами (шаг 6) ---------------------------------------------------------------------------


def test_continue_title():
    assert ai_agent._continue_title("") == "Продолжение чата"
    assert ai_agent._continue_title("Новый чат") == "Продолжение чата"
    assert ai_agent._continue_title("Кампания на окна") == "Кампания на окна · продолжение"
    assert ai_agent._continue_title("Кампания на окна · продолжение") == "Кампания на окна · продолжение"


def test_summary_block_of_continued_chat():
    at = datetime(2026, 12, 5, 14, 32)
    block = ai_agent._summary_block({"summary": "Цель", "summary_at": at, "summary_upto": 0, "parent_chat_id": 9})
    assert "Итоги прошлого чата" in block and "search_chat_history" in block
    # Продолжение потом само сжалось — дальше обычная сводка начала разговора.
    later = ai_agent._summary_block({"summary": "Цель", "summary_at": at, "summary_upto": 50, "parent_chat_id": 9})
    assert "Раньше в этом чате" in later


def test_continue_job_registered():
    from app.job_handlers import HANDLERS

    assert "ai_chat_continue" in HANDLERS
    assert ai_agent._chat_out(
        {"id": 1, "workspace_id": 2, "title": "", "status": "idle", "parent_chat_id": 7, "summary": None}
    )["parent_chat_id"] == 7


# --- Повторные чтения (шаг 7) ------------------------------------------------------------------------------


def test_read_key_ignores_argument_order():
    assert ai_agent._read_key("get_campaign", '{"a": 1, "b": 2}') == ai_agent._read_key("get_campaign", {"b": 2, "a": 1})
    assert ai_agent._read_key("get_campaign", "{}") != ai_agent._read_key("list_campaigns", "{}")


def test_dedupe_reads_keeps_only_the_latest_full():
    out = [{"role": "tool", "content": f"r{i}"} for i in range(4)]
    keys = {0: "a{}", 1: "b{}", 2: "a{}", 3: "a{}"}
    ai_agent._dedupe_reads(out, keys)
    assert out[0]["content"] == out[2]["content"] == ai_agent._SAME_READ
    assert out[1]["content"] == "r1" and out[3]["content"] == "r3"
