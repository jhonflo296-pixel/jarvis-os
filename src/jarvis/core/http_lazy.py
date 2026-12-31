from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any


class LazyHttpxClient:
    """Thread-safe lazy proxy around httpx.Client to avoid loading Windows SSL stores at startup."""

    def __init__(self, factory: Callable[[], Any]) -> None:
        self._factory = factory
        self._client: Any = None
        self._lock = threading.Lock()

    @property
    def is_initialized(self) -> bool:
        return self._client is not None

    def _ensure(self) -> Any:
        client = self._client
        if client is None:
            with self._lock:
                client = self._client
                if client is None:
                    client = self._factory()
                    self._client = client
        return client

    def get(self, *args: Any, **kwargs: Any) -> Any:
        return self._ensure().get(*args, **kwargs)

    def post(self, *args: Any, **kwargs: Any) -> Any:
        return self._ensure().post(*args, **kwargs)

    def put(self, *args: Any, **kwargs: Any) -> Any:
        return self._ensure().put(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> Any:
        return self._ensure().delete(*args, **kwargs)

    def patch(self, *args: Any, **kwargs: Any) -> Any:
        return self._ensure().patch(*args, **kwargs)

    def head(self, *args: Any, **kwargs: Any) -> Any:
        return self._ensure().head(*args, **kwargs)

    def request(self, *args: Any, **kwargs: Any) -> Any:
        return self._ensure().request(*args, **kwargs)

    def stream(self, *args: Any, **kwargs: Any) -> Any:
        return self._ensure().stream(*args, **kwargs)

    def close(self) -> None:
        with self._lock:
            client = self._client
            self._client = None
        if client is not None and hasattr(client, "close"):
            client.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ensure(), name)
