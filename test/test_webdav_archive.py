"""handlers.callbacks.share：分享后的 WebDAV 归档（取回 → 上传 → 清理）。

运行（在项目根目录）:
	python -m pytest test/test_webdav_archive.py -q
"""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

from services.webdav_service import WebDAVResult


# handlers 包导出的 share 是函数，这里显式取模块
share_module = importlib.import_module("handlers.callbacks.share")


def run(coro):
	return asyncio.run(coro)


class FakeFile:
	def __init__(self, data: bytes) -> None:
		self.data = data

	async def download_to_drive(self, custom_path) -> None:
		Path(custom_path).write_bytes(self.data)


class FakeBot:
	def __init__(self) -> None:
		self.calls: list[str] = []

	async def get_file(self, file_id: str) -> FakeFile:
		self.calls.append(file_id)
		return FakeFile("正文".encode())


class FakeContext:
	def __init__(self) -> None:
		self.bot = FakeBot()


class FakeService:
	def __init__(
		self,
		*,
		enabled: bool = True,
		result: WebDAVResult | None = None,
		error: Exception | None = None,
	) -> None:
		self.enabled = enabled
		self.result = result or WebDAVResult(
			True, "兽人小说/小说/2026/11/a.txt")
		self.error = error
		self.contents: list[bytes] = []

	async def upload(self, path: str | Path) -> WebDAVResult:
		self.contents.append(Path(path).read_bytes())
		if self.error:
			raise self.error
		return self.result


def patch(monkeypatch, service: FakeService, tmp_path: Path) -> list[str]:
	monkeypatch.setattr(share_module, "WebDAVService", lambda: service)
	monkeypatch.setattr(share_module, "ARCHIVE_DIR", tmp_path)
	replies: list[str] = []

	async def fake_reply(update, context, text: str, **kwargs) -> None:
		replies.append(text)

	monkeypatch.setattr(share_module, "reply", fake_reply)
	return replies


def test_archive_uploads_content_and_removes_local_copy(
	monkeypatch, tmp_path: Path,
) -> None:
	service = FakeService()
	replies = patch(monkeypatch, service, tmp_path)
	context = FakeContext()

	run(share_module.archive_file(
		object(), context, file_id="f1", filename="a.txt", item_id="1"))

	assert context.bot.calls == ["f1"]
	assert service.contents == ["正文".encode()]
	assert not (tmp_path / "a.txt").exists()
	assert replies == []


def test_archive_reports_upload_failure(monkeypatch, tmp_path: Path) -> None:
	service = FakeService(result=WebDAVResult(False, "兽人小说/a.txt", "disk full"))
	replies = patch(monkeypatch, service, tmp_path)

	run(share_module.archive_file(
		object(), FakeContext(), file_id="f1", filename="a.txt", item_id="1"))

	assert len(replies) == 1
	assert "归档失败" in replies[0]
	assert "disk full" in replies[0]


def test_archive_skips_when_not_configured(monkeypatch, tmp_path: Path) -> None:
	service = FakeService(enabled=False)
	patch(monkeypatch, service, tmp_path)
	context = FakeContext()

	run(share_module.archive_file(
		object(), context, file_id="f1", filename="a.txt", item_id="1"))

	assert context.bot.calls == []
	assert service.contents == []


class FakeApplication:
	def __init__(self) -> None:
		self.tasks: list = []

	def create_task(self, coro) -> None:
		self.tasks.append(coro)
		coro.close()  # 不真正执行，避免测试结束时未 await


class FakeAppContext:
	def __init__(self) -> None:
		self.application = FakeApplication()


def test_schedule_without_application_is_noop() -> None:
	class Context:
		pass

	# 单测的 fake context 没有 application，不应抛
	share_module.schedule_archive(
		object(), Context(), file_id="f1", filename="a.txt", item_id="1")


def test_schedule_without_file_id_is_noop() -> None:
	context = FakeAppContext()

	share_module.schedule_archive(
		object(), context, file_id="", filename="a.txt", item_id="1")

	assert context.application.tasks == []


def test_schedule_creates_background_task() -> None:
	context = FakeAppContext()

	share_module.schedule_archive(
		object(), context, file_id="f1", filename="a.txt", item_id="1")

	assert len(context.application.tasks) == 1
