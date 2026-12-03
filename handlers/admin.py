"""中转频道新成员自动授权：加入即升管理员（不含「添加新管理员」）。

产品语义（管理员只在中转频道点按钮，不该再手工拉一遍权限）：

	left → member（新成员加入）      → 授予除 can_promote_members 外的全部权限
	member / administrator / restricted 之间互转 → 是管理员的手动调整，不插手
	（否则「撤销管理员」一分钟内就会被自动加回来）

触发源是 `chat_member` 更新，只有频道管理员才会收到这类更新，所以这条链路
本身就要求 Bot 一直在频道里。Telegram 默认**不推送**这类更新，`bot.py` 里
用 `ALLOWED_UPDATES` 显式订阅了它。

真正调用 Telegram 的部分在 `handlers.telegram.admin`，本模块只管判断
「该不该授权」、成功后发一条回执，便于单测。
"""

from __future__ import annotations

import html
import logging
from typing import Any

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from config import TRANSIT_CHANNEL
from handlers.telegram import (
	clear_membership_cache,
	promote_to_transit_admin,
	send_transit_message,
)


logger = logging.getLogger(__name__)

# 加进来之前的状态：只认「本来不在频道里」，才算新成员加入
ABSENT_STATUSES = frozenset({"left"})
# 加进来之后的状态：member / restricted（受限成员也算在频道里）
JOINED_STATUSES = frozenset({"member", "restricted"})
# Telegram 只在这两种聊天里提供「加管理员」
PROMOTABLE_CHAT_TYPES = frozenset({"channel", "supergroup"})


def _value(name: Any) -> str:
	"""状态 / 聊天类型可能是字符串，也可能是 PTB 的枚举。"""
	return str(getattr(name, "value", name) or "").lower()


def user_name(user: Any) -> str:
	"""`名字 姓氏`，都没有就退回 ID。"""
	full = " ".join(filter(None, (
		str(getattr(user, "first_name", "") or ""),
		str(getattr(user, "last_name", "") or ""),
	)))
	return full or str(getattr(user, "id", ""))


def is_transit_chat(chat: Any) -> bool:
	"""`TRANSIT_CHANNEL` 可能是 `-100…` 数字 ID，也可能是 `@username`。"""
	target = str(TRANSIT_CHANNEL or "").strip()
	if not target:
		return False
	if target.startswith("@"):
		username = str(getattr(chat, "username", "") or "")
		return f"@{username}".lower() == target.lower()
	return str(getattr(chat, "id", "")) == target


def is_new_member(change: Any) -> bool:
	"""这次成员变更是不是「新成员加入」。"""
	before = _value(getattr(change.old_chat_member, "status", ""))
	after = _value(getattr(change.new_chat_member, "status", ""))
	return before in ABSENT_STATUSES and after in JOINED_STATUSES


def joined_log_text(user: Any) -> str:
	"""自动授权的回执文案：动作标签一行 + 用户名（挂 tg 链接）一行。

	发送时用 HTML 解析：昵称可能带 ``&`` / ``<`` / ``>``，必须转义。
	"""
	linked = f'<a href="tg://user?id={user.id}">{html.escape(user_name(user))}</a>'
	return "\n".join(["#中转频道自动授权", f"{linked} 已自动授权"])


async def on_member_joined(
		update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""`chat_member`：新成员进中转频道就授予管理权限。"""
	change = update.chat_member
	if change is None or not is_transit_chat(change.chat):
		return
	if not is_new_member(change):
		return

	user = change.new_chat_member.user
	if getattr(user, "is_bot", False):
		logger.info("跳过机器人成员 user=%s：不给机器人自动授权", user.id)
		return

	chat_type = _value(change.chat.type)
	if chat_type not in PROMOTABLE_CHAT_TYPES:
		logger.warning(
			"中转频道 %s 是 %s，Telegram 不支持在这里加管理员",
			change.chat.id, chat_type or "未知")
		return

	if not await promote_to_transit_admin(
			context.bot, change.chat.id, user.id, chat_type=chat_type):
		return

	# 不清缓存的话，这位新管理员最长 60 秒内仍会被当成普通成员
	clear_membership_cache(user.id)
	logger.info(
		"中转频道新成员 %s（#u%s）已自动授予管理权限", user_name(user), user.id)
	await send_transit_message(
		context,
		joined_log_text(user),
		parse_mode=ParseMode.HTML,
	)
