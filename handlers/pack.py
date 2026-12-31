"""管理员命令：`/pack [时间段]` 把 WebDAV 长期区打包成合集发回。

时间段（大小写不敏感）：

	26 / 2026      全年
	26H1 / 2026H1  上半年（H2 同理）
	26S1 / 2026S1  第 1 季度（1~3 月，S2 / S3 / S4 各 3 个月）
	2601 / 202601  该月

无参数时发两行按钮（全年和半年一行，四个季度一行）；所选时间段没有文件时提示并重发按钮。
超过 Telegram 50 MB 上限只提示、不上传；成功后 file_id 进长期缓存
（缓存名就是 2026 / 2026H1 / 2026S1 / 202601）。

命中缓存时在当前更新里直接发送。未命中时先占住唯一的打包名额，
回复「正在打包」后立刻返回，导出和上传放到后台；名额盖住上传。
已有打包在进行时直接回复稍后再试。没有 Application 时仍在当前更新里做完。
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
	"/pack 26S1 或 /pack 2026S1：第1季度（1–3月，S2/S3/S4 各3个月）",
	"/pack 2601 或 /pack 202601：该月",
	"省略参数时给出两行按钮：全年和半年一行，四个季度一行",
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
	"""当前年的全年、半年和季度按钮。"""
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

	async def send(text: str, *, keyboard=None):
		kwargs = {}
		if keyboard is not None:
			kwargs["reply_markup"] = keyboard
		return await message.reply_text(text, **kwargs)

	await _dispatch(update, context, period, send=send)


async def start_pack(
	update: Update, context: ContextTypes.DEFAULT_TYPE,
	period: PackPeriod, *, message=None,
) -> None:
	"""按钮回调入口：和 /pack 同一套流程。"""
	query = update.callback_query
	notice = message or (query.message if query else None)
	if notice is None:
		return

	async def send(text: str, *, keyboard=None):
		try:
			await notice.edit_text(text, reply_markup=keyboard)
		except Exception:
			logger.warning("编辑打包提示失败", exc_info=True)
		return notice

	await _dispatch(update, context, period, send=send)


async def _dispatch(update, context, period: PackPeriod, *, send) -> None:
	"""命中缓存就在当前更新里发完；否则占名额后把导出和上传交给后台。"""
	service = get_pack_service()
	background = (
		getattr(context, "application", None) is not None
		and not service.cached_file(period)
	)
	if background and not service.try_acquire():
		await send(BUSY, keyboard=_keyboard())
		return

	try:
		notice = await send(NOTICE.format(title=period.title))
	except Exception:
		if background:
			service.release()
		raise

	if not background:
		await _run_pack(update, context, notice, period, holds_slot=False)
		return
	try:
		context.application.create_task(
			_run_pack(update, context, notice, period, holds_slot=True))
	except Exception:
		service.release()
		raise


async def _run_pack(
	update: Update, context: ContextTypes.DEFAULT_TYPE,
	notice, period: PackPeriod, *, holds_slot: bool,
) -> None:
	try:
		await _finish_pack(update, context, notice, period, holds_slot)
	finally:
		if holds_slot:
			get_pack_service().release()


async def _finish_pack(
	update: Update, context: ContextTypes.DEFAULT_TYPE,
	notice, period: PackPeriod, holds_slot: bool,
) -> None:
	try:
		result = await get_pack_service().pack(period, locked=holds_slot)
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

	# 只删 zip。月份目录留下，同一年再打其他时间段时直接复用
	await _cleanup(result)
	text = SUCCESS.format(title=period.title)
	if result.failed:
		text += (
			f"\n⚠️ 有 {len(result.failed)} 个文件下载失败，未进合集"
			"（下次会重新打包补齐）")
	await _edit(notice, text)


async def _cleanup(result) -> None:
	"""删除本地 zip；失败只记日志，不影响已发送的结果。"""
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
