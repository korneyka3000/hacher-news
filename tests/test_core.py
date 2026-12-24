"""Юнит-тесты чистой логики (без сети, Claude API и Telegram).

Запуск: `uv run pytest`
"""

from __future__ import annotations

from hn_digest.formatting import SEP, build_messages
from hn_digest.models import CuratedItem, Story
from hn_digest.sources import _clean_text, _extract_meta_context


def mk_story(i: int) -> Story:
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


def mk_item(i: int, **over) -> CuratedItem:
    raw = {
        "id": str(i),
        "title_ru": f"История {i}",
        "summary": "s",
        "verdict": "🟢 Полезно",
        "why": "w",
        "tag": "🚀 Стартап",
    }
    raw.update(over)
    return CuratedItem.from_claude(raw, mk_story(i))


# --------------------------------------------------------------------------- #
# formatting
# --------------------------------------------------------------------------- #


def test_messages_respect_telegram_limit():
    items = [mk_item(i, summary="Описание " * 12) for i in range(60)]
    msgs = build_messages(items)
    assert len(msgs) >= 2
    assert all(len(m) <= 4096 for m in msgs)


def test_large_digest_splits_without_breaking_html():
    # Много историй → несколько сообщений; в каждом теги <blockquote>/<b>
    # сбалансированы (разрез не рвёт разметку) и лимит соблюдён.
    items = [mk_item(i, summary="Описание технологии. " * 20) for i in range(80)]
    msgs = build_messages(items)
    assert len(msgs) >= 2
    for m in msgs:
        assert len(m) <= 4096
        assert m.count("<blockquote>") == m.count("</blockquote>")
        assert m.count("<b>") == m.count("</b>")


def test_summary_newlines_collapsed_to_single_line():
    # Переносы в summary схлопываются — blockquote остаётся одной строкой.
    msg = build_messages([mk_item(1, summary="Первая строка.\n\nВторая строка.")])[0]
    assert "<blockquote>Первая строка. Вторая строка.</blockquote>" in msg


def test_html_is_escaped():
    msgs = build_messages([mk_item(1, title_ru="A & B <script>", summary="1<2")])
    assert "&amp;" in msgs[0]
    assert "&lt;script&gt;" in msgs[0]


def test_empty_digest_has_friendly_note():
    assert "ничего нового" in build_messages([])[0]


def test_item_has_badge_blockquote_and_separator():
    msg = build_messages([mk_item(1)])[0]
    assert "🟢" in msg  # бейдж вердикта
    assert "🚀" in msg  # иконка тега
    assert "<blockquote>" in msg  # описание в цитате
    assert SEP in msg  # разделитель
    assert "▲" in msg and "💬" in msg  # строка метрик


def test_emoji_only_no_verdict_word():
    # Слово вердикта («Полезно») в заголовок не попадает — только эмодзи-бейдж.
    msg = build_messages([mk_item(1, title_ru="Заголовок")])[0]
    assert "🟢 1. 🚀 <b>Заголовок</b>" in msg


# --------------------------------------------------------------------------- #
# sources: чистка текста + мета-контекст (без сети)
# --------------------------------------------------------------------------- #


def test_clean_text_unescapes_and_collapses():
    raw = "Foo &amp; bar <p>baz</p>\n\n  qux&#x27;s"
    assert _clean_text(raw, 100) == "Foo & bar baz qux's"


def test_clean_text_truncates_on_sentence_boundary():
    raw = "Первое довольно длинное предложение тут. И ещё что-то потом идёт дальше"
    out = _clean_text(raw, 45)
    assert out == "Первое довольно длинное предложение тут."  # обрезали по концу предложения


def test_clean_text_word_boundary_with_ellipsis():
    raw = "одно " * 50
    out = _clean_text(raw.strip(), 20)
    assert out.endswith("…") and len(out) <= 21 and " одно" not in out[-2:]


def test_extract_meta_context_prefers_longest_description():
    page = """
    <html><head>
      <meta name="viewport" content="width=device-width">
      <meta content="Короткое" name="description">
      <meta property="og:description" content="Более длинное и содержательное описание статьи.">
    </head></html>
    """
    assert _extract_meta_context(page) == "Более длинное и содержательное описание статьи."


def test_extract_meta_context_empty_when_no_description():
    assert _extract_meta_context("<html><head><title>X</title></head></html>") == ""
