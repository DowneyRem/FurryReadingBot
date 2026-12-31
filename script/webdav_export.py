"""本地导出 CLI：从 WebDAV 下载年度 / 半年度 / 季度 / 单月文件并打包成合集。

只在本地运行，不经过 Bot，也不 import telegram：

	python script/webdav_export.py --year 2026 --half 1      # 上半年 1~6 月
	python script/webdav_export.py --year 2026 --half 2      # 下半年 7~12 月
	python script/webdav_export.py --year 2026 --quarter 1   # 第 1 季度 1~3 月
	python script/webdav_export.py --year 2026               # 全年 1~12 月
	python script/webdav_export.py --year 2026 --month 1     # 只 1 月

默认输出到 ``files/export/<合集名>.zip``，目录为同名文件夹。
同一年里已经下过的月份会硬链接复用，不再重新下载。
核心导出能力在 ``services/webdav_export_service.py``，这里只保留 CLI 解析与输出。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# 允许直接 `python script/webdav_export.py`：把项目根加入 import 路径
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
	sys.path.insert(0, str(ROOT))

from services.webdav_export_service import (
	DEFAULT_CONCURRENCY,
	DEFAULT_OUT,
	ExportResult,
	build_config,
	collection_name,
	export,
	month_range,
	months_for,
)

__all__ = [
	"DEFAULT_CONCURRENCY",
	"DEFAULT_OUT",
	"ExportResult",
	"build_config",
	"collection_name",
	"export",
	"month_range",
	"months_for",
	"parse_args",
	"main",
]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
	parser = argparse.ArgumentParser(
		description="从 WebDAV 下载年度 / 半年度 / 季度 / 单月文件并打包合集")
	parser.add_argument("--year", type=int, required=True, help="年份，如 2026")
	parser.add_argument(
		"--half", type=int, choices=(1, 2), default=None,
		help="1=上半年（1~6 月），2=下半年（7~12 月）；省略=全年")
	parser.add_argument(
		"--quarter", type=int, choices=(1, 2, 3, 4), default=None,
		help="1~4=该季度（各 3 个月）；与 --half、--month 互斥")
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
	chosen = [
		name for name in ("half", "quarter", "month")
		if getattr(args, name) is not None
	]
	if len(chosen) > 1:
		parser.error("--half、--quarter、--month 只能选一个")
	return args


def main(argv: list[str] | None = None) -> int:
	args = parse_args(argv)
	try:
		result = asyncio.run(export(
			args.year, args.half, args.out,
			month=args.month, quarter=args.quarter,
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
