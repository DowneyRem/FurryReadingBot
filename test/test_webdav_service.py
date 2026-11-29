"""services.webdav_service：单网盘归档、年月路径与失败结果。

运行（在项目根目录）:
	python -m pytest test/test_webdav_service.py -q
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from infra.webdav import WebDAVConfig, WebDAVEntry
from services import webdav_service
from services.webdav_service import WebDAVService


def run(coro):
	return asyncio.run(coro)


class FakeClient:
	"""内存网盘：记录上传 / MOVE / DELETE；``fail`` 用来测失败结果。"""

	def __init__(self, config: WebDAVConfig, store: dict[str, bytes]) -> None:
		self.config = config
		self.store = store
		self.closed = False
		self.fail = False
		self.move_fail = False
		self.moves: list[tuple[str, str]] = []
		self.deletes: list[str] = []
		self.existed: list[str] = []
		self.entries: dict[str, list[WebDAVEntry]] = {}

	async def upload(self, source: str | Path, remote: str) -> int:
		if self.fail:
			raise OSError("disk full")
		data = Path(source).read_bytes()
		self.store[remote] = data
		return len(data)

	async def move(self, remote: str, destination: str) -> None:
		if self.move_fail:
			raise OSError("404 not found")
		if remote not in self.store:
			raise OSError("404 not found")
		self.store[destination] = self.store.pop(remote)
		self.moves.append((remote, destination))

	async def exists(self, remote: str) -> bool:
		self.existed.append(remote)
		return remote in self.store

	async def delete(self, remote: str) -> bool:
		self.deletes.append(remote)
		return self.store.pop(remote, None) is not None

	async def list(self, path: str = "") -> list[WebDAVEntry]:
		return self.entries.get(path, [])

	async def close(self) -> None:
		self.closed = True


def make_service(
	config: WebDAVConfig,
	*,
	now: datetime | None = None,
) -> tuple[WebDAVService, dict[str, bytes], list[FakeClient]]:
	store: dict[str, bytes] = {}
	client = FakeClient(config, store)

	def factory(target: WebDAVConfig) -> FakeClient:
		return client

	service = WebDAVService(
		config,
		client_factory=factory,
		now=now or datetime(2026, 11, 29, 12, 0),
	)
	return service, store, [client]


def test_upload_uses_year_month_and_closes_client(tmp_path: Path) -> None:
	source = tmp_path / "a.txt"
	source.write_text("正文", encoding="utf-8")
	service, store, clients = make_service(WebDAVConfig(
		base_url="https://dav.example.com/dav", root="兽人小说"))

	result = run(service.upload(source))

	assert result.ok is True
	assert result.remote_path == "兽人小说/小说/2026/11/a.txt"
	assert store[result.remote_path] == "正文".encode()
	assert source.exists()  # 源文件由调用方管理
	assert clients[0].closed is True


def test_upload_failure_is_reported_without_raising(tmp_path: Path) -> None:
	source = tmp_path / "a.txt"
	source.write_text("x", encoding="utf-8")
	service, _, clients = make_service(WebDAVConfig(
		base_url="https://dav.example.com/dav", root="兽人小说"))
	clients[0].fail = True

	result = run(service.upload(source))

	assert result.ok is False
	assert "disk full" in result.detail
	assert source.exists()


def test_unconfigured_service_is_disabled(monkeypatch, tmp_path: Path) -> None:
	monkeypatch.setattr(webdav_service, "load_config", lambda: None)
	service = WebDAVService()
	source = tmp_path / "a.txt"
	source.write_text("x", encoding="utf-8")

	assert service.enabled is False
	with pytest.raises(RuntimeError, match="WEBDAV_BASEURL"):
		run(service.upload(source))


def test_remote_path_rejects_parent_segments() -> None:
	service = WebDAVService(
		WebDAVConfig(base_url="https://dav.example.com/dav", root="兽人小说"),
		now=datetime(2026, 1, 2, 3, 4),
	)

	assert service.remote_path("../../etc/a.txt") == (
		"兽人小说/小说/2026/01/a.txt")


def test_pending_path_and_official_path_share_the_same_month() -> None:
	"""临时区与长期区只差分类目录：年月/文件名保持一致，MOVE 才对得上。"""
	service, _, _ = make_service(WebDAVConfig(
		base_url="https://dav.example.com/dav", root="兽人小说"))

	pending = service.pending_path("../../etc/a.txt")

	assert pending == "兽人小说/待确认/2026/11/a.txt"
	assert service.official_path(pending) == "兽人小说/小说/2026/11/a.txt"


def test_official_path_rejects_non_pending_path() -> None:
	service, _, _ = make_service(WebDAVConfig(
		base_url="https://dav.example.com/dav", root="兽人小说"))

	with pytest.raises(ValueError, match="临时区"):
		service.official_path("兽人小说/小说/2026/11/a.txt")


def test_upload_pending_then_promote(tmp_path: Path) -> None:
	"""下载后上传临时区；确认分享只 MOVE，内容不重传。"""
	source = tmp_path / "a.txt"
	source.write_text("正文", encoding="utf-8")
	service, store, clients = make_service(WebDAVConfig(
		base_url="https://dav.example.com/dav", root="兽人小说"))

	uploaded = run(service.upload_pending(source))
	assert uploaded.ok is True
	assert uploaded.remote_path == "兽人小说/待确认/2026/11/a.txt"
	assert store[uploaded.remote_path] == "正文".encode()

	promoted = run(service.promote(uploaded.remote_path))

	assert promoted.ok is True
	assert promoted.remote_path == "兽人小说/小说/2026/11/a.txt"
	assert store[promoted.remote_path] == "正文".encode()
	assert clients[0].moves == [(
		"兽人小说/待确认/2026/11/a.txt",
		"兽人小说/小说/2026/11/a.txt",
	)]


def test_promote_failure_is_reported(tmp_path: Path) -> None:
	service, store, clients = make_service(WebDAVConfig(
		base_url="https://dav.example.com/dav", root="兽人小说"))
	pending = "兽人小说/待确认/2026/11/a.txt"
	store[pending] = b"x"
	clients[0].move_fail = True

	result = run(service.promote(pending))

	assert result.ok is False
	assert "404" in result.detail
	assert result.remote_path == "兽人小说/小说/2026/11/a.txt"


def test_promote_skips_move_when_already_official() -> None:
	"""临时区已清理但长期区已有：说明此前已转正，不再 MOVE、也不再上传。"""
	service, store, clients = make_service(WebDAVConfig(
		base_url="https://dav.example.com/dav", root="兽人小说"))
	target = "兽人小说/小说/2026/11/a.txt"
	store[target] = b"x"

	result = run(service.promote("兽人小说/待确认/2026/11/a.txt"))

	assert result.ok is True
	assert result.remote_path == target
	assert clients[0].moves == []


def test_promote_reports_missing_when_both_absent() -> None:
	"""两边都没有：返回失败，交给上层 get_file 兜底。"""
	service, _store, clients = make_service(WebDAVConfig(
		base_url="https://dav.example.com/dav", root="兽人小说"))

	result = run(service.promote("兽人小说/待确认/2026/11/a.txt"))

	assert result.ok is False
	assert "临时文件不存在" in result.detail
	assert clients[0].moves == []


def test_discard_removes_pending_and_is_idempotent() -> None:
	service, store, clients = make_service(WebDAVConfig(
		base_url="https://dav.example.com/dav", root="兽人小说"))
	pending = "兽人小说/待确认/2026/11/a.txt"
	store[pending] = b"x"

	first = run(service.discard(pending))
	second = run(service.discard(pending))

	assert first.ok is True
	assert second.ok is True
	assert pending not in store
	# 第二次已不存在，不再发 DELETE
	assert clients[0].deletes == [pending]


def test_cleanup_pending_deletes_only_expired() -> None:
	"""只按 getlastmodified 删过期文件；缺时间的保守跳过。"""
	service, store, clients = make_service(
		WebDAVConfig(base_url="https://dav.example.com/dav", root="兽人小说"),
		now=datetime(2026, 11, 29, 12, 0))
	now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
	old = "兽人小说/待确认/2026/11/old.txt"
	fresh = "兽人小说/待确认/2026/11/fresh.txt"
	unknown = "兽人小说/待确认/2026/11/unknown.txt"
	store[old] = b"old"
	store[fresh] = b"fresh"
	clients[0].entries = {
		"兽人小说/待确认": [WebDAVEntry("兽人小说/待确认/2026", is_dir=True)],
		"兽人小说/待确认/2026": [WebDAVEntry("兽人小说/待确认/2026/11", is_dir=True)],
		"兽人小说/待确认/2026/11": [
			WebDAVEntry(old, modified=now - timedelta(hours=25)),
			WebDAVEntry(fresh, modified=now - timedelta(hours=1)),
			WebDAVEntry(unknown),
		],
	}

	removed = run(service.cleanup_pending(now=now))

	assert removed == 1
	assert clients[0].deletes == [old]
	assert old not in store
	assert fresh in store
