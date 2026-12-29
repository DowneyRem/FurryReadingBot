"""Web API 用的异步 GET。不落盘缓存。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx


logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30
RETRY_ATTEMPTS = 3
RETRY_DELAY = 1.0
_clients: dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}


class HttpError(Exception):
	def __init__(self, url: str, status: int | None = None) -> None:
		self.url = url
		self.status = status
		super().__init__(f"请求失败（{status or '无响应'}）：{url}")


def drop_cached_json(url: str) -> bool:
	"""这里没有请求缓存。保留这个函数，是为了和 Web 客户端的调用点对齐。"""
	return False


def _client() -> httpx.AsyncClient:
	loop = asyncio.get_running_loop()
	client = _clients.get(loop)
	if client is None or client.is_closed:
		client = httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, follow_redirects=True)
		_clients[loop] = client
	return client


def _retryable(status: int, *, retry_on_429: bool) -> bool:
	if status == 429:
		return retry_on_429
	return status >= 500


async def _request(
	url: str,
	headers: dict | None = None,
	*,
	retry_on_429: bool = True,
	as_json: bool = True,
) -> Any:
	status: int | None = None
	for attempt in range(1, RETRY_ATTEMPTS + 1):
		try:
			response = await _client().get(url, headers=headers)
			status = response.status_code
			if status < 400:
				return response.json() if as_json else response.text
			if not _retryable(status, retry_on_429=retry_on_429):
				raise HttpError(url, status)
		except HttpError:
			raise
		except (httpx.HTTPError, asyncio.TimeoutError) as exc:
			status = None
			logger.warning("请求失败（第 %d 次）：%s，原因：%s", attempt, url, exc)
		else:
			logger.warning("请求失败（第 %d 次）：%s，状态：%s", attempt, url, status)
		if attempt < RETRY_ATTEMPTS:
			await asyncio.sleep(RETRY_DELAY * attempt)
	raise HttpError(url, status)


async def get_json(
	url: str,
	headers: dict | None = None,
	*,
	retry_on_429: bool = True,
	use_cache: bool = True,
) -> Any:
	del use_cache
	return await _request(url, headers=headers, retry_on_429=retry_on_429, as_json=True)


async def get_text(
	url: str,
	headers: dict | None = None,
	*,
	retry_on_429: bool = True,
) -> str:
	return await _request(url, headers=headers, retry_on_429=retry_on_429, as_json=False)
