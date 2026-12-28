"""Runs synchronous upstream libraries without freezing the server.

borsapy and yfinance are synchronous: `ticker.info` waits on HTTP, `ticker.history()`
on a websocket. Called straight from an `async def` they stop the event loop, and with
it every other client of the process — not just the caller. One five-ticker `get_quote`
held the loop for over a minute, during which claude.ai could not even complete its
handshake.

An `async def` with no `await` in it is the shape to look for. Write the function as a
plain `def` and decorate it with `@offloaded`; callers keep awaiting it.
"""
import asyncio
import contextvars
import functools
import threading
from concurrent.futures import ThreadPoolExecutor

# A dedicated pool, not asyncio's default one. The default is min(32, cpu+4) — six
# threads on a two-core host — and asyncio resolves DNS on it, so a handful of slow
# upstream calls there would stall the async httpx providers as well.
MAX_WORKERS = 16
_EXECUTOR = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="borsa-blocking")


async def run_blocking(fn, *args, **kwargs):
    """Await a synchronous call on the blocking pool."""
    context = contextvars.copy_context()
    call = functools.partial(context.run, fn, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(_EXECUTOR, call)


def offloaded(fn):
    """Turn a synchronous function into a coroutine function that runs on the pool."""
    if asyncio.iscoroutinefunction(fn):
        raise TypeError(f"{fn.__qualname__} is async; @offloaded takes a plain def")

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        return await run_blocking(fn, *args, **kwargs)

    return wrapper


_KAP_LOOKUP_LOCK = threading.Lock()
_KAP_LOOKUP_WAIT_SECONDS = 25  # just over borsapy's own 20s timeout for this request


def serialize_kap_member_lookup():
    """Make borsapy's shared KAP ticker map safe to refresh from several threads.

    `KAPProvider.get_member_oid` refills its map in place: it assigns an empty dict,
    then populates it. If two threads refresh together, a third can see the emptied map
    stamped as fresh and report that a listed company does not exist. The wait is
    bounded so that a dead KAP cannot queue up the whole pool.
    """
    from borsapy._providers.kap import KAPProvider

    original = KAPProvider.get_member_oid
    if getattr(original, "_serialized", False):
        return

    @functools.wraps(original)
    def get_member_oid(self, symbol):
        acquired = _KAP_LOOKUP_LOCK.acquire(timeout=_KAP_LOOKUP_WAIT_SECONDS)
        try:
            return original(self, symbol)
        finally:
            if acquired:
                _KAP_LOOKUP_LOCK.release()

    get_member_oid._serialized = True
    KAPProvider.get_member_oid = get_member_oid
