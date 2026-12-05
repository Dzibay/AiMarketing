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
