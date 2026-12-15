"""定时同步 Linpx 推荐作者：抓取 → 并入兽人作者名单 → 提交运营数据。

供 Linux 上的 systemd timer 每天执行，也可以手动跑：

	bash script/sync_linpx.sh          # Linux（自动用仓库内 .venv/bin/python）
	python script/sync_linpx.py        # 任意平台

与 Bot 里 `/sync linpx` 的区别：
  - 强制绕过 `FETCH_CACHE_TTL_HOURS` 请求缓存，每次都拉 Linpx 最新推荐；
  - 输出走 stdout / stderr（systemd 收进 journal），退出码供 systemd 判断结果。

退出码：
	0  成功（推荐作者没有新增 / 运营数据没有变动也算成功）
	1  同步脚本缺失、超时、参数错误或未预期异常
	6  Linpx 推荐作者抓取失败（本地已有数据仍会照常提交）
	其它 透传 `script/sync_data.sh` 的退出码
	     （2 等锁超时 / 3 git 操作失败 / 4 拉取失败 / 5 推送失败）
"""

from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

# 允许直接 `python script/sync_linpx.py`：把项目根加入 import 路径
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
	sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

# 固定读仓库根 `.env`：systemd 的 WorkingDirectory 虽然是仓库根，
# 但手动从其他目录执行时也要能找到配置。
load_dotenv(ROOT / ".env")

from infra.http import close_http
from services.cache_service import install_fetch_cache
from services.sync_service import SyncDataService, SyncResult


logger = logging.getLogger(__name__)

OK = 0
FAILED = 1
# 与 sync_data.sh 的 1~5 错开：数据提交成功、只有 Linpx 抓取失败时返回 6
LINPX_FAILED = 6


def _configure_stdio() -> None:
	"""强制 stdout / stderr 用 UTF-8：Windows 默认 GBK 遇到 emoji 会直接抛异常。"""
	for stream in (sys.stdout, sys.stderr):
		try:
			stream.reconfigure(encoding="utf-8", errors="replace")
		except (AttributeError, ValueError, OSError):
			# 被替换成不支持 reconfigure 的流（例如测试捕获）时保持原样
			pass


def setup_logging() -> None:
	"""与 bot.py 相同格式；不写本地日志文件，systemd 会把 stderr 收进 journal。"""
	logging.basicConfig(
		format="%(asctime)s %(levelname)s %(name)s: %(message)s",
		level=logging.INFO,
		force=True,
	)


def format_report(result: SyncResult) -> str:
	"""把一次同步结果整理成一段可读输出（journal 与手动执行共用）。"""
	lines: list[str] = []
	linpx = result.linpx
	if linpx is not None:
		if not linpx.ok:
			lines.append(f"⚠️ Linpx 推荐作者抓取失败：{linpx.error}")
		elif not linpx.added:
			lines.append(f"✅ Linpx 推荐作者：共 {linpx.total} 个，没有新增。")
		else:
			lines.append(
				f"✅ Linpx 推荐作者：共 {linpx.total} 个，新增 {linpx.added} 个。")

	if result.timed_out:
		lines.append("❌ 数据同步超时，可能正有另一个同步任务在跑。")
	elif result.ok and result.skipped:
		lines.append("✅ 没有数据变动，已跳过同步。")
	elif result.ok:
		lines.append("✅ 运营数据已同步到私有仓库。")
	else:
		detail = f"（退出码 {result.returncode}）" if result.returncode else ""
		lines.append(f"❌ 数据同步失败{detail}。")

	# 只有失败 / 超时才回显脚本原文；成功时上面那行已经说清楚了
	if not result.ok:
		body = (result.output or "").strip()
		if body:
			lines.append(body)
	return "\n".join(lines)


def exit_code(result: SyncResult) -> int:
	"""按 systemd 的视角返回退出码：数据或 Linpx 任一步失败都算失败。"""
	if not result.ok:
		return result.returncode or FAILED
	if result.linpx is not None and not result.linpx.ok:
		return LINPX_FAILED
	return OK


async def _sync() -> SyncResult:
	"""抓最新推荐作者并提交；无论成败都关闭复用 aiohttp 会话。"""
	try:
		return await SyncDataService().sync(
			import_author=True, refresh_linpx=True)
	finally:
		await close_http()


def main(argv: list[str] | None = None) -> int:
	"""脚本入口；`argv` 仅为测试保留，当前不接受参数。"""
	_configure_stdio()
	if argv:
		print("用法：python script/sync_linpx.py（不接受参数）", file=sys.stderr)
		return FAILED
	setup_logging()
	install_fetch_cache()
	try:
		result = asyncio.run(_sync())
	except KeyboardInterrupt:
		logger.warning("Linpx 同步被中断")
		return FAILED
	except Exception:
		logger.exception("Linpx 同步失败")
		return FAILED
	print(format_report(result), flush=True)
	return exit_code(result)


if __name__ == "__main__":
	raise SystemExit(main(sys.argv[1:]))
