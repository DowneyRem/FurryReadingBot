"""管理员命令：`/pack [时间段]` 把 WebDAV 长期区打包成合集发回。

时间段（大小写不敏感）：

	26 / 2026      全年
	26H1 / 2026H1  上半年（H2 同理）
	2601 / 202601  该月

无参数时发三个按钮（当前年）；所选时间段没有文件时提示并重发按钮。
超过 Telegram 50 MB 上限只提示、不上传；成功后 file_id 进长期缓存
（缓存名就是 2026 / 2026H1 / 202601）。
"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from handlers.telegram import (
	report_unhandled_error,
	transit_admin_policy,
	upload_file,
)
from keyboards import pack_period_keyboard
from services import (
	PackBusyError,
	PackError,
	PackPeriod,
	get_pack_service,
	parse_period,
)
from utils.time import utc_now


logger = logging.getLogger(__name__)

DENIED = "⚠️ 仅中转频道管理员可以打包 WebDAV 合集"
USAGE = "\n".join([
	"用法：/pack [时间段]",
	"/pack 26 或 /pack 2026：全年",
	"/pack 26H1 或 /pack 2026H1：上半年（H2 为下半年）",
	"/pack 2601 或 /pack 202601：该月",
	"省略参数时给出「全年 / 上半年 / 下半年」按钮",
])
NOTICE = "⏳ 正在打包 {title}…"
EMPTY = "📭 {title}没有可打包的文件，请重新选择"
BUSY = "⏳ 已有打包任务在进行，请稍后再试"
TOO_LARGE = (
	"📦 {title}合集 {size:.1f} MB，超过 Telegram 50 MB 上限，"
	"暂不上传（文件已保留在服务器）")
SUCCESS = "✅ {title}合集已发送"
FAILED = "❌ 打包失败：{error}"


def _keyboard():
	"""当前年的三个时间段按钮。"""
	return pack_period_keyboard(utc_now().year)


async def pack(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/pack：仅管理员；无参数发按钮，有参数直接打包。"""
	message = update.effective_message
	user = update.effective_user
	if message is None or user is None:
		return

	decision = await transit_admin_policy(context.bot).check(user.id)
	if not decision.allowed:
		logger.warning(
			"非管理员尝试打包 user=%s status=%s", user.id, decision.status)
		await message.reply_text(DENIED)
		return

	args = context.args or []
	if not args:
		await message.reply_text(
			"请选择要打包的时间段", reply_markup=_keyboard())
		return

	period = parse_period(args[0])
	if period is None:
		await message.reply_text(USAGE)
		return

	notice = await message.reply_text(NOTICE.format(title=period.title))
	context.application.create_task(_run_pack(update, context, notice, period))


async def start_pack(
	update: Update, context: ContextTypes.DEFAULT_TYPE,
	period: PackPeriod, *, message=None,
) -> None:
	"""按钮回调入口：把原消息改成「⏳」后走同一套打包流程。"""
	query = update.callback_query
	notice = message or (query.message if query else None)
	if notice is None:
		return
	try:
		await notice.edit_text(NOTICE.format(title=period.title))
	except Exception:
		logger.warning("编辑打包提示失败", exc_info=True)
	context.application.create_task(_run_pack(update, context, notice, period))


async def _run_pack(
	update: Update, context: ContextTypes.DEFAULT_TYPE,
	notice, period: PackPeriod,
) -> None:
	try:
		result = await get_pack_service().pack(period)
	except PackBusyError:
		await _edit(notice, BUSY, keyboard=_keyboard())
		return
	except PackError as error:
		logger.warning("打包失败 period=%s：%s", period.name, error)
		await _edit(notice, FAILED.format(error=error))
		return
	except Exception as error:
		logger.exception("打包失败 period=%s", period.name)
		report_unhandled_error(update, context, error)
		await _edit(notice, FAILED.format(error=error))
		return

	if result.empty:
		text = EMPTY.format(title=period.title)
		if result.failed:
			text += f"\n⚠️ {len(result.failed)} 个文件下载失败，进度已保留"
		await _cleanup(result)
		await _edit(notice, text, keyboard=_keyboard())
		return
	if result.too_large:
		await _edit(
			notice,
			TOO_LARGE.format(
				title=period.title, size=result.size / 1024 / 1024))
		return

	try:
		if result.file_id:
			sent = await upload_file(
				update, context,
				file_id=result.file_id,
				filename=result.filename,
				caption=f"📦 {period.title}合集",
			)
		else:
			sent = await upload_file(
				update, context,
				path=result.path,
				filename=result.filename,
				caption=f"📦 {period.title}合集",
			)
	except Exception as error:
		logger.exception("发送打包结果失败 period=%s", period.name)
		if result.from_cache:
			# file_id 失效：清掉缓存，下次重新打包
			try:
				get_pack_service().forget(period)
			except Exception:
				logger.warning("清除失效缓存失败", exc_info=True)
			await _edit(
				notice,
				FAILED.format(error=error) + "\n已清除缓存，可重试")
		else:
			await _edit(notice, FAILED.format(error=error))
		return

	# 有失败文件时不写缓存，避免永久锁死缺文件的包
	if not result.from_cache and not result.failed:
		try:
			get_pack_service().remember(
				period, sent.file_id, filename=result.filename)
		except Exception:
			logger.warning("写入打包缓存失败", exc_info=True)

	# 有失败文件时 cleanup 只删 zip，保留目录（含 .part）供续传
	await _cleanup(result)
	text = SUCCESS.format(title=period.title)
	if result.failed:
		text += (
			f"\n⚠️ 有 {len(result.failed)} 个文件下载失败，未进合集"
			"（下次会重新打包补齐）")
	await _edit(notice, text)


async def _cleanup(result) -> None:
	"""删除本地产物；失败只记日志，不影响已发送的结果。"""
	try:
		await get_pack_service().cleanup(result)
	except Exception:
		logger.warning("清理打包产物失败", exc_info=True)


async def _edit(message, text: str, *, keyboard=None) -> None:
	"""编辑提示消息；失败（消息被删 / 太旧）只记日志。"""
	try:
		await message.edit_text(text, reply_markup=keyboard)
	except Exception:
		logger.warning("编辑打包消息失败", exc_info=True)
