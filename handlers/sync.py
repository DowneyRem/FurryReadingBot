"""管理员命令：`/sync [data|linpx]` 让 `data/` 与私有仓库双向同步。

两种模式（参数大小写不敏感，省略参数等于 `data`）：

  - `/sync`、`/sync data`：提交本地运营数据、拉取私有仓库远端更新并按需推送，不抓 Linpx；
  - `/sync linpx`：先抓 Linpx 推荐作者并入兽人作者名单，再提交 / 拉取 / 推送。

权限与 `/review` 一致：只认**中转频道**的 `creator` / `administrator`
（`AdminPolicy`，默认拒绝）。这样改管理员只需在 Telegram 里调频道权限。

推荐作者在 `/sync linpx` 与每天定时脚本里都会抓；两者都强制绕过
`FETCH_CACHE_TTL_HOURS` 请求缓存，保证拿到 Linpx 最新推荐。
`/sync data` 与服务器每小时数据同步只调 `script/sync_data.py`：提交本地运营数据、
拉取远端更新并推送；不抓 Linpx / Pixiv、不碰名单。
"""

from __future__ import annotations

import html
import logging

from telegram import Update
from telegram.ext import ContextTypes

from handlers.telegram import transit_admin_policy
from services import ImportAuthorResult, SyncDataService, SyncResult


logger = logging.getLogger(__name__)

# Telegram 单条消息上限 4096，给说明文字留余量
MAX_OUTPUT = 1500
# 非管理员的统一回复；与 `/review` 的措辞保持一致
DENIED = "⚠️ 仅中转频道管理员可以同步运营数据"
# 两种模式：data 只同步运营数据，linpx 先合并推荐作者再同步
MODE_DATA = "data"
MODE_LINPX = "linpx"
DEFAULT_MODE = MODE_DATA
# 合法模式 → 是否先抓 Linpx 推荐作者；校验与 handler 的取值共用这张表
SYNC_MODES = {MODE_DATA: False, MODE_LINPX: True}
SYNC_USAGE = "\n".join([
	"用法：/sync [data|linpx]",
	"/sync 或 /sync data：同步运营数据到私有仓库",
	"/sync linpx：抓取 Linpx 推荐作者并入名单后同步",
])
# 两种模式都在同一个「⏳」消息里等，先说清楚在做什么
NOTICE_DATA = "⏳ 正在同步运营数据到私有仓库…"
NOTICE_LINPX = "⏳ 正在抓取 Linpx 推荐作者并同步运营数据到私有仓库…"


def parse_sync_mode(args: list[str] | None) -> str | None:
	"""解析 `/sync` 的参数：省略时为 data，大小写不敏感；无法识别返回 None。"""
	if not args:
		return DEFAULT_MODE
	mode = args[0].strip().lower()
	return mode if mode in SYNC_MODES else None


def format_sync_result(result: SyncResult) -> str:
	"""把同步结果翻译成 Telegram HTML 文案。"""
	head = _linpx_line(result.linpx)
	if result.timed_out:
		return head + "❌ 数据同步超时，可能正有另一个同步任务在跑，请稍后再试。" + _output(result.output)
	if result.ok and result.skipped:
		return head + "✅ 没有数据变动，已跳过同步。"
	if result.ok:
		return head + "✅ 运营数据已同步到私有仓库。"
	# 脚本缺失时 returncode 是 0，别回一句「退出码 0」让人以为脚本跑过了
	detail = f"（退出码 {result.returncode}）" if result.returncode else ""
	return (
		head
		+ f"❌ 数据同步失败{detail}，可稍后重试。"
		+ _output(result.output)
	)


def _linpx_line(linpx: ImportAuthorResult | None) -> str:
	"""推荐作者合并结果的提示；自动同步（不抓取）时为空串。"""
	if linpx is None:
		return ""
	if not linpx.ok:
		return (
			f"⚠️ Linpx 推荐作者抓取失败：{html.escape(linpx.error)}。"
			"（继续提交本地已有数据）\n"
		)
	if not linpx.added:
		return f"✅ Linpx 推荐作者：共 {linpx.total} 个，没有新增。\n"
	return f"✅ Linpx 推荐作者：共 {linpx.total} 个，新增 {linpx.added} 个。\n"


def _output(text: str) -> str:
	"""把脚本输出包进 <pre>；转义 HTML 并截断超长内容。"""
	body = (text or "").strip() or "（脚本没有输出）"
	if len(body) > MAX_OUTPUT:
		body = body[:MAX_OUTPUT] + "\n…（输出过长，已截断）"
	return f"\n<pre>{html.escape(body)}</pre>"


async def sync(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/sync [data|linpx]：仅限管理员；linpx 模式强制抓最新推荐作者后再提交。"""
	message = update.effective_message
	user = update.effective_user
	if message is None or user is None:
		return

	decision = await transit_admin_policy(context.bot).check(user.id)
	if not decision.allowed:
		logger.warning(
			"非管理员尝试同步运营数据 user=%s status=%s", user.id, decision.status)
		await message.reply_text(DENIED)
		return

	mode = parse_sync_mode(context.args)
	if mode is None:
		logger.warning("未知的同步模式 user=%s args=%s", user.id, context.args)
		await message.reply_text(SYNC_USAGE)
		return

	import_author = SYNC_MODES[mode]
	notice = await message.reply_text(
		NOTICE_LINPX if import_author else NOTICE_DATA)
	result = await SyncDataService().sync(
		import_author=import_author,
		refresh_linpx=import_author,
	)
	linpx = result.linpx
	logger.info(
		"数据同步请求 user=%s mode=%s ok=%s code=%s skipped=%s linpx=%s/%s",
		user.id, mode, result.ok, result.returncode, result.skipped,
		linpx.added if linpx else "-", "ok" if (linpx and linpx.ok) else "fail",
	)

	text = format_sync_result(result)
	if notice is not None:
		try:
			await notice.edit_text(text, parse_mode="HTML")
			return
		except Exception:
			logger.warning("编辑同步结果消息失败，改为新消息", exc_info=True)
	await message.reply_text(text, parse_mode="HTML")
