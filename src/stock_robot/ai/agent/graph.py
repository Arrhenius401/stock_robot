"""ReAct 共享的 checkpoint 连接管理。"""
import logging
from typing import Any

from stock_robot.core.paths import project_state_dir, runtime_path

logger = logging.getLogger(__name__)
DEFAULT_CHECKPOINT_DIR = runtime_path(project_state_dir(), "langgraph_checkpoints.sqlite", writable=True)


def create_checkpointer(persist_dir: str | None) -> Any:
    """AsyncSqliteSaver 持久化；初始化失败降级 MemorySaver

    langgraph-checkpoint-sqlite 3.x 中同步 SqliteSaver 不支持异步方法
    （ainvoke 抛 NotImplementedError），必须用 AsyncSqliteSaver；
    from_conn_string 是 async 上下文管理器不能直接作为 saver 返回，改为
    自建 aiosqlite 连接传入 AsyncSqliteSaver(conn)。aiosqlite.connect
    同步返回惰性启动的连接代理（setup() 时 await 启动），但构造函数需要
    运行中的事件循环（asyncio.get_running_loop）——ReActExecutor.run
    在 async 执行路径中调用，前提满足；无事件
    循环时降级 MemorySaver。连接由调用方负责显式关闭（close_checkpointer）：
    aiosqlite 连接不会被 GC 回收，事件循环关闭时其工作线程会报错退出。
    """
    if persist_dir is None:
        from langgraph.checkpoint.memory import MemorySaver
        return MemorySaver()
    try:
        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        conn = aiosqlite.connect(str(persist_dir))
        return AsyncSqliteSaver(conn)
    except Exception as e:  # noqa: BLE001 — checkpointer 失败降级内存
        logger.warning("AsyncSqliteSaver 初始化失败 (%s)，降级 MemorySaver", e)
        from langgraph.checkpoint.memory import MemorySaver
        return MemorySaver()


async def close_checkpointer(graph) -> None:
    """显式关闭 checkpointer 连接（aiosqlite 连接不会被 GC 关闭）

    在 ReAct 执行结束后调用；MemorySaver 无 conn 属性，安全跳过。
    """
    saver = getattr(graph, "checkpointer", None)
    conn = getattr(saver, "conn", None)
    if conn is None:
        return
    try:
        await conn.close()
    except Exception:  # noqa: BLE001 — 关闭失败不影响执行结果
        logger.debug("关闭 checkpointer 连接失败")
