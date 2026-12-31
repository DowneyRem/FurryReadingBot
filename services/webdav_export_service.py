"""WebDAV 合集导出：从长期区按年份 / 半年 / 季度 / 月份并发下载并打包成 zip。

供 `services/pack_service.py`（Bot `/pack`）与 `script/webdav_export.py`（本地 CLI）共用，
不依赖 `telegram` 或 `script`。

- **并发**：多个文件同时下载，`concurrency` 控制并发数（默认 `DEFAULT_CONCURRENCY`）。
- **续传**：默认「续跑」——已完整的文件跳过，失败残留的 `.part`
  由 `WebDAVClient.download` 用 Range 接着下；重复执行即可补齐。
- **复用**：同一年里，全年 / 半年 / 季度 / 单月已经下过的月份直接硬链接进本次目录，
  不再向网盘要字节。硬链接失败（例如跨盘）才复制。
- `no_zip=True` 只下载目录；`force=True` 清空本次合集目录（含 `.part`）重下，
  不动其他时间段已经留下的文件。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from infra.archive import zip_folder
from infra.files import safe_filename
from infra.webdav import WebDAVClient, WebDAVConfig
from services.webdav_service import load_config


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "files" / "export"
DEFAULT_CONCURRENCY = 4

logger = logging.getLogger(__name__)


def month_range(half: int | None, quarter: int | None = None) -> list[int]:
	"""季度 1~4 各 3 个月；半年 1 / 2 对应 1~6 / 7~12 月；都没有则全年。"""
	if quarter is not None:
		start = (quarter - 1) * 3 + 1
		return [start, start + 1, start + 2]
	if half == 1:
		return list(range(1, 7))
	if half == 2:
		return list(range(7, 13))
	return list(range(1, 13))


def collection_name(
	year: int, half: int | None, month: int | None = None,
	quarter: int | None = None,
) -> str:
	"""合集名：2026、2026H1、2026H2、2026S1、202601。"""
	if month is not None:
		return f"{year:04d}{month:02d}"
	if quarter is not None:
		return f"{year}S{quarter}"
	return f"{year}H{half}" if half else str(year)


def months_for(
	half: int | None, month: int | None = None,
	quarter: int | None = None,
) -> list[int]:
	"""导出月份：单月最优先，其次季度，否则按半年 / 全年展开。"""
	if month is not None:
		return [month]
	return month_range(half, quarter)


def _same_dir(left: Path, right: Path) -> bool:
	try:
		return left.resolve() == right.resolve()
	except OSError:
		return False


def local_month_dirs(
	out_dir: Path, year: int, month: int, folder: Path,
) -> list[Path]:
	"""同一年里可能已经有这个月的目录：全年、所在半年、所在季度、单月。"""
	quarter = (month - 1) // 3 + 1
	half = 1 if month <= 6 else 2
	names = (
		str(year),
		f"{year}H{half}",
		f"{year}S{quarter}",
		f"{year:04d}{month:02d}",
	)
	dest = folder / f"{month:02d}"
	found: list[Path] = []
	for name in names:
		path = out_dir / name / f"{month:02d}"
		if _same_dir(path, dest) or not path.is_dir():
			continue
		found.append(path)
	return found


def _link_local(source: Path, target: Path) -> bool:
	"""把已下好的文件接进本次目录。优先硬链接，失败再复制。"""
	if target.exists():
		return False
	target.parent.mkdir(parents=True, exist_ok=True)
	try:
		os.link(source, target)
		return True
	except OSError:
		try:
			shutil.copy2(source, target)
		except OSError:
			return False
		return target.is_file()


def build_config() -> WebDAVConfig | None:
	"""从 `.env` / 环境变量读单网盘配置；未配置返回 None。"""
	return load_config()


@dataclass(frozen=True)
class ExportResult:
	"""一次导出的结果；`path` 是 zip（或 no_zip 时的目录）。"""

	path: Path
	folder: Path
	downloaded: int = 0
	failed: tuple[str, ...] = ()
	# 已完整落盘、本次直接跳过的文件数（续跑时通常就是这个数）
	skipped: int = 0


def _completed(target: Path, size: int | None) -> bool:
	"""本地目标是否已完整：文件存在且（能拿到远端大小时）大小一致。"""
	if not target.is_file():
		return False
	if size is None:
		# 网盘没给 getcontentlength 时只能相信「目标文件存在即完整」：
		# download() 只在全部字节写完并 os.replace 后才产生目标文件。
		return True
	return target.stat().st_size == size


async def export(
	year: int,
	half: int | None,
	out_dir: str | Path = DEFAULT_OUT,
	*,
	month: int | None = None,
	quarter: int | None = None,
	no_zip: bool = False,
	force: bool = False,
	concurrency: int = DEFAULT_CONCURRENCY,
	quiet: bool = False,
	config: WebDAVConfig | None = None,
	client_factory: Callable[[WebDAVConfig], WebDAVClient] = WebDAVClient,
) -> ExportResult:
	"""下载指定年份的文件，按全年 / 半年 / 季度 / 单月打包。

	默认行为是「续跑」：已完整的文件跳过；同一年其他合集里已经下好的
	同名文件硬链接过来，不再下载。残留的 ``.part`` 由
	``WebDAVClient.download`` 用 Range 接着下。只有 ``force=True`` 才会
	清空本次合集目录（含 ``.part``）重下，其他时间段的目录不动。

	``quiet=True`` 时不打印逐文件进度（Bot 调用用，避免污染 stdout）。
	"""
	from config import WEBDAV_OFFICIAL_DIR

	cfg = config if config is not None else build_config()
	if cfg is None:
		raise RuntimeError("未配置 WEBDAV_BASEURL，先在 .env 里配置网盘")

	name = collection_name(year, half, month, quarter)
	folder = Path(out_dir) / name
	if force:
		if folder.is_dir():
			shutil.rmtree(folder)
		elif folder.exists():
			folder.unlink()
	elif folder.exists() and not folder.is_dir():
		# 同名文件占着目录位，无法续传，直接清掉
		folder.unlink()
	folder.mkdir(parents=True, exist_ok=True)

	client = client_factory(cfg)
	sem = asyncio.Semaphore(max(1, concurrency))
	lock = asyncio.Lock()
	downloaded = 0
	skipped = 0
	failed: list[str] = []

	async def fetch(entry, target: Path, month: int) -> None:
		nonlocal downloaded
		async with sem:
			try:
				await client.download(entry.path, target)
			except Exception as error:
				failed.append(f"{entry.path}: {error}")
				# 无论 quiet 都写日志：Bot 调用时不打印，但仍要留失败详情
				logger.warning("导出文件失败 %s：%s", entry.path, error)
				if not quiet:
					async with lock:
						print(f"[{month:02d}] 失败 {target.name}：{error}")
				return
			downloaded += 1
			if not quiet:
				async with lock:
					print(f"[{month:02d}] {target.name}")

	tasks: list[asyncio.Task] = []
	out = Path(out_dir)
	try:
		for current_month in months_for(half, month, quarter):
			month_path = cfg.remote(
				f"{year:04d}", f"{current_month:02d}",
				category=WEBDAV_OFFICIAL_DIR)
			entries = await client.list(month_path)
			copies = () if force else local_month_dirs(
				out, year, current_month, folder)
			for entry in entries:
				if entry.is_dir:
					continue
				filename = safe_filename(
					PurePosixPath(entry.path).name, max_len=120)
				target = folder / f"{current_month:02d}" / filename
				if not force and _completed(target, entry.size):
					skipped += 1
					continue
				reused = False
				for directory in copies:
					source = directory / filename
					if (
						_completed(source, entry.size)
						and _link_local(source, target)
					):
						reused = True
						break
				if reused:
					skipped += 1
					continue
				tasks.append(asyncio.create_task(
					fetch(entry, target, current_month)))
		if tasks:
			await asyncio.gather(*tasks)
	finally:
		if tasks:
			for task in tasks:
				task.cancel()
			await asyncio.gather(*tasks, return_exceptions=True)
		await client.close()

	if no_zip:
		return ExportResult(
			folder, folder, downloaded, tuple(failed), skipped)

	if downloaded + skipped == 0:
		# 没有任何可打包的文件：不生成空 zip，交给调用方提示
		return ExportResult(
			folder, folder, downloaded, tuple(failed), skipped)

	archive = folder.with_suffix(".zip")
	if archive.exists():
		archive.unlink()
	await zip_folder(folder, zippath=archive, exclude_suffixes=(".part",))
	return ExportResult(archive, folder, downloaded, tuple(failed), skipped)
