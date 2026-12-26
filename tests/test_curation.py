"""Тесты курации: запрос к Claude API и разбор ответа (без сети)."""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from types import SimpleNamespace
from typing import cast

import anthropic
import httpx2
import pytest

from hn_digest import logging_setup
from hn_digest.config import Settings
from hn_digest.curation import curate
from hn_digest.models import Story
from hn_digest.pricing import Usage

SETTINGS = cast(Settings, SimpleNamespace(claude_model="claude-opus-5-6"))


def _story(i: int) -> Story:
    return Story(
        id=str(i),
        title=f"S{i}",
        url=f"https://e.com/{i}",
        hn_url=f"https://news.ycombinator.com/item?id={i}",
        points=100 + i,
        num_comments=i,
        author="a",
        is_show_hn=False,
        text="",
    )


def _raw(i: int, title: str = "Заголовок") -> dict:
    return {
        "id": str(i),
        "title_ru": title,
        "summary": "s",
        "verdict": "🟢 Полезно",
        "why": "w",
        "tag": "🛠 Инструмент",
    }


def _sse(text: str, stop_reason: str, usage: dict | None = None) -> bytes:
    """Минимальный поток событий Messages API."""
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-6",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 1},
    }
    events = [
        {"type": "message_start", "message": message},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": 5, **(usage or {})},
        },
        {"type": "message_stop"},
    ]
    return "".join(
        f"event: {e['type']}\ndata: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events
    ).encode()


def _client(
    text: str = "",
    stop_reason: str = "end_turn",
    status: int = 200,
    requests: list | None = None,
    usage: dict | None = None,
) -> anthropic.Anthropic:
    """Настоящий клиент SDK поверх подставного транспорта."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if requests is not None:
            requests.append(json.loads(request.content))
        if status != 200:
            error = {"type": "error", "error": {"type": "x", "message": "credit balance too low"}}
            return httpx2.Response(status, json=error)
        return httpx2.Response(
            200,
            content=_sse(text, stop_reason, usage),
            headers={"content-type": "text/event-stream"},
        )

    return anthropic.Anthropic(
        api_key="test",
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
    )


def test_curate_enriches_items_from_stories():
    requests: list[dict] = []
    client = _client(json.dumps({"items": [_raw(2), _raw(1)]}), requests=requests)

    items = curate([_story(1), _story(2)], SETTINGS, client)

    assert [it.id for it in items] == ["2", "1"]  # порядок модели сохраняется
    assert items[0].points == 102
    assert items[0].hn_url.endswith("id=2")
    assert requests[0]["model"] == "claude-opus-5-6"
    assert requests[0]["output_config"]["format"]["type"] == "json_schema"


def test_curate_drops_unknown_duplicate_and_untitled():
    raw = [_raw(1), _raw(1), _raw(99), _raw(2, title="  ")]
    items = curate([_story(1), _story(2)], SETTINGS, _client(json.dumps({"items": raw})))
    assert [it.id for it in items] == ["1"]


def test_empty_selection_is_valid():
    assert curate([_story(1)], SETTINGS, _client('{"items": []}')) == []


def test_no_candidates_makes_no_request():
    requests: list[dict] = []
    assert curate([], SETTINGS, _client(requests=requests)) == []
    assert requests == []


@pytest.mark.parametrize("stop_reason", ["max_tokens", "refusal", "schema_enforcement_failed"])
def test_incomplete_answer_is_an_error(stop_reason):
    with pytest.raises(SystemExit, match=stop_reason):
        curate([_story(1)], SETTINGS, _client('{"items": []}', stop_reason))


def test_failed_answer_is_still_counted():
    spent: list[Usage] = []
    with pytest.raises(SystemExit):
        curate([_story(1)], SETTINGS, _client("", "max_tokens"), on_usage=spent.extend)
    # 10 × $4/M + 5 × $20/M
    assert spent == [Usage("claude-opus-5-6", 10, 5, Decimal("0.00014"))]


def test_fallback_attempts_are_priced_separately():
    base = {"cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation": None}
    iterations = [
        {"type": "message", "input_tokens": 1000, "output_tokens": 0, **base},
        {
            "type": "fallback_message",
            "model": "claude-new",
            "input_tokens": 1000,
            "output_tokens": 50,
            **base,
        },
    ]
    iterations[0]["model"] = "claude-opus-5-6"
    client = _client('{"items": []}', usage={"iterations": iterations})
    spent: list[Usage] = []
    curate([_story(1)], SETTINGS, client, on_usage=spent.extend)
    assert spent == [
        Usage("claude-opus-5-6", 1000, 0, Decimal("0.004")),
        Usage("claude-new", 1000, 50, None),  # цена неизвестна — это не ноль
    ]


def test_broken_json_is_an_error_not_an_empty_digest():
    with pytest.raises(SystemExit, match="разобрать"):
        curate([_story(1)], SETTINGS, _client('{"items": ['))


@pytest.mark.parametrize(
    ("status", "text"), [(401, "ANTHROPIC_API_KEY"), (400, "credit balance"), (429, "лимит")]
)
def test_api_errors_are_readable(status, text):
    with pytest.raises(SystemExit, match=text):
        curate([_story(1)], SETTINGS, _client(status=status))


def test_httpx_does_not_log_urls_with_bot_token():
    logging_setup.setup_logging()
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
