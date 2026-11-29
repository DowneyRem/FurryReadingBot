"""services.webdav_service：单网盘归档、年月路径与失败结果。

运行（在项目根目录）:
	python -m pytest test/test_webdav_service.py -q
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

import pytest

from infra.webdav import WebDAVConfig
from services import webdav_service
from services.webdav_service import WebDAVService


def run(coro):
	return asyncio.run(coro)


class FakeClient:
	"""内存网盘：记录上传内容；``fail`` 用来测失败结果。"""

	def __init__(self, config: WebDAVConfig, store: dict[str, bytes]) -> None:
		self.config = config
		self.store = store
		self.closed = False
		self.fail = False

	async def upload(self, source: str | Path, remote: str) -> int:
		if self.fail:
			raise OSError("disk full")
		data = Path(source).read_bytes()
		self.store[remote] = data
		return len(data)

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
