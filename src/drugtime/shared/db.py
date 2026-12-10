from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from functools import lru_cache
from typing import Any

from sqlalchemy import Connection, Engine, create_engine

from drugtime.shared.config import get_settings


@lru_cache
def get_engine() -> Engine:
    return create_engine(get_settings().database_url, pool_pre_ping=True)


class SqlUnitOfWork:
    """Một transaction. Mọi module ghi trong cùng một UoW thì cùng commit/rollback."""

    def __init__(self, connection: Connection) -> None:
        self._connection = connection
        self._after_commit: list[Callable[[], None]] = []

    @property
    def connection(self) -> Connection:
        return self._connection

    def after_commit(self, fn: Callable[[], None]) -> None:
        """Đăng ký tác vụ chạy một lần sau khi transaction commit thành công."""
        self._after_commit.append(fn)


def post_commit(uow: Any, fn: Callable[[], None]) -> None:
    """Gắn callback sau commit nếu là `SqlUnitOfWork`; chạy ngay với fake UoW trong unit test."""
    if isinstance(uow, SqlUnitOfWork):
        uow.after_commit(fn)
    else:
        fn()


@contextmanager
def unit_of_work() -> Iterator[SqlUnitOfWork]:
    with get_engine().begin() as conn:  # commit khi thoát bình thường, rollback khi có lỗi
        uow = SqlUnitOfWork(conn)
        yield uow
    for fn in uow._after_commit:
        fn()


@contextmanager
def pinned_session() -> Iterator[Callable[[], AbstractContextManager[SqlUnitOfWork]]]:
    """Giữ một DB connection duy nhất xuyên nhiều transaction (dùng cho session advisory lock)."""
    with get_engine().connect() as conn:

        @contextmanager
        def session_uow() -> Iterator[SqlUnitOfWork]:
            with conn.begin():
                uow = SqlUnitOfWork(conn)
                yield uow
            for fn in uow._after_commit:
                fn()

        yield session_uow


def get_uow() -> Iterator[SqlUnitOfWork]:
    """FastAPI dependency: mỗi request một transaction."""
    with unit_of_work() as uow:
        yield uow
