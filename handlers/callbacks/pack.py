"""`/pack` 的时间段按钮回调：pk;<名称>。"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from handlers.pack import DENIED, start_pack
from handlers.telegram import transit_admin_policy
from services import parse_period


logger = logging.getLogger(__name__)


async def pack_period(
	update: Update, context: ContextTypes.DEFAULT_TYPE,
	*, data: str,
) -> None:
	"""pk;2026 / pk;2026H1 / pk;2026S1 / pk;202601：仅管理员。"""
	query = update.callback_query
	user = update.effective_user
	if query is None or user is None:
		return

	decision = await transit_admin_policy(context.bot).check(user.id)
	if not decision.allowed:
		logger.warning(
			"非管理员尝试打包 user=%s status=%s", user.id, decision.status)
		await query.answer(DENIED, show_alert=True)
		return

	period = parse_period(data.partition(";")[2])
	if period is None:
		await query.answer("打包参数无效", show_alert=True)
		return
	await query.answer()
	await start_pack(update, context, period, message=query.message)
