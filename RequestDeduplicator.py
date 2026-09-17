import asyncio
import threading
from typing import Callable, Any


class RequestDeduplicator:
    """
    Prevent identical in-flight requests from running twice in this process.
    Cross-replica dedup for merges is handled separately via Redis locks.
    """

    def __init__(self):
        self._active_requests = {}
        self._lock = threading.Lock()

    async def get_or_execute(self, key: str, coroutine_func: Callable, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        created = False
        with self._lock:
            future = self._active_requests.get(key)
            if future is None:
                future = loop.create_task(coroutine_func(*args, **kwargs))
                self._active_requests[key] = future
                created = True
                print(f"[DEDUP] Creating new request: {key}")
            else:
                print(f"[DEDUP] Waiting for existing request: {key}")

        try:
            return await future
        finally:
            if created:
                with self._lock:
                    self._active_requests.pop(key, None)
