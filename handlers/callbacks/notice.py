"""`/notice` 确认发送 / 取消按钮回调：ncy / ncn。

- `ncy;token`：校验发起人与当前中转频道管理员身份后，取出待发送公告并群发；
- `ncn;token`：仅发起人可以取消；取消后丢弃待发送内容，不发送任何消息。

权限 / 发起人校验失败时只弹窗，确认卡片与待发送内容保留；过期或已处理则提示
重新发送 `/notice`，并顺手把卡片改成过期文案。
"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from handlers.notice import (
	DENIED,
	SENDING,
	SENT,
	broadcast_notice,
	get_pending_notice,
	pop_pending_notice,
)
from handlers.telegram import transit_admin_policy


logger = logging.getLogger(__name__)

EXPIRED_ALERT = "⚠️ 确认已过期或已处理，请重新发送 /notice"
EXPIRED_TEXT = "⌛ 此公告确认已过期或已处理"
NOT_OWNER_ALERT = "⚠️ 只有发起 /notice 的管理员可以操作"
CANCELLED = "❌ 已取消发送公告"


def _token(data: str) -> str:
	return data.partition(";")[2].strip()


async def _edit(query, text: str) -> bool:
	"""把确认卡片改成新文案并移除按钮；失败只记日志。"""
	try:
		await query.edit_message_reply_markup(reply_markup=None)
	except Exception:
		logger.debug("移除公告确认按钮失败", exc_info=True)
	try:
		await query.edit_message_text(text, reply_markup=None)
		return True
	except Exception:
		logger.warning("编辑公告确认消息失败", exc_info=True)
		return False


async def _send_report(context: ContextTypes.DEFAULT_TYPE, query, report: str) -> None:
	"""优先编辑确认卡片为结果；编辑失败就补发一条新消息。"""
	if await _edit(query, report):
		return
	message = getattr(query, "message", None)
	chat_id = getattr(message, "chat_id", None)
	if chat_id is None:
		return
	try:
		await context.bot.send_message(chat_id=chat_id, text=report)
	except Exception:
		logger.warning("发送公告结果消息失败", exc_info=True)


async def notice_confirm(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	"""ncy;token：确认后真正群发公告。"""
	query = update.callback_query
	user = update.effective_user
	if query is None or user is None:
		return

	token = _token(data)
	entry = get_pending_notice(token)
	if entry is None:
		await query.answer(EXPIRED_ALERT, show_alert=True)
		await _edit(query, EXPIRED_TEXT)
		return
	if entry.admin_id != user.id:
		await query.answer(NOT_OWNER_ALERT, show_alert=True)
		return

	decision = await transit_admin_policy(context.bot).check(user.id)
	if not decision.allowed:
		logger.warning(
			"非管理员尝试确认公告 user=%s status=%s", user.id, decision.status)
		await query.answer(DENIED, show_alert=True)
		return

	entry = pop_pending_notice(token)
	if entry is None:
		await query.answer(EXPIRED_ALERT, show_alert=True)
		await _edit(query, EXPIRED_TEXT)
		return

	await query.answer()
	total = len(entry.user_ids)
	await _edit(query, SENDING.format(total=total))
	ok, failed = await broadcast_notice(context.bot, list(entry.user_ids), entry.text)
	report = SENT.format(ok=ok, failed=failed, total=total)
	logger.info(
		"管理员发送公告 user=%s total=%s ok=%s failed=%s",
		user.id, total, ok, failed)
	await _send_report(context, query, report)


async def notice_cancel(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	"""ncn;token：取消发送，仅发起人可操作。"""
	query = update.callback_query
	user = update.effective_user
	if query is None or user is None:
		return

	token = _token(data)
	entry = get_pending_notice(token)
	if entry is None:
		await query.answer(EXPIRED_ALERT, show_alert=True)
		await _edit(query, EXPIRED_TEXT)
		return
	if entry.admin_id != user.id:
		await query.answer(NOT_OWNER_ALERT, show_alert=True)
		return

	pop_pending_notice(token)
	await query.answer("已取消")
	await _edit(query, CANCELLED)
