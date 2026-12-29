"""发出去的 Bot API 请求遇到短时断线时重试。

``Application`` 有两条连接：拉更新的 ``getUpdates`` 由 python-telegram-bot
的轮询循环重试；回复、编辑、上传和下载文件走另一条。这里只包第二条。
长轮询一次要等十几秒，再在请求层重试会把超时放大。

``BadRequest`` 在 PTB 里是 ``NetworkError`` 的子类（例如「Message is not modified」），
不能重试。只认传输失败：``type`` 正好是 ``NetworkError``（502、握手失败），
以及 ``TimedOut``。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

from telegram.error import NetworkError, TelegramError, TimedOut
from telegram.request import HTTPXRequest


logger = logging.getLogger(__name__)

# 第一次失败等 1 秒，第二次等 2 秒；第三次仍失败就把原异常抛回去
RETRY_DELAYS = (1.0, 2.0)

T = TypeVar("T")


def is_transient_network_error(error: BaseException) -> bool:
	"""传输层短时失败才重试。业务拒绝（BadRequest 等）原样抛出。"""
	return isinstance(error, TimedOut) or type(error) is NetworkError


async def call_with_network_retry(
		action: Callable[[], Awaitable[T]],
		*,
		delays: tuple[float, ...] | None = None) -> T:
	"""对同一次请求最多再试 ``len(delays)`` 次。每次都重新调用 ``action``。"""
	waits = RETRY_DELAYS if delays is None else delays
	attempt = 0
	while True:
		try:
			return await action()
		except TelegramError as exc:
			if not is_transient_network_error(exc) or attempt >= len(waits):
				raise
			delay = waits[attempt]
			attempt += 1
			logger.warning(
				"Telegram 请求失败，%.0f 秒后重试（第 %s 次）: %s",
				delay, attempt, exc)
			await asyncio.sleep(delay)


class RetryingHTTPXRequest(HTTPXRequest):
	"""``post`` 与文件 ``retrieve`` 都进 ``_request_wrapper``，一处重试即可。"""

	async def _request_wrapper(self, *args, **kwargs):
		parent = super()

		async def attempt():
			return await parent._request_wrapper(*args, **kwargs)

		return await call_with_network_retry(attempt)
