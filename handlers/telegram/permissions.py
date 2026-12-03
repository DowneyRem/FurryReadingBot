"""Bot 在中转频道的自身权限自检。

新成员自动授权要求 Bot 自己拥有要授予的权限（Telegram 不允许把管理员自己没有
的权限授出去），所以启动时先看自己是不是管理员、缺了哪几项；缺了就发一条
`✅ / ❌` 清单到中转频道，方便直接在客户端补权限。

目前只查 4 项（频道）：发送消息 / 编辑消息 / 删除消息 / 添加管理员。
群组没有「发送消息」「编辑消息」两个开关，只查剩下的两项。
"""

from __future__ import annotations

import logging
from typing import Any

from config import TRANSIT_CHANNEL
from handlers.telegram.admin import chat_type_name
from handlers.telegram.transit import send_transit_text
from policy.admin import is_admin_status


logger = logging.getLogger(__name__)

# (ChatMemberAdministrator 字段, 中文名)；频道里查这 4 项
CHANNEL_CHECKS = (
	("can_post_messages", "发送消息"),
	("can_edit_messages", "编辑消息"),
	("can_delete_messages", "删除消息"),
	("can_promote_members", "添加管理员"),
)
# 群组没有「发送消息 / 编辑消息」两个开关，只查通用的两项
GROUP_CHECKS = (
	("can_delete_messages", "删除消息"),
	("can_promote_members", "添加管理员"),
)


def checked_rights(chat_type: Any) -> tuple[tuple[str, str], ...]:
	"""按聊天类型挑要检查的权限项。"""
	if chat_type_name(chat_type) == "channel":
		return CHANNEL_CHECKS
	return GROUP_CHECKS


def rights_report(member: Any, chat_type: Any) -> list[tuple[bool, str]]:
	"""逐项判断 Bot 自己有没有这项权限；不是管理员则全算缺。"""
	status = str(getattr(member, "status", "") or "")
	if status == "creator":
		# 频道主天然全有；`ChatMemberOwner` 上也没有 can_* 字段
		return [(True, label) for _, label in checked_rights(chat_type)]

	admin = is_admin_status(status)
	return [
		(admin and bool(getattr(member, field, False)), label)
		for field, label in checked_rights(chat_type)
	]


def report_text(report: list[tuple[bool, str]]) -> str:
	"""`⚠️ 标题 + ✅ / ❌ 清单`；只在缺权限时才发，所以标题直接写结论。"""
	lines = ["⚠️ Bot 在中转频道权限不足", ""]
	lines.extend(f"{'✅' if ok else '❌'} {label}" for ok, label in report)
	return "\n".join(lines)


async def check_transit_rights(application: Any) -> None:
	"""`post_init`：启动时自检中转频道权限，缺了就在频道里发清单。

	自检失败（查不到频道 / 不是管理员看不到成员）只记日志，绝不能拦住启动：
	Bot 起不来，管理员连这条提示都看不到。
	"""
	bot = application.bot
	if not TRANSIT_CHANNEL:
		logger.info("未配置中转频道，跳过权限自检")
		return

	try:
		chat = await bot.get_chat(TRANSIT_CHANNEL)
		member = await bot.get_chat_member(TRANSIT_CHANNEL, bot.id)
	except Exception:
		logger.warning("中转频道权限自检失败", exc_info=True)
		return

	report = rights_report(member, getattr(chat, "type", None))
	missing = [label for ok, label in report if not ok]
	if not missing:
		logger.info("中转频道权限自检通过")
		return

	logger.warning("中转频道缺少权限：%s", "、".join(missing))
	await send_transit_text(bot, report_text(report))
