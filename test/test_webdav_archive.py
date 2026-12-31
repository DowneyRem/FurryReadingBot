"""handlers.callbacks.share：确认后归档长期区 + 本地删除。

语义（无临时区）：
  - 正式分享 / 中转 cfy：本地优先 upload 长期区，否则 get_file；
  - 拒绝 / 禁止：只删本地，不碰网盘。

运行（在项目根目录）:
	python -m pytest test/test_webdav_archive.py -q
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from handlers.callbacks import share as share_module
from services.webdav_service import WebDAVResult
from storage.file_cache import FileCacheStore


def run(coro):
	return asyncio.run(coro)


class FakeWebDAV:
	enabled = True

	def __init__(self, *, ok: bool = True) -> None:
		self.ok = ok
		self.uploaded: list[str] = []

	async def upload(self, path) -> WebDAVResult:
		self.uploaded.append(str(path))
		if self.ok:
			return WebDAVResult(True, "兽人小说/小说/2026/11/a.txt")
		return WebDAVResult(False, "兽人小说/小说/2026/11/a.txt", "disk full")


class FakeTgFile:
	async def download_to_drive(self, custom_path) -> None:
		Path(custom_path).write_text("正文", encoding="utf-8")


class FakeBot:
	async def get_file(self, file_id: str) -> FakeTgFile:
		return FakeTgFile()


class FakeContext:
	bot = FakeBot()


class FakeUpdate:
	pass


def test_archive_official_prefers_local_file(monkeypatch, tmp_path: Path) -> None:
	local = tmp_path / "a.txt"
	local.write_text("正文", encoding="utf-8")
	fake = FakeWebDAV()
	monkeypatch.setattr(share_module, "WebDAVService", lambda: fake)

	run(share_module.archive_official(
		FakeUpdate(), FakeContext(),
		file_id="FILE_ID", filename="a.txt", item_id="1",
		local_path=str(local)))

	assert fake.uploaded == [str(local)]
	assert local.exists()


def test_archive_official_falls_back_to_get_file(monkeypatch, tmp_path: Path) -> None:
	monkeypatch.setattr(share_module, "FALLBACK_DIR", tmp_path / "webdav")
	fake = FakeWebDAV()
	monkeypatch.setattr(share_module, "WebDAVService", lambda: fake)

	run(share_module.archive_official(
		FakeUpdate(), FakeContext(),
		file_id="FILE_ID", filename="a.txt", item_id="1",
		local_path=""))

	assert len(fake.uploaded) == 1
	assert fake.uploaded[0].endswith("a.txt")
	assert not Path(fake.uploaded[0]).exists()


def test_archive_official_skips_production_disk_in_test_mode(
	monkeypatch, tmp_path: Path,
) -> None:
	"""SHARE_MODE=test 且没有单独根目录时，不取文件、不上传。"""
	import config

	monkeypatch.setattr(config, "SHARE_MODE", "test")
	monkeypatch.setattr(config, "WEBDAV_BASEURL", "https://dav.example.com/dav")
	monkeypatch.setattr(config, "WEBDAV_TEST_ROOT", "")
	monkeypatch.setattr(config, "WEBDAV_ROOT", "兽人小说")
	local = tmp_path / "a.txt"
	local.write_text("正文", encoding="utf-8")
	calls: list[str] = []

	class Bot:
		async def get_file(self, file_id: str):
			calls.append(file_id)
			raise AssertionError("test mode must not download the file")

	class Context:
		bot = Bot()

	run(share_module.archive_official(
		None, Context(),
		file_id="FILE_ID", filename="a.txt", item_id="1",
		local_path=str(local)))

	assert calls == []
	assert local.exists()


def test_archive_official_skips_when_no_source(monkeypatch) -> None:
	fake = FakeWebDAV()
	monkeypatch.setattr(share_module, "WebDAVService", lambda: fake)

	run(share_module.archive_official(
		FakeUpdate(), FakeContext(),
		file_id="", filename="a.txt", item_id="1", local_path=""))

	assert fake.uploaded == []


def test_schedule_delete_cached_uses_delete_local(monkeypatch) -> None:
	calls: list[dict] = []
	monkeypatch.setattr(
		share_module, "schedule_delete_local",
		lambda context, **kwargs: calls.append(kwargs))

	share_module.schedule_delete_cached(
		object(), kind="novel", item_id="1", file_type="txt")

	# 不在 schedule_delete_cached 里查缓存；local_path 由服务层 discard_local 解析
	assert calls == [{"cache_key": "novel:1:txt"}]
