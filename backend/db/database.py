"""数据库连接、会话工厂与初始化建表。

SQLite 单机零部署，8 张表由 ORM 自动创建；WAL 模式保证后台分析线程
与 API 读取可以并发。生产环境把 DATABASE_URL 换成 PostgreSQL 即可。
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm import sessionmaker

from backend.config import DATA_DIR, settings
from backend.db.models import Base

DATA_DIR.mkdir(parents=True, exist_ok=True)

engine = create_engine(
    settings.resolved_database_url,
    connect_args={"check_same_thread": False, "timeout": 30},
    pool_pre_ping=True,
    future=True,
)

SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False,
    expire_on_commit=False,
    class_=OrmSession,
)


@event.listens_for(engine, "connect")
def _sqlite_pragmas(dbapi_connection, _connection_record) -> None:  # pragma: no cover
    """打开外键约束与 WAL，保证 8 张表的引用关系真的生效。"""
    try:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()
    except Exception:
        # 非 SQLite 后端（如 PostgreSQL）忽略
        pass


def init_db() -> None:
    """初始化建表：幂等，可反复调用。"""
    Base.metadata.create_all(bind=engine)


def get_db() -> Iterator[OrmSession]:
    """FastAPI 依赖注入。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[OrmSession]:
    """后台线程使用的事务上下文。"""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
