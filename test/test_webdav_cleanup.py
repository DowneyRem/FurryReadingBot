"""临时区清理循环：启停与容错（实现在 services/webdav_service.py）。

运行（在项目根目录）:
	python -m pytest test/test_webdav_cleanup.py -q
"""

from __future__ import annotations

import asyncio

import pytest

from services import webdav_service


def run(coro):
	return asyncio.run(coro)


class DisabledService:
	enabled = False


def test_loop_returns_when_webdav_disabled(monkeypatch) -> None:
	"""未配置 WebDAV 时不建后台循环，直接退出。"""
	monkeypatch.setattr(webdav_service, "WebDAVService", DisabledService)

	run(webdav_service.cleanup_pending_loop(interval=0))


def test_loop_survives_errors_and_stops_on_cancel(monkeypatch) -> None:
	"""单次清理失败不能杀死任务；取消时正常抛 CancelledError。"""
	calls: list[int] = []

	class BrokenService:
		enabled = True

		async def cleanup_pending(self) -> int:
			calls.append(1)
			raise RuntimeError("webdav 暂时不可用")

	monkeypatch.setattr(webdav_service, "WebDAVService", BrokenService)

	async def main() -> None:
		task = asyncio.create_task(
			webdav_service.cleanup_pending_loop(interval=0))
		for _ in range(50):
			await asyncio.sleep(0)
		task.cancel()
		with pytest.raises(asyncio.CancelledError):
			await task

	run(main())

	assert calls  # 出错后仍在下一轮继续
