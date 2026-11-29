"""本地导出：从 WebDAV 下载年度 / 半年度文件并打包成合集。

只在本地运行，不经过 Bot，也不 import telegram：

	python script/webdav_export.py --year 2026 --half 1   # 上半年 1~6 月
	python script/webdav_export.py --year 2026 --half 2   # 下半年 7~12 月
	python script/webdav_export.py --year 2026            # 全年 1~12 月

默认输出到 ``files/export/<根目录>_<年份><半年/全年>.zip``；
``--no-zip`` 只下载目录，``--force`` 覆盖已存在的目录与 zip。
"""

from __future__ import annotations

import argparse
import asyncio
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


def month_range(half: int | None) -> list[int]:
	"""半年度 1 / 2 对应 1~6 / 7~12 月；None 表示全年。"""
	if half == 1:
		return list(range(1, 7))
	if half == 2:
		return list(range(7, 13))
	return list(range(1, 13))


def collection_name(year: int, half: int | None) -> str:
	"""合集名：2026、2026H1、2026H2。"""
	return f"{year}H{half}" if half else str(year)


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


async def export(
	year: int,
	half: int | None,
	out_dir: str | Path = DEFAULT_OUT,
	*,
	no_zip: bool = False,
	force: bool = False,
	config: WebDAVConfig | None = None,
	client_factory=WebDAVClient,
) -> ExportResult:
	"""下载指定年份/半年的文件，按半年（或全年）打包。"""
	from config import WEBDAV_OFFICIAL_DIR

	cfg = config if config is not None else build_config()
	if cfg is None:
		raise RuntimeError("未配置 WEBDAV_BASEURL，先在 .env 里配置网盘")

	name = collection_name(year, half)
	folder = Path(out_dir) / name
	if folder.exists():
		if not force:
			raise FileExistsError(f"目录已存在：{folder}（加 --force 覆盖）")
		if folder.is_dir():
			shutil.rmtree(folder)
		else:
			folder.unlink()
	folder.mkdir(parents=True, exist_ok=True)

	client = client_factory(cfg)
	downloaded = 0
	failed: list[str] = []
	try:
		for month in month_range(half):
			month_path = cfg.remote(
				f"{year:04d}", f"{month:02d}", category=WEBDAV_OFFICIAL_DIR)
			entries = await client.list(month_path)
			for entry in entries:
				if entry.is_dir:
					continue
				filename = safe_filename(
					PurePosixPath(entry.path).name, max_len=120)
				target = folder / f"{month:02d}" / filename
				try:
					await client.download(entry.path, target)
				except Exception as error:
					failed.append(f"{entry.path}: {error}")
					print(f"[{month:02d}] 失败 {filename}：{error}")
					continue
				downloaded += 1
				print(f"[{month:02d}] {filename}")
	finally:
		await client.close()

	if no_zip:
		return ExportResult(folder, folder, downloaded, tuple(failed))

	archive = folder.with_suffix(".zip")
	if archive.exists():
		archive.unlink()
	await zip_folder(folder, zippath=archive)
	return ExportResult(archive, folder, downloaded, tuple(failed))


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
		"--force", action="store_true", help="覆盖已存在的目录 / zip")
	return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
	args = parse_args(argv)
	try:
		result = asyncio.run(export(
			args.year, args.half, args.out,
			no_zip=args.no_zip, force=args.force,
		))
	except Exception as error:
		print(f"导出失败：{error}", file=sys.stderr)
		return 1

	if not result.downloaded:
		print("没有下载到文件", file=sys.stderr)
		return 1
	print(
		f"共下载 {result.downloaded} 个文件"
		+ (f"，失败 {len(result.failed)} 个" if result.failed else "")
	)
	print(f"输出：{result.path}")
	return 1 if result.failed else 0


if __name__ == "__main__":
	raise SystemExit(main())
