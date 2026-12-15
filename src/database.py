from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    inspect,
    select,
)
from sqlalchemy.ext.asyncio import (
    AsyncAttrs,
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    selectinload,
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Base(AsyncAttrs, DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tg_id: Mapped[int] = mapped_column(Integer, unique=True, index=True)
    tg_username: Mapped[str | None] = mapped_column(String, nullable=True)
    tg_name: Mapped[str] = mapped_column(String)
    is_chat_member: Mapped[bool] = mapped_column(Boolean, default=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        onupdate=_utcnow,
    )

    subscription: Mapped[Subscription | None] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_tg_id: Mapped[int] = mapped_column(ForeignKey("users.tg_id", ondelete="CASCADE"), unique=True)
    remnawave_id: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)
    legacy_uuid: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    username: Mapped[str] = mapped_column(String, unique=True)
    path: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=_utcnow,
        onupdate=_utcnow,
    )

    user: Mapped[User] = relationship(back_populates="subscription")


class Database:
    def __init__(self, path: str) -> None:
        db_path = Path(path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._engine: AsyncEngine = create_async_engine(
            f"sqlite+aiosqlite:///{db_path}",
            future=True,
        )
        self._session_factory = async_sessionmaker(
            self._engine,
            expire_on_commit=False,
        )

    async def initialize(self) -> None:
        async with self._engine.begin() as connection:
            # Explicit BEGIN makes SQLite DDL and data copying one atomic migration.
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            await connection.run_sync(self._migrate_subscriptions)
            await connection.run_sync(Base.metadata.create_all)

    @staticmethod
    def _migrate_subscriptions(connection) -> None:
        inspector = inspect(connection)
        if not inspector.has_table("subscriptions"):
            return
        columns = {column["name"] for column in inspector.get_columns("subscriptions")}
        if "uuid" not in columns:
            return
        # Rebuild because the old UUID column is NOT NULL. Retain it for reference,
        # but resolve the new numeric ID through the panel, never by conversion.
        metadata = MetaData()
        User.__table__.to_metadata(metadata)
        migrated = Subscription.__table__.to_metadata(metadata, name="subscriptions_v3")
        migrated.create(connection)
        connection.exec_driver_sql(
            "INSERT INTO subscriptions_v3 "
            "(id, user_tg_id, legacy_uuid, username, path, created_at, updated_at) "
            "SELECT id, user_tg_id, uuid, username, path, created_at, updated_at "
            "FROM subscriptions"
        )
        connection.exec_driver_sql("DROP TABLE subscriptions")
        connection.exec_driver_sql("ALTER TABLE subscriptions_v3 RENAME TO subscriptions")

    async def upsert_user(
        self,
        *,
        tg_id: int,
        tg_username: str | None,
        tg_name: str,
        is_chat_member: bool,
        is_admin: bool,
    ) -> User:
        async with self._session_factory() as session:
            user = await session.scalar(select(User).where(User.tg_id == tg_id))
            if user is None:
                user = User(
                    tg_id=tg_id,
                    tg_username=tg_username,
                    tg_name=tg_name,
                    is_chat_member=is_chat_member,
                    is_admin=is_admin,
                )
                session.add(user)
            else:
                user.tg_username = tg_username
                user.tg_name = tg_name
                user.is_chat_member = is_chat_member
                user.is_admin = is_admin
                user.updated_at = _utcnow()
            await session.commit()
            return user

    async def get_subscription_by_tg_id(self, tg_id: int) -> Subscription | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(Subscription).where(Subscription.user_tg_id == tg_id)
            )

    async def list_users_with_subscriptions(self) -> list[User]:
        async with self._session_factory() as session:
            users = await session.scalars(
                select(User)
                .join(Subscription)
                .options(selectinload(User.subscription))
            )
            return list(users)

    async def list_chat_member_ids(self) -> list[int]:
        async with self._session_factory() as session:
            ids = await session.scalars(select(User.tg_id).where(User.is_chat_member.is_(True)))
            return list(ids)

    async def upsert_subscription(
        self,
        *,
        user_tg_id: int,
        remnawave_id: int,
        username: str,
        path: str,
    ) -> Subscription:
        async with self._session_factory() as session:
            subscription = await session.scalar(
                select(Subscription).where(Subscription.user_tg_id == user_tg_id)
            )
            if subscription is None:
                subscription = Subscription(
                    user_tg_id=user_tg_id,
                    remnawave_id=remnawave_id,
                    username=username,
                    path=path,
                )
                session.add(subscription)
            else:
                subscription.remnawave_id = remnawave_id
                subscription.username = username
                subscription.path = path
                subscription.updated_at = _utcnow()
            await session.commit()
            return subscription

    async def delete_subscription_by_tg_id(self, tg_id: int) -> bool:
        async with self._session_factory() as session:
            subscription = await session.scalar(
                select(Subscription).where(Subscription.user_tg_id == tg_id)
            )
            if subscription is None:
                return False
            await session.delete(subscription)
            await session.commit()
            return True

    async def set_user_chat_member(self, tg_id: int, is_chat_member: bool) -> bool:
        async with self._session_factory() as session:
            user = await session.scalar(select(User).where(User.tg_id == tg_id))
            if user is None:
                return False
            user.is_chat_member = is_chat_member
            user.updated_at = _utcnow()
            await session.commit()
            return True

    async def close(self) -> None:
        await self._engine.dispose()
