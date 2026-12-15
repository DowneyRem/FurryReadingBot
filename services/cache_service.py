"""HTTP 请求缓存接线：infra.http → storage.fetch_cache。

`infra.http` 只认 `JsonCache` 协议，不 import `storage`；
启动时调一次 `install_fetch_cache()` 把持久化缓存接上去。
"""

from __future__ import annotations

from infra.http import set_json_cache
from storage.fetch_cache import get_fetch_cache, peek_fetch_cache


def install_fetch_cache() -> None:
	"""把 HTTP JSON 请求缓存接到 data/fetch_cache.json（进程启动调用一次）。"""
	set_json_cache(get_fetch_cache, peeker=peek_fetch_cache)
