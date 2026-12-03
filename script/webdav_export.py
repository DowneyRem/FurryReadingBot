"""本地导出：从 WebDAV 下载年度 / 半年度文件并打包成合集。

只在本地运行，不经过 Bot，也不 import telegram：

	python script/webdav_export.py --year 2026 --half 1   # 上半年 1~6 月
	python script/webdav_export.py --year 2026 --half 2   # 下半年 7~12 月
	python script/webdav_export.py --year 2026            # 全年 1~12 月
	python script/webdav_export.py --year 2026 --month 1  # 只 1 月

默认输出到 ``files/export/<年份><半年/全年>.zip``，目录为同名文件夹。

- **并发**：多个文件同时下载，``--concurrency`` 控制并发数（默认 4）。
- **续传**：默认就是「续跑」——已完整的文件跳过，失败残留的 ``.part``
  由 ``WebDAVClient.download`` 用 Range 接着下；重复执行即可补齐。
- ``--no-zip`` 只下载目录；``--force`` 清空整个合集目录（含 ``.part``）重下。
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

# 允许直接 `python script/webdav_export.py`：把项目根加入 import 路径
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
	sys.path.insert(0, str(ROOT))

from infra.archive import zip_folder
from infra.files import safe_filename
from infra.webdav import WebDAVClient, WebDAVConfig


DEFAULT_OUT = ROOT / "files" / "export"
DEFAULT_CONCURRENCY = 4

logger = logging.getLogger(__name__)


def month_range(half: int | None) -> list[int]:
	"""半年度 1 / 2 对应 1~6 / 7~12 月；None 表示全年。"""
	if half == 1:
		return list(range(1, 7))
	if half == 2:
		return list(range(7, 13))
	return list(range(1, 13))


def collection_name(
	year: int, half: int | None, month: int | None = None,
) -> str:
	"""合集名：2026、2026H1、2026H2、202601。"""
	if month is not None:
		return f"{year:04d}{month:02d}"
	return f"{year}H{half}" if half else str(year)


def months_for(half: int | None, month: int | None = None) -> list[int]:
	"""导出月份：指定月份只导出该月，否则按半年 / 全年展开。"""
	if month is not None:
		return [month]
	return month_range(half)


def build_config() -> WebDAVConfig | None:
	"""从 `.env` / 环境变量读单网盘配置；未配置返回 None。"""
	from config import (
		WEBDAV_BASEURL,
		WEBDAV_PASSWORD,
		WEBDAV_ROOT,
		WEBDAV_USERNAME,
	)

	if not WEBDAV_BASEURL:
		return None
	return WebDAVConfig(
		base_url=WEBDAV_BASEURL,
		username=WEBDAV_USERNAME,
		password=WEBDAV_PASSWORD,
		root=WEBDAV_ROOT,
	)


@dataclass(frozen=True)
class ExportResult:
	""""一次导出的结果；``path`` 是 zip（或 no_zip 时的目录）。"""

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
	no_zip: bool = False,
	force: bool = False,
	concurrency: int = DEFAULT_CONCURRENCY,
	quiet: bool = False,
	config: WebDAVConfig | None = None,
	client_factory=WebDAVClient,
) -> ExportResult:
	"""下载指定年份/半年的文件，按半年（或全年）打包。

	默认行为是「续跑」：已完整的文件跳过，残留的 ``.part`` 由
	``WebDAVClient.download`` 用 Range 接着下；只有 ``force=True`` 才会
	清空整个合集目录（含 ``.part``）重下。

	``quiet=True`` 时不打印逐文件进度（Bot 调用用，避免污染 stdout）。
	"""
	from config import WEBDAV_OFFICIAL_DIR

	cfg = config if config is not None else build_config()
	if cfg is None:
		raise RuntimeError("未配置 WEBDAV_BASEURL，先在 .env 里配置网盘")

	name = collection_name(year, half, month)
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
	try:
		for current_month in months_for(half, month):
			month_path = cfg.remote(
				f"{year:04d}", f"{current_month:02d}",
				category=WEBDAV_OFFICIAL_DIR)
			entries = await client.list(month_path)
			for entry in entries:
				if entry.is_dir:
					continue
				filename = safe_filename(
					PurePosixPath(entry.path).name, max_len=120)
				target = folder / f"{current_month:02d}" / filename
				if not force and _completed(target, entry.size):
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


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
	parser = argparse.ArgumentParser(
		description="从 WebDAV 下载年度 / 半年度文件并打包合集")
	parser.add_argument("--year", type=int, required=True, help="年份，如 2026")
	parser.add_argument(
		"--half", type=int, choices=(1, 2), default=None,
		help="1=上半年（1~6 月），2=下半年（7~12 月）；省略=全年")
	parser.add_argument(
		"--out", type=Path, default=DEFAULT_OUT, help="输出目录")
	parser.add_argument(
		"--no-zip", action="store_true", help="只下载，不打包 zip")
	parser.add_argument(
		"--force", action="store_true",
		help="清空合集目录（含 .part 进度）后重新下载")
	parser.add_argument(
		"--concurrency", type=int, default=DEFAULT_CONCURRENCY,
		help=f"并发下载数（默认 {DEFAULT_CONCURRENCY}）")
	parser.add_argument(
		"--month", type=int, choices=range(1, 13), default=None,
		help="只导出该月（1~12）；与 --half 互斥")
	args = parser.parse_args(argv)
	if args.half is not None and args.month is not None:
		parser.error("--half 与 --month 不能同时使用")
	return args


def main(argv: list[str] | None = None) -> int:
	args = parse_args(argv)
	try:
		result = asyncio.run(export(
			args.year, args.half, args.out,
			month=args.month,
			no_zip=args.no_zip, force=args.force,
			concurrency=args.concurrency,
		))
	except Exception as error:
		print(f"导出失败：{error}", file=sys.stderr)
		return 1

	if not result.downloaded and not result.skipped:
		print("没有下载到文件", file=sys.stderr)
		return 1
	summary = f"共下载 {result.downloaded} 个文件"
	if result.skipped:
		summary += f"，跳过 {result.skipped} 个已存在"
	if result.failed:
		summary += f"，失败 {len(result.failed)} 个"
	print(summary)
	print(f"输出：{result.path}")
	return 1 if result.failed else 0


if __name__ == "__main__":
	raise SystemExit(main())
