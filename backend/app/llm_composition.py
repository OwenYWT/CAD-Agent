"""Application composition: inject persistent observation into the Provider port."""
from contextlib import asynccontextmanager
from contextvars import ContextVar


_worker_pool = ContextVar("worker_llm_pool", default=None)


@asynccontextmanager
async def worker_llm_pool(settings):
    """Share the SDK transport within this worker's event loop, including its child tasks."""
    pool = {"configuration": settings, "client": None}
    token = _worker_pool.set(pool)
    try:
        yield
    finally:
        _worker_pool.reset(token)
        if pool["client"] is not None:
            await pool["client"].close()


def create_llm_client(settings):
    from app.llm import create_llm_client as build_adapter
    from app.services import llm_usage
    pool = _worker_pool.get()
    if pool is None or pool["configuration"] is not settings:
        return build_adapter(settings, sink=llm_usage)
    if pool["client"] is None:
        pool["client"] = build_adapter(settings, sink=llm_usage)
    return pool["client"]
