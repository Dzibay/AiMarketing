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
