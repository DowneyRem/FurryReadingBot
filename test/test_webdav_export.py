"""script.webdav_export：半年度月份范围、合集命名与下载/打包编排。

运行（在项目根目录）:
	python -m pytest test/test_webdav_export.py -q
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from infra.webdav import WebDAVConfig, WebDAVEntry
from script.webdav_export import collection_name, export, month_range


def run(coro):
	return asyncio.run(coro)


class FakeClient:
	def __init__(self, config: WebDAVConfig) -> None:
		self.config = config
		self.list_calls: list[str] = []
		self.downloads: list[str] = []
		self.closed = False

	async def list(self, path: str) -> list[WebDAVEntry]:
		self.list_calls.append(path)
		month = path.rsplit("/", 1)[-1]
		return [WebDAVEntry(f"{path}/a{month}.txt")]

	async def download(self, remote: str, local: str | Path) -> Path:
		self.downloads.append(remote)
		path = Path(local)
		path.parent.mkdir(parents=True, exist_ok=True)
		path.write_text(remote, encoding="utf-8")
		return path

	async def close(self) -> None:
		self.closed = True


def make_factory() -> tuple[list[FakeClient], object]:
	clients: list[FakeClient] = []

	def factory(config: WebDAVConfig) -> FakeClient:
		client = FakeClient(config)
		clients.append(client)
		return client

	return clients, factory


CONFIG = WebDAVConfig(
	base_url="https://dav.example.com/dav",
	root="兽人小说",
)


def test_month_range_for_half_and_full_year() -> None:
	assert month_range(1) == [1, 2, 3, 4, 5, 6]
	assert month_range(2) == [7, 8, 9, 10, 11, 12]
	assert month_range(None) == list(range(1, 13))


def test_collection_name_uses_year_and_half() -> None:
	assert collection_name(2026, 1) == "2026H1"
	assert collection_name(2026, 2) == "2026H2"
	assert collection_name(2026, None) == "2026"


def test_export_downloads_half_year_and_zips(tmp_path: Path) -> None:
	clients, factory = make_factory()

	result = run(export(
		2026, 1, tmp_path, config=CONFIG, client_factory=factory))

	assert result.downloaded == 6
	assert result.failed == ()
	assert result.folder == tmp_path / "2026H1"
	assert (result.folder / "01" / "a01.txt").exists()
	assert result.path == tmp_path / "2026H1.zip"
	assert result.path.is_file()
	assert clients[0].list_calls == [
		f"兽人小说/小说/2026/{month:02d}" for month in range(1, 7)
	]
	assert clients[0].closed is True


def test_export_no_zip_keeps_folder(tmp_path: Path) -> None:
	_, factory = make_factory()

	result = run(export(
		2026, 2, tmp_path, no_zip=True, config=CONFIG, client_factory=factory))

	assert result.path == result.folder
	assert result.folder.is_dir()
	assert not (tmp_path / "2026H2.zip").exists()
	assert result.downloaded == 6


def test_export_refuses_existing_folder_without_force(tmp_path: Path) -> None:
	target = tmp_path / "2026"
	target.mkdir()
	_, factory = make_factory()

	with pytest.raises(FileExistsError):
		run(export(
			2026, None, tmp_path, config=CONFIG, client_factory=factory))

	# --force 才能覆盖
	result = run(export(
		2026, None, tmp_path, force=True, config=CONFIG, client_factory=factory))
	assert result.downloaded == 12
