import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

from fastapi import Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from ..core.env import Environment, get_env

logger = logging.getLogger(__name__)


class DBConnectionManager:
    """
    SQLAlchemy / SQLModel Async Engine and Session Manager for PostgreSQL database.
    """

    def __init__(self, env: Environment):
        self.env = env
        self.engine: Optional[AsyncEngine] = None
        self.session_maker: Optional[async_sessionmaker[AsyncSession]] = None
        self._lock = asyncio.Lock()

    def _get_engine_url_and_connect_args(self) -> Tuple[str, Dict[str, Any]]:
        """
        Construct postgresql+asyncpg URL and connect_args (handling sslmode for asyncpg).
        """
        connect_args: Dict[str, Any] = {}

        if self.env.database_url:
            raw_url = self.env.database_url.strip()
            if raw_url.startswith("postgres://"):
                raw_url = "postgresql+asyncpg://" + raw_url[len("postgres://"):]
            elif raw_url.startswith("postgresql://"):
                raw_url = "postgresql+asyncpg://" + raw_url[len("postgresql://"):]

            parsed = urlparse(raw_url)
            query_params = parse_qs(parsed.query, keep_blank_values=True)

            sslmode_vals = query_params.pop("sslmode", None)
            if sslmode_vals:
                sslmode = sslmode_vals[0].lower()
                if sslmode == "disable":
                    connect_args["ssl"] = False
                else:
                    connect_args["ssl"] = sslmode

            new_query = urlencode(query_params, doseq=True)
            clean_url = urlunparse(parsed._replace(query=new_query))
        else:
            clean_url = (
                f"postgresql+asyncpg://{self.env.db_user}:{self.env.db_password}"
                f"@{self.env.db_host}:{self.env.db_port}/{self.env.db_name}"
            )

        if "ssl" not in connect_args and self.env.db_ssl:
            ssl_val = self.env.db_ssl.strip().lower()
            connect_args["ssl"] = False if ssl_val == "disable" else ssl_val

        return clean_url, connect_args

    def get_database_url(self) -> str:
        """Construct postgresql+asyncpg URL for SQLAlchemy/SQLModel."""
        url, _ = self._get_engine_url_and_connect_args()
        return url

    async def ensure_database_exists(self):
        """Create PostgreSQL database if it does not exist (when using host/port/name)."""
        if self.env.database_url or not self.env.db_name:
            return
        if self.env.db_name in ("postgres", "defaultdb"):
            return

        _, connect_args = self._get_engine_url_and_connect_args()
        server_url = (
            f"postgresql+asyncpg://{self.env.db_user}:{self.env.db_password}"
            f"@{self.env.db_host}:{self.env.db_port}/postgres"
        )
        try:
            temp_engine = create_async_engine(
                server_url,
                isolation_level="AUTOCOMMIT",
                connect_args=connect_args,
            )
            async with temp_engine.connect() as conn:
                res = await conn.execute(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": self.env.db_name},
                )
                if res.scalar() is None:
                    safe_name = self.env.db_name.replace('"', '""')
                    await conn.execute(text(f'CREATE DATABASE "{safe_name}"'))
            await temp_engine.dispose()
        except Exception as e:
            logger.warning(f"Could not auto-create database `{self.env.db_name}`: {e}")

    async def initialize(self) -> AsyncEngine:
        """Create SQLAlchemy/SQLModel AsyncEngine and async_sessionmaker."""
        if self.engine is None:
            async with self._lock:
                if self.engine is None:
                    await self.ensure_database_exists()
                    db_url, connect_args = self._get_engine_url_and_connect_args()
                    self.engine = create_async_engine(
                        db_url,
                        echo=False,
                        pool_size=10,
                        max_overflow=20,
                        pool_recycle=3600,
                        connect_args=connect_args,
                    )
                    self.session_maker = async_sessionmaker(
                        bind=self.engine,
                        class_=AsyncSession,
                        expire_on_commit=False,
                        autoflush=False,
                    )
                    logger.info("SQLAlchemy/SQLModel AsyncEngine & sessionmaker created successfully")
        return self.engine

    async def create_db_and_tables(self):
        """Ensure all registered SQLModel tables are loaded and created in the database."""
        # Dynamically import models to register them in SQLModel metadata without circular import
        import src.core.models  # noqa: F401

        if self.engine is None:
            await self.initialize()
        assert self.engine is not None, "Engine should not be None"
        async with self.engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        logger.info("All SQLModel database tables created successfully")

    async def get_session(self) -> AsyncSession:
        """Create a new AsyncSession."""
        if self.session_maker is None:
            await self.initialize()
        # pyrefly: ignore [not-callable]
        return self.session_maker()

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        """Context manager yielding an AsyncSession with automatic transaction cleanup."""
        sess = await self.get_session()
        try:
            yield sess
        except Exception:
            await sess.rollback()
            raise
        finally:
            await sess.close()

    async def close(self):
        """Dispose of the engine connection pool."""
        if self.engine:
            await self.engine.dispose()
            self.engine = None
            self.session_maker = None
            logger.info("SQLAlchemy/SQLModel AsyncEngine disposed")


# Singleton instance
_db_manager: Optional[DBConnectionManager] = None


def get_db_manager(env: Optional[Environment] = Depends(get_env)) -> DBConnectionManager:
    global _db_manager
    if _db_manager is None:
        if env is None or not isinstance(env, Environment):
            from ..core.env import get_env as _fetch_env
            env = _fetch_env()
        _db_manager = DBConnectionManager(env)
    return _db_manager


# Alias for backward compatibility
get_mysql_manager = get_db_manager


async def get_async_session(
    manager: DBConnectionManager = Depends(get_db_manager),
) -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency function that yields an instance of AsyncSession per request."""
    async with manager.session() as session:
        yield session


# Alias for backward compatibility
get_db_session = get_async_session


async def create_db_and_tables():
    """Module-level function to create all registered SQLModel tables."""
    manager = get_db_manager()
    await manager.create_db_and_tables()


async def startup_db():
    """Initialize PostgreSQL AsyncEngine and create database tables on startup."""
    env = Environment()
    manager = get_db_manager(env)
    await manager.initialize()
    await manager.create_db_and_tables()


async def shutdown_db():
    """Close PostgreSQL AsyncEngine on shutdown."""
    global _db_manager
    if _db_manager:
        await _db_manager.close()
        _db_manager = None
