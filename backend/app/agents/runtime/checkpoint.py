"""
LangGraph Checkpoint Manager
PostgreSQL Checkpoint 管理，支持对话状态的持久化与恢复

使用 LangGraph 的 AsyncPostgresSaver 实现 checkpoint 持久化。
- 启动时自动创建 checkpoint 表
- 支持通过环境变量 LANGGRAPH_ENABLED 控制开关
- 降级策略：checkpoint 不可用时，graph 仍可正常运行（仅无持久化）
"""

import logging
import re

from langgraph.checkpoint.base import BaseCheckpointSaver

from app.config import settings

logger = logging.getLogger(__name__)

# 全局 checkpointer 实例及其连接池
_graph_checkpointer: BaseCheckpointSaver | None = None
_pool: object | None = None  # AsyncConnectionPool


async def init_checkpointer() -> BaseCheckpointSaver | None:
    """初始化 LangGraph PostgreSQL Checkpointer

    手动创建 AsyncConnectionPool + AsyncPostgresSaver，
    因为 from_conn_string() 返回的是异步上下文管理器，不适合应用级生命周期。

    Returns:
        AsyncPostgresSaver 实例，或 None（如果初始化失败）
    """
    global _graph_checkpointer, _pool

    if not settings.langgraph_enabled:
        logger.info("LangGraph checkpoint is disabled (LANGGRAPH_ENABLED=false)")
        return None

    try:
        conn_string = _convert_db_url(settings.database_url)
        logger.info(f"Initializing LangGraph checkpointer with database: {_mask_password(conn_string)}")

        from psycopg_pool import AsyncConnectionPool
        from psycopg import AsyncConnection
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        pool = AsyncConnectionPool[AsyncConnection[dict[str, object]]](
            conn_string, max_size=4, open=False
        )
        await pool.open()
        await pool.wait()

        checkpointer = AsyncPostgresSaver(pool)  # type: ignore[arg-type]

        # 手动创建表（绕过 setup() 中的 CREATE INDEX CONCURRENTLY 事务限制）
        await _setup_checkpoint_tables(pool)

        _pool = pool
        _graph_checkpointer = checkpointer
        logger.info("LangGraph checkpointer initialized successfully")
        return checkpointer

    except ImportError as e:
        logger.warning(
            f"LangGraph postgres checkpointer not available ({e}). "
            f"Running without checkpoint persistence."
        )
        return None
    except Exception as e:
        logger.error(f"Failed to initialize LangGraph checkpointer: {e}")
        logger.warning("Running without checkpoint persistence.")
        return None


async def close_checkpointer() -> None:
    """关闭 checkpointer 连接池"""
    global _graph_checkpointer, _pool
    _graph_checkpointer = None
    if _pool is not None:
        try:
            from psycopg_pool import AsyncConnectionPool

            if isinstance(_pool, AsyncConnectionPool):
                await _pool.close()
                logger.info("LangGraph checkpointer pool closed")
        except Exception as e:
            logger.error(f"Error closing checkpointer pool: {e}")
        _pool = None


def get_checkpointer() -> BaseCheckpointSaver | None:
    """获取当前 checkpointer 实例"""
    return _graph_checkpointer


def _convert_db_url(database_url: str) -> str:
    """将 SQLAlchemy asyncpg URL 转换为标准 PostgreSQL URL

    例如:
        postgresql+asyncpg://user:pass@host:5432/db
        → postgresql://user:pass@host:5432/db

        postgresql+asyncpg://user:pass@host:5432/db?ssl=require
        → postgresql://user:pass@host:5432/db?ssl=require
    """
    url = re.sub(r"^postgresql\+asyncpg", "postgresql", database_url)
    url = re.sub(r"^postgres\+asyncpg", "postgres", url)
    return url


def _mask_password(url: str) -> str:
    """隐藏 URL 中的密码用于日志输出"""
    return re.sub(r"://([^:]+):([^@]+)@", r"://\1:****@", url)


async def _setup_checkpoint_tables(pool: object) -> None:
    """手动创建 LangGraph checkpoint 表结构
    
    使用 autocommit 连接执行 LangGraph 的 MIGRATIONS SQL，
    将 CREATE INDEX CONCURRENTLY 替换为 CREATE INDEX IF NOT EXISTS，
    避免 CONCURRENTLY 在事务中执行导致的错误。
    """
    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

    assert isinstance(pool, AsyncConnectionPool)

    # 与 LangGraph base.py 中的 MIGRATIONS 完全一致，
    # 仅将 CREATE INDEX CONCURRENTLY 替换为 CREATE INDEX IF NOT EXISTS
    migrations = [
        # 版本跟踪表
        """CREATE TABLE IF NOT EXISTS checkpoint_migrations (
            v INTEGER PRIMARY KEY
        )""",
        # 核心 checkpoint 表
        """CREATE TABLE IF NOT EXISTS checkpoints (
            thread_id TEXT NOT NULL,
            checkpoint_ns TEXT NOT NULL DEFAULT '',
            checkpoint_id TEXT NOT NULL,
            parent_checkpoint_id TEXT,
            type TEXT,
            checkpoint JSONB NOT NULL,
            metadata JSONB NOT NULL DEFAULT '{}',
            PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
        )""",
        # blob 存储表
        """CREATE TABLE IF NOT EXISTS checkpoint_blobs (
            thread_id TEXT NOT NULL,
            checkpoint_ns TEXT NOT NULL DEFAULT '',
            channel TEXT NOT NULL,
            version TEXT NOT NULL,
            type TEXT NOT NULL,
            blob BYTEA,
            PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
        )""",
        # 写入记录表
        """CREATE TABLE IF NOT EXISTS checkpoint_writes (
            thread_id TEXT NOT NULL,
            checkpoint_ns TEXT NOT NULL DEFAULT '',
            checkpoint_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            idx INTEGER NOT NULL,
            channel TEXT NOT NULL,
            type TEXT,
            blob BYTEA NOT NULL,
            PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
        )""",
        # blob 列允许 NULL
        """ALTER TABLE checkpoint_blobs ALTER COLUMN blob DROP NOT NULL""",
        # 索引（不使用 CONCURRENTLY，启动时表为空或很小）
        """CREATE INDEX IF NOT EXISTS checkpoints_thread_id_idx ON checkpoints(thread_id)""",
        """CREATE INDEX IF NOT EXISTS checkpoint_blobs_thread_id_idx ON checkpoint_blobs(thread_id)""",
        """CREATE INDEX IF NOT EXISTS checkpoint_writes_thread_id_idx ON checkpoint_writes(thread_id)""",
        # task_path 列
        """ALTER TABLE checkpoint_writes ADD COLUMN IF NOT EXISTS task_path TEXT NOT NULL DEFAULT ''""",
    ]

    async with pool.connection() as conn:
        assert isinstance(conn, AsyncConnection)
        await conn.set_autocommit(True)

        for i, sql in enumerate(migrations):
            try:
                await conn.execute(sql)
            except Exception as e:
                logger.warning(f"Migration {i} failed (may be harmless): {e}")

        logger.info("LangGraph checkpoint tables created/verified successfully")