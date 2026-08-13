"""
宇泽 启动脚本（Windows 兼容）
在导入任何模块之前设置 SelectorEventLoop，解决 psycopg/asyncpg 的 ProactorEventLoop 兼容性问题
"""
import sys

if sys.platform == "win32":
    import asyncio
    import selectors
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import uvicorn
from app.config import settings

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=settings.app_port,
        reload=settings.debug,
    )