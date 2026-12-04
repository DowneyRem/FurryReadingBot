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

# 加进来之前的状态：本来不在频道里（`kicked` = 被踢后再拉回来，等同于重新加入）
ABSENT_STATUSES = frozenset({"left", "kicked"})
# 加进来之后的状态：member / restricted（受限成员也算在频道里）
JOINED_STATUSES = frozenset({"member", "restricted"})


def _status_name(member: Any) -> str:
	"""`chat_member.status` 可能是字符串，也可能是 PTB 的枚举。"""
	return str(getattr(member, "status", "") or "").lower()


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
	before = _status_name(change.old_chat_member)
	after = _status_name(change.new_chat_member)
	if before not in ABSENT_STATUSES or after not in JOINED_STATUSES:
		return False
	# restricted 的 is_member=False 表示「人被限制但还不在群里」，不该授权
	return getattr(change.new_chat_member, "is_member", True) is not False


def joined_log_text(user: Any) -> str:
	"""自动授权的回执文案：动作标签一行 + 用户名（挂 tg 链接）一行。

	发送时用 HTML 解析：昵称可能带 ``&`` / ``<`` / ``>``，必须转义。
	"""
	linked = f'<a href="tg://user?id={user.id}">{html.escape(user_name(user))}</a>'
	return "\n".join(["#中转频道自动授权", f"{linked} 已自动授权"])


def failed_log_text(user: Any) -> str:
	"""自动授权失败的回执：先说明失败，再指向 `/check` 查权限。

	没有这条的话，权限不足只写日志，管理员在频道里看不到任何反应。
	"""
	linked = f'<a href="tg://user?id={user.id}">{html.escape(user_name(user))}</a>'
	return "\n".join([
		"#中转频道自动授权",
		f"❌ {linked} 自动授权失败",
		"请检查 Bot 的频道权限（发 /check 查看）",
	])


async def on_member_joined(
		update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""`chat_member`：新成员进中转频道就授予管理权限。"""
	change = update.chat_member
	if change is None:
		logger.debug("不是 chat_member（my_chat_member 等），跳过")
		return
	if not is_transit_chat(change.chat):
		logger.debug("chat_member 不是中转频道，跳过 chat=%s", change.chat.id)
		return
	if not is_new_member(change):
		# 中转频道里的成员变动本来就少，这里用 INFO 方便排查「为什么没授权」
		logger.info(
			"中转频道成员变动，不授权：user=%s %s → %s",
			change.new_chat_member.user.id,
			_status_name(change.old_chat_member),
			_status_name(change.new_chat_member))
		return

	user = change.new_chat_member.user
	if getattr(user, "is_bot", False):
		logger.info("跳过机器人成员 user=%s：不给机器人自动授权", user.id)
		return

	logger.info("中转频道新成员 %s（#u%s），开始授权", user_name(user), user.id)
	# 普通群组不支持加管理员：适配层会挡掉并记日志，这里照常往下走
	if not await promote_to_transit_admin(
			context.bot, change.chat.id, user.id, chat_type=change.chat.type):
		await send_transit_message(
			context, failed_log_text(user), parse_mode=ParseMode.HTML)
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
