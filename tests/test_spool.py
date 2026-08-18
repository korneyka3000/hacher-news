"""Тесты спула незалитых выпусков."""

from __future__ import annotations

from datetime import date

from hn_digest.models import CuratedItem
from hn_digest.spool import DigestSpool


def _item(i: int) -> CuratedItem:
    return CuratedItem(
        id=str(i),
        title_ru=f"Заголовок {i}",
        summary="сводка",
        verdict="🟢 Полезно",
        why="почему",
        tag="🤖 AI",
        url=f"http://u/{i}",
        hn_url=f"http://hn/{i}",
        points=10 + i,
        num_comments=i,
    )


def test_roundtrip_preserves_all_fields(tmp_path):
    spool = DigestSpool(tmp_path)
    items = [_item(1), _item(2)]
    spool.save(items, date(2026, 8, 18))

    loaded = spool.load_all()
    assert len(loaded) == 1
    got_date, got_items = loaded[0]
    assert got_date == date(2026, 8, 18)
    assert got_items == items  # dataclass equality — сверяет все поля


def test_discard_removes_file(tmp_path):
    spool = DigestSpool(tmp_path)
    spool.save([_item(1)], date(2026, 8, 18))
    spool.discard(date(2026, 8, 18))
    assert spool.load_all() == []


def test_discard_is_idempotent(tmp_path):
    DigestSpool(tmp_path).discard(date(2026, 8, 18))  # не должно падать


def test_load_all_sorted_and_skips_broken(tmp_path):
    spool = DigestSpool(tmp_path)
    spool.save([_item(1)], date(2026, 8, 18))
    spool.save([_item(2)], date(2026, 8, 17))
    (spool.dir / "broken.json").write_text("{not json", encoding="utf-8")
    (spool.dir / "2026-08-16.json").write_text("[{broken", encoding="utf-8")

    loaded = spool.load_all()
    assert [d for d, _ in loaded] == [date(2026, 8, 17), date(2026, 8, 18)]


def test_empty_items_not_saved(tmp_path):
    spool = DigestSpool(tmp_path)
    spool.save([], date(2026, 8, 18))
    assert spool.load_all() == []


def test_load_all_missing_dir(tmp_path):
    assert DigestSpool(tmp_path / "nope").load_all() == []
