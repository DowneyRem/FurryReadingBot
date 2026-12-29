"""发出去的 Bot API 请求：传输失败短重试，业务错误不重试。

运行（在项目根目录）:
	python -m pytest test/test_telegram_request.py -q
"""

from __future__ import annotations

import asyncio

from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.request._baserequest import BaseRequest

from handlers.telegram.request import (
	RetryingHTTPXRequest,
	call_with_network_retry,
	is_transient_network_error,
)


def run(coro):
	return asyncio.run(coro)


def test_transient_errors_are_network_and_timeout_only() -> None:
	assert is_transient_network_error(NetworkError("Bad Gateway"))
	assert is_transient_network_error(NetworkError("httpx.ConnectError: "))
	assert is_transient_network_error(TimedOut())
	assert not is_transient_network_error(BadRequest("Message is not modified"))
	assert not is_transient_network_error(Forbidden("bot was blocked"))
	assert not is_transient_network_error(RetryAfter(1))


def test_retries_then_returns(caplog) -> None:
	calls = {"n": 0}

	async def action() -> str:
		calls["n"] += 1
		if calls["n"] < 3:
			raise NetworkError("httpx.ConnectError: ")
		return "ok"

	with caplog.at_level("WARNING"):
		assert run(call_with_network_retry(action, delays=(0, 0))) == "ok"

	assert calls["n"] == 3
	assert "第 1 次" in caplog.text
	assert "第 2 次" in caplog.text


def test_gives_up_after_two_retries() -> None:
	calls = {"n": 0}

	async def action() -> None:
		calls["n"] += 1
		raise TimedOut("Timed out")

	try:
		run(call_with_network_retry(action, delays=(0, 0)))
	except TimedOut:
		pass
	else:
		raise AssertionError("两次重试后应把 TimedOut 抛回去")

	assert calls["n"] == 3


def test_bad_request_is_not_retried() -> None:
	calls = {"n": 0}

	async def action() -> None:
		calls["n"] += 1
		raise BadRequest("Message is not modified")

	try:
		run(call_with_network_retry(action, delays=(0, 0)))
	except BadRequest:
		pass
	else:
		raise AssertionError("BadRequest 应立即抛出")

	assert calls["n"] == 1


def test_request_wrapper_retries_connect_error(monkeypatch) -> None:
	"""post / retrieve 都进 _request_wrapper，重试发生在这一层。"""
	calls = {"n": 0}

	async def fake_wrapper(self, *args, **kwargs) -> bytes:
		calls["n"] += 1
		if calls["n"] == 1:
			raise NetworkError("httpx.ConnectError: ")
		return b"ok"

	monkeypatch.setattr(BaseRequest, "_request_wrapper", fake_wrapper)
	monkeypatch.setattr(
		"handlers.telegram.request.RETRY_DELAYS", (0, 0))
	request = RetryingHTTPXRequest()

	assert run(request._request_wrapper(
		url="https://api.telegram.org/botx/sendMessage", method="POST")) == b"ok"
	assert calls["n"] == 2
