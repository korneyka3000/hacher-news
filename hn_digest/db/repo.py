"""Async-запросы к БД. Функции не коммитят — транзакцией управляет вызывающий."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import and_, case, distinct, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import CuratedItem
from ..pricing import Usage
from .models import ApiUsage, DigestRun, Post, User, UserPost

# Поля поста, которые перезаписываем при повторной курации того же дня.
_UPSERT_FIELDS = (
    "title_ru",
    "summary",
    "verdict",
    "why",
    "tag",
    "url",
    "hn_url",
    "points",
    "num_comments",
    "position",
)


async def insert_digest(session: AsyncSession, items: list[CuratedItem], digest_date: date) -> None:
    """Upsert выпуска: по (digest_date, hn_id), с сохранением порядка в `position`."""
    if not items:
        return
    rows = [
        {
            "hn_id": it.id,
            "digest_date": digest_date,
            "title_ru": it.title_ru,
            "summary": it.summary,
            "verdict": it.verdict,
            "why": it.why,
            "tag": it.tag,
            "url": it.url,
            "hn_url": it.hn_url,
            "points": it.points,
            "num_comments": it.num_comments,
            "position": i,
        }
        for i, it in enumerate(items)
    ]
    stmt = pg_insert(Post).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["digest_date", "hn_id"],
        set_={f: getattr(stmt.excluded, f) for f in _UPSERT_FIELDS},
    )
    await session.execute(stmt)


async def load_digest(session: AsyncSession, digest_date: date) -> list[CuratedItem]:
    """Сохранённый выпуск за дату в исходном порядке (пусто, если его нет)."""
    return [
        CuratedItem(id=p.hn_id, **{f: getattr(p, f) for f in _UPSERT_FIELDS if f != "position"})
        for p in await get_posts_for_date(session, digest_date)
    ]


async def claim_run(session: AsyncSession, digest_date: date, lease: timedelta) -> bool:
    """Атомарно захватывает день. False — выпуск готов или его собирает другой прогон.

    Захват старше `lease` считается брошенным: процесс могли остановить на середине.
    """
    stmt = (
        pg_insert(DigestRun)
        .values(digest_date=digest_date, claimed_at=func.now())
        .on_conflict_do_update(
            index_elements=["digest_date"],
            set_={"claimed_at": func.now()},
            where=and_(
                DigestRun.finished_at.is_(None),
                or_(DigestRun.claimed_at.is_(None), DigestRun.claimed_at < func.now() - lease),
            ),
        )
        .returning(DigestRun.digest_date)
    )
    return await session.scalar(stmt) is not None


async def finish_run(session: AsyncSession, digest_date: date) -> None:
    await session.execute(
        update(DigestRun).where(DigestRun.digest_date == digest_date).values(finished_at=func.now())
    )


async def release_run(session: AsyncSession, digest_date: date) -> None:
    """Освобождает день после сбоя, чтобы повторный сигнал сработал сразу."""
    await session.execute(
        update(DigestRun)
        .where(DigestRun.digest_date == digest_date, DigestRun.finished_at.is_(None))
        .values(claimed_at=None)
    )


@dataclass(slots=True, frozen=True)
class DailySpend:
    """Расход на выпуск одного дня. unpriced — сколько попыток осталось без цены."""

    digest_date: date
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    unpriced: int


async def add_usage(session: AsyncSession, digest_date: date, usage: list[Usage]) -> None:
    session.add_all([ApiUsage(digest_date=digest_date, **asdict(u)) for u in usage])


async def daily_spend(session: AsyncSession) -> list[DailySpend]:
    """Расход по дням, свежие сверху. Строк мало: одна на день."""
    stmt = (
        select(
            ApiUsage.digest_date,
            func.sum(ApiUsage.input_tokens),
            func.sum(ApiUsage.output_tokens),
            func.coalesce(func.sum(ApiUsage.cost_usd), 0),
            func.count().filter(ApiUsage.cost_usd.is_(None)),
        )
        .group_by(ApiUsage.digest_date)
        .order_by(ApiUsage.digest_date.desc())
    )
    return [DailySpend(*row) for row in await session.execute(stmt)]


async def add_user(session: AsyncSession, user_id: int) -> None:
    """Регистрирует нового читателя подписанным; известного не трогает."""
    await session.execute(pg_insert(User).values(id=user_id).on_conflict_do_nothing())


async def subscribe(session: AsyncSession, user_id: int) -> None:
    """Регистрирует читателя или возвращает ему подписку."""
    await session.execute(
        pg_insert(User)
        .values(id=user_id)
        .on_conflict_do_update(index_elements=["id"], set_={"unsubscribed_at": None})
    )


async def unsubscribe(session: AsyncSession, user_ids: list[int]) -> None:
    await session.execute(
        update(User)
        .where(User.id.in_(user_ids), User.unsubscribed_at.is_(None))
        .values(unsubscribed_at=func.now())
    )


async def users_to_notify(session: AsyncSession, digest_date: date) -> list[int]:
    """Подписчики, которым о выпуске за эту дату ещё не сообщали."""
    stmt = (
        select(User.id)
        .where(User.unsubscribed_at.is_(None), User.notified_date.is_distinct_from(digest_date))
        .order_by(User.created_at, User.id)
    )
    return list(await session.scalars(stmt))


async def mark_notified(session: AsyncSession, user_ids: list[int], digest_date: date) -> None:
    await session.execute(
        update(User).where(User.id.in_(user_ids)).values(notified_date=digest_date)
    )


async def list_dates(
    session: AsyncSession, user_id: int, limit: int, offset: int
) -> list[tuple[date, int, int]]:
    """Даты выпусков (свежие сверху) с (всего, непросмотрено-у-пользователя)."""
    stmt = (
        select(
            Post.digest_date,
            func.count(Post.id).label("total"),
            func.count().filter(UserPost.viewed_at.is_(None)).label("unviewed"),
        )
        .select_from(Post)
        .outerjoin(
            UserPost,
            and_(UserPost.post_id == Post.id, UserPost.user_id == user_id),
        )
        .group_by(Post.digest_date)
        .order_by(Post.digest_date.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = await session.execute(stmt)
    return [(r.digest_date, r.total, r.unviewed) for r in rows]


async def count_dates(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count(distinct(Post.digest_date)))) or 0)


async def get_posts_for_date(session: AsyncSession, digest_date: date) -> list[Post]:
    stmt = select(Post).where(Post.digest_date == digest_date).order_by(Post.position)
    return list(await session.scalars(stmt))


async def hn_ids_since(session: AsyncSession, since: date) -> set[str]:
    """hn_id всех историй, опубликованных начиная с даты `since` (антидубли)."""
    return set(await session.scalars(select(Post.hn_id).where(Post.digest_date >= since)))


async def latest_date(session: AsyncSession) -> date | None:
    return await session.scalar(select(func.max(Post.digest_date)))


async def _viewed_ids(session: AsyncSession, user_id: int, post_ids: list[int]) -> set[int]:
    if not post_ids:
        return set()
    stmt = select(UserPost.post_id).where(
        UserPost.user_id == user_id,
        UserPost.post_id.in_(post_ids),
        UserPost.viewed_at.is_not(None),
    )
    return set(await session.scalars(stmt))


async def first_unviewed_index(session: AsyncSession, user_id: int, digest_date: date) -> int:
    """Индекс первого непросмотренного поста дня; 0, если всё просмотрено/пусто."""
    posts = await get_posts_for_date(session, digest_date)
    if not posts:
        return 0
    viewed = await _viewed_ids(session, user_id, [p.id for p in posts])
    for i, p in enumerate(posts):
        if p.id not in viewed:
            return i
    return 0


async def get_post(session: AsyncSession, post_id: int) -> Post | None:
    return await session.get(Post, post_id)


async def get_state(session: AsyncSession, user_id: int, post_id: int) -> tuple[bool, bool]:
    """Возвращает (просмотрено, сохранено) для пары пользователь–пост."""
    up = await session.get(UserPost, (user_id, post_id))
    if up is None:
        return (False, False)
    return (up.viewed_at is not None, up.saved_at is not None)


async def mark_viewed(session: AsyncSession, user_id: int, post_id: int) -> bool:
    """Помечает просмотренным. True — если это первый просмотр (для бейджа 🆕)."""
    # Одним запросом: два быстрых нажатия приходят параллельно, и схема
    # «прочитать, потом вставить» упала бы на первичном ключе.
    stmt = (
        pg_insert(UserPost)
        .values(user_id=user_id, post_id=post_id, viewed_at=func.now())
        .on_conflict_do_update(
            index_elements=["user_id", "post_id"],
            set_={"viewed_at": func.now()},
            where=UserPost.viewed_at.is_(None),
        )
        .returning(UserPost.post_id)
    )
    return await session.scalar(stmt) is not None


async def toggle_saved(session: AsyncSession, user_id: int, post_id: int) -> bool:
    """Переключает сохранение. Возвращает новое состояние (True — сохранено)."""
    stmt = (
        pg_insert(UserPost)
        .values(user_id=user_id, post_id=post_id, saved_at=func.now())
        .on_conflict_do_update(
            index_elements=["user_id", "post_id"],
            set_={"saved_at": case((UserPost.saved_at.is_(None), func.now()), else_=None)},
        )
        .returning(UserPost.saved_at)
    )
    return await session.scalar(stmt) is not None


async def list_saved(session: AsyncSession, user_id: int, limit: int, offset: int) -> list[Post]:
    """Сохранённые пользователем посты, свежесохранённые сверху."""
    stmt = (
        select(Post)
        .join(UserPost, and_(UserPost.post_id == Post.id, UserPost.user_id == user_id))
        .where(UserPost.saved_at.is_not(None))
        .order_by(UserPost.saved_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(await session.scalars(stmt))


async def count_saved(session: AsyncSession, user_id: int) -> int:
    stmt = (
        select(func.count())
        .select_from(UserPost)
        .where(UserPost.user_id == user_id, UserPost.saved_at.is_not(None))
    )
    return int(await session.scalar(stmt) or 0)
