"""script.webdav_export：半年度月份范围、合集命名与下载/打包编排。

运行（在项目根目录）:
	python -m pytest test/test_webdav_export.py -q
"""

from __future__ import annotations

import asyncio
import logging
import zipfile
from pathlib import Path

from infra.webdav import WebDAVConfig, WebDAVEntry
from script.webdav_export import collection_name, export, month_range


def run(coro):
	return asyncio.run(coro)


class FakeClient:
	def __init__(self, config: WebDAVConfig) -> None:
		self.config = config
		self.list_calls: list[str] = []
		self.downloads: list[str] = []
		self.resumed: list[str] = []
		self.failures: set[str] = set()
		self.closed = False
		# 并发观测：active 是当前在下载的文件数，max_active 是峰值
		self.active = 0
		self.max_active = 0
		self.delay = 0.01

	@staticmethod
	def content(remote: str) -> bytes:
		"""假文件内容就是远端路径；大小稳定，便于验证跳过逻辑。"""
		return remote.encode("utf-8")

	async def list(self, path: str) -> list[WebDAVEntry]:
		self.list_calls.append(path)
		month = path.rsplit("/", 1)[-1]
		remote = f"{path}/a{month}.txt"
		return [WebDAVEntry(remote, size=len(self.content(remote)))]

	async def download(self, remote: str, local: str | Path) -> Path:
		self.active += 1
		self.max_active = max(self.max_active, self.active)
		try:
			await asyncio.sleep(self.delay)
			if remote in self.failures:
				raise RuntimeError("模拟下载失败")
			path = Path(local)
			partial = path.with_name(path.name + ".part")
			if partial.exists():
				self.resumed.append(remote)
			path.parent.mkdir(parents=True, exist_ok=True)
			path.write_bytes(self.content(remote))
			partial.unlink(missing_ok=True)
			self.downloads.append(remote)
			return path
		finally:
			self.active -= 1

	async def close(self) -> None:
		self.closed = True


def make_factory(
	failures: set[str] | None = None,
) -> tuple[list[FakeClient], object]:
	clients: list[FakeClient] = []

	def factory(config: WebDAVConfig) -> FakeClient:
		client = FakeClient(config)
		client.failures = set(failures or ())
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


def test_export_skips_completed_files_on_rerun(tmp_path: Path) -> None:
	"""默认续跑：已完整的文件不再下载。"""
	folder = tmp_path / "2026H1"
	remote = "兽人小说/小说/2026/01/a01.txt"
	target = folder / "01" / "a01.txt"
	target.parent.mkdir(parents=True)
	target.write_bytes(FakeClient.content(remote))

	clients, factory = make_factory()
	result = run(export(
		2026, 1, tmp_path, config=CONFIG, client_factory=factory))

	assert result.downloaded == 5
	assert result.skipped == 1
	assert remote not in clients[0].downloads
	assert result.failed == ()


def test_export_force_redownloads_completed_files(tmp_path: Path) -> None:
	"""--force 清空合集目录，完整文件也要重下。"""
	folder = tmp_path / "2026H1"
	remote = "兽人小说/小说/2026/01/a01.txt"
	target = folder / "01" / "a01.txt"
	target.parent.mkdir(parents=True)
	target.write_bytes(FakeClient.content(remote))

	clients, factory = make_factory()
	result = run(export(
		2026, 1, tmp_path, force=True, config=CONFIG, client_factory=factory))

	assert result.downloaded == 6
	assert result.skipped == 0
	assert remote in clients[0].downloads


def test_export_resumes_partial_file(tmp_path: Path) -> None:
	"""残留 .part 会被接着下，完成后删除。"""
	folder = tmp_path / "2026H1"
	remote = "兽人小说/小说/2026/01/a01.txt"
	target = folder / "01" / "a01.txt"
	target.parent.mkdir(parents=True)
	partial = target.with_name(target.name + ".part")
	partial.write_bytes(b"half")

	clients, factory = make_factory()
	result = run(export(
		2026, 1, tmp_path, config=CONFIG, client_factory=factory))

	assert result.downloaded == 6
	assert remote in clients[0].resumed
	assert not partial.exists()
	assert target.read_bytes() == FakeClient.content(remote)


def test_export_keeps_partial_on_failure(tmp_path: Path) -> None:
	"""下载失败的 .part 必须保留，且不能被打进 zip。"""
	remote = "兽人小说/小说/2026/01/a01.txt"
	target = tmp_path / "2026H1" / "01" / "a01.txt"
	target.parent.mkdir(parents=True)
	partial = target.with_name(target.name + ".part")
	partial.write_bytes(b"half")

	_, factory = make_factory({remote})
	result = run(export(
		2026, 1, tmp_path, config=CONFIG, client_factory=factory))

	assert result.downloaded == 5
	assert result.skipped == 0
	assert len(result.failed) == 1
	assert partial.exists()
	assert partial.read_bytes() == b"half"
	with zipfile.ZipFile(result.path) as archive:
		assert not any(
			name.endswith(".part") for name in archive.namelist())


def test_export_downloads_concurrently(tmp_path: Path) -> None:
	"""并发数不超过指定值，且确实并行。"""
	clients, factory = make_factory()

	result = run(export(
		2026, 1, tmp_path, concurrency=3,
		config=CONFIG, client_factory=factory))

	assert result.downloaded == 6
	assert 1 < clients[0].max_active <= 3


def test_export_logs_download_failure(tmp_path: Path, caplog) -> None:
	"""Bot 调用时 quiet=True 不打印，但失败详情仍要进日志。"""
	remote = "兽人小说/小说/2026/01/a01.txt"
	_, factory = make_factory({remote})

	with caplog.at_level(logging.WARNING, logger="services.webdav_export_service"):
		result = run(export(
			2026, 1, tmp_path, config=CONFIG, client_factory=factory))

	assert len(result.failed) == 1
	assert result.downloaded == 5
	assert remote in caplog.text
	assert "模拟下载失败" in caplog.text
