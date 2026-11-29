"""handlers.callbacks.share：WebDAV 两段式归档（临时区 → 长期区）。

覆盖三件事：
  - 下载时的临时区上传由 handler 注入（见 test_download_service）；
  - 确认分享后 MOVE 到长期区，MOVE 失败才退回 get_file；
  - 拒绝分享删除临时区副本，后台任务的调度不阻塞回执。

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
		upload_result: WebDAVResult | None = None,
		promote_result: WebDAVResult | None = None,
		upload_error: Exception | None = None,
	) -> None:
		self.enabled = enabled
		self.upload_result = upload_result or WebDAVResult(
			True, "兽人小说/小说/2026/11/a.txt")
		self.promote_result = promote_result or WebDAVResult(
			True, "兽人小说/小说/2026/11/a.txt")
		self.upload_error = upload_error
		self.contents: list[bytes] = []
		self.promoted: list[str] = []
		self.discarded: list[str] = []

	async def upload(self, path: str | Path) -> WebDAVResult:
		self.contents.append(Path(path).read_bytes())
		if self.upload_error:
			raise self.upload_error
		return self.upload_result

	async def promote(self, remote_path: str) -> WebDAVResult:
		self.promoted.append(remote_path)
		return self.promote_result

	async def discard(self, remote_path: str) -> WebDAVResult:
		self.discarded.append(remote_path)
		return WebDAVResult(True, remote_path)


class FakeCache:
	def __init__(self) -> None:
		self.cleared: list[str] = []

	def clear_remote_path(self, key: str) -> None:
		self.cleared.append(key)


def patch(monkeypatch, service: FakeService, tmp_path: Path) -> list[str]:
	monkeypatch.setattr(share_module, "WebDAVService", lambda: service)
	monkeypatch.setattr(share_module, "FALLBACK_DIR", tmp_path)
	replies: list[str] = []

	async def fake_reply(update, context, text: str, **kwargs) -> None:
		replies.append(text)

	monkeypatch.setattr(share_module, "reply", fake_reply)
	return replies


def patch_cache(monkeypatch) -> FakeCache:
	cache = FakeCache()
	monkeypatch.setattr(share_module, "get_file_cache", lambda: cache)
	return cache


def test_upload_official_uploads_and_removes_local_copy(
	monkeypatch, tmp_path: Path,
) -> None:
	"""兜底：从 Telegram 取回后上传长期区，本地临时文件必须删掉。"""
	service = FakeService()
	replies = patch(monkeypatch, service, tmp_path)
	context = FakeContext()

	run(share_module.upload_official(
		object(), context, file_id="f1", filename="a.txt", item_id="1"))

	assert context.bot.calls == ["f1"]
	assert service.contents == ["正文".encode()]
	assert not (tmp_path / "a.txt").exists()
	assert replies == []


def test_upload_official_reports_upload_failure(monkeypatch, tmp_path: Path) -> None:
	service = FakeService(
		upload_result=WebDAVResult(False, "兽人小说/a.txt", "disk full"))
	replies = patch(monkeypatch, service, tmp_path)

	run(share_module.upload_official(
		object(), FakeContext(), file_id="f1", filename="a.txt", item_id="1"))

	assert len(replies) == 1
	assert "归档失败" in replies[0]
	assert "disk full" in replies[0]


def test_upload_official_skips_when_not_configured(monkeypatch, tmp_path: Path) -> None:
	service = FakeService(enabled=False)
	patch(monkeypatch, service, tmp_path)
	context = FakeContext()

	run(share_module.upload_official(
		object(), context, file_id="f1", filename="a.txt", item_id="1"))

	assert context.bot.calls == []
	assert service.contents == []


def test_promote_archive_prefers_move(monkeypatch, tmp_path: Path) -> None:
	"""确认分享：优先 MOVE，成功时完全不碰 Telegram。"""
	service = FakeService()
	patch(monkeypatch, service, tmp_path)
	cache = patch_cache(monkeypatch)
	context = FakeContext()

	run(share_module.promote_archive(
		object(), context,
		remote_path="兽人小说/待确认/2026/11/a.txt",
		file_id="f1", filename="a.txt", item_id="1",
		cache_key="novel:1:txt"))

	assert service.promoted == ["兽人小说/待确认/2026/11/a.txt"]
	assert context.bot.calls == []
	assert cache.cleared == ["novel:1:txt"]


def test_promote_archive_falls_back_when_move_fails(
	monkeypatch, tmp_path: Path,
) -> None:
	"""临时区已过期（MOVE 失败）：用户既然确认了分享，就必须落进长期区。"""
	service = FakeService(promote_result=WebDAVResult(False, "", "404"))
	patch(monkeypatch, service, tmp_path)
	patch_cache(monkeypatch)
	context = FakeContext()

	run(share_module.promote_archive(
		object(), context,
		remote_path="兽人小说/待确认/2026/11/a.txt",
		file_id="f1", filename="a.txt", item_id="1",
		cache_key="novel:1:txt"))

	assert service.promoted == ["兽人小说/待确认/2026/11/a.txt"]
	assert context.bot.calls == ["f1"]
	assert service.contents == ["正文".encode()]


def test_discard_archive_deletes_pending(monkeypatch, tmp_path: Path) -> None:
	service = FakeService()
	patch(monkeypatch, service, tmp_path)
	cache = patch_cache(monkeypatch)

	run(share_module.discard_archive(
		object(),
		remote_path="兽人小说/待确认/2026/11/a.txt",
		cache_key="novel:1:txt"))

	assert service.discarded == ["兽人小说/待确认/2026/11/a.txt"]
	assert cache.cleared == ["novel:1:txt"]


class FakeApplication:
	def __init__(self) -> None:
		self.tasks: list = []

	def create_task(self, coro) -> None:
		self.tasks.append(coro)
		coro.close()  # 不真正执行，避免测试结束时未 await


class FakeAppContext:
	def __init__(self) -> None:
		self.application = FakeApplication()


def test_schedule_promote_without_application_is_noop() -> None:
	class Context:
		pass

	# 单测的 fake context 没有 application，不应抛
	share_module.schedule_promote(
		object(), Context(),
		remote_path="", file_id="", filename="", item_id="", cache_key="")


def test_schedule_promote_creates_background_task() -> None:
	context = FakeAppContext()

	share_module.schedule_promote(
		object(), context,
		remote_path="", file_id="f1", filename="a.txt", item_id="1",
		cache_key="novel:1:txt")

	assert len(context.application.tasks) == 1


def test_schedule_discard_creates_background_task() -> None:
	context = FakeAppContext()

	share_module.schedule_discard(
		context, remote_path="", cache_key="novel:1:txt")

	assert len(context.application.tasks) == 1

