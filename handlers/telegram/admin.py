"""中转频道授予管理权限：把新成员升成管理员。

产品语义：**除了「添加新管理员」（`can_promote_members`）之外全给**。
`is_anonymous` 也不开——那是「匿名身份」，不是管理能力，审核回执得对得上人。

Bot API 的权限项分聊天类型（见 `promoteChatMember`）：

	频道专属      can_post_messages / can_edit_messages / can_manage_direct_messages
	群组专属      can_pin_messages / can_manage_topics / can_manage_tags
	两种都支持    can_manage_chat / can_change_info / can_delete_messages / …

所以按 `chat.type` 只传对应的那一组，不给不支持的聊天类型塞参数。

前提：Bot 自己在中转频道是管理员，并且**拥有这里要授予的每一项权限
（含「添加新管理员」）**——Telegram 不允许把管理员自己没有的权限授出去，
缺权限时接口会报错。失败只记日志、返回 False：一次授权失败不该打断轮询。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from telegram.error import RetryAfter

from handlers.telegram.takedown import chat_target


logger = logging.getLogger(__name__)

# 频道 / 群组都支持的管理权限
_COMMON_RIGHTS: dict[str, bool] = {
	"can_manage_chat": True,
	"can_change_info": True,
	"can_delete_messages": True,
	"can_restrict_members": True,
	"can_invite_users": True,
	"can_manage_video_chats": True,
	"can_post_stories": True,
	"can_edit_stories": True,
	"can_delete_stories": True,
}
# 频道专属
_CHANNEL_RIGHTS: dict[str, bool] = {
	"can_post_messages": True,
	"can_edit_messages": True,
	"can_manage_direct_messages": True,
}
# 群组 / 超级群组专属
_GROUP_RIGHTS: dict[str, bool] = {
	"can_pin_messages": True,
	"can_manage_topics": True,
	"can_manage_tags": True,
}
# 明确不授予的两项：加新管理员是这次特意留出的口子；匿名不是管理能力
_DENIED_RIGHTS: dict[str, bool] = {
	"can_promote_members": False,
	"is_anonymous": False,
}
# PTB 22.8 还没收录这个参数，用 api_kwargs 透传（Bot API 10.0 起的「欢迎消息」权限）
_EXTRA_RIGHTS: dict[str, bool] = {"can_send_welcome_messages": True}
# Telegram 只在这两种聊天里提供「加管理员」，普通群组调这个接口必失败
SUPPORTED_CHAT_TYPES = frozenset({"channel", "supergroup"})


def chat_type_name(chat_type: Any) -> str:
	"""`chat.type` 可能是字符串，也可能是 `telegram.ChatType` 枚举。"""
	return str(getattr(chat_type, "value", chat_type) or "").lower()


def admin_rights(chat_type: Any) -> dict[str, bool]:
	"""按聊天类型返回「除添加新管理员外全部」的管理权限。

	`chat_type` 不可省略：拿不准聊天类型时按群组给权限，会把频道专属参数漏掉。
	"""
	rights = dict(_COMMON_RIGHTS)
	if chat_type_name(chat_type) == "channel":
		rights.update(_CHANNEL_RIGHTS)
	else:
		rights.update(_GROUP_RIGHTS)
	rights.update(_DENIED_RIGHTS)
	return rights


async def promote_to_transit_admin(
		bot: Any,
		chat_id: str | int,
		user_id: str | int,
		*,
		chat_type: Any) -> bool:
	"""把一位成员升成管理员；成功返回 True，失败只记日志并返回 False。

	`chat_id` 支持 `-100…` 数字 ID（字符串也行）与 `@channel` 用户名。
	普通群组（`group`）不支持加管理员，这里直接挡掉，不去撞 Telegram 的报错。
	撞上限流（`RetryAfter`）等一轮再试一次，仍失败才放弃。
	"""
	name = chat_type_name(chat_type)
	if name not in SUPPORTED_CHAT_TYPES:
		logger.warning(
			"中转频道 %s 是 %s，Telegram 不支持在这里加管理员",
			chat_id, name or "未知")
		return False

	rights = admin_rights(name)
	try:
		await _promote(bot, chat_id, user_id, rights)
	except RetryAfter as exc:
		wait = _seconds(exc.retry_after)
		logger.info("授予中转频道管理权限被限流，%.0f 秒后重试 user=%s", wait, user_id)
		await asyncio.sleep(wait)
		try:
			await _promote(bot, chat_id, user_id, rights)
		except Exception:
			_warn_failure(chat_id, user_id)
			return False
	except Exception:
		_warn_failure(chat_id, user_id)
		return False

	logger.info("已授予中转频道管理权限 chat=%s user=%s", chat_id, user_id)
	return True


async def _promote(
		bot: Any, chat_id: str | int, user_id: str | int,
		rights: dict[str, bool]) -> None:
	"""真正打 Telegram；成功即返回，失败抛给调用方分类处理。"""
	await bot.promote_chat_member(
		chat_id=chat_target(chat_id),
		user_id=int(user_id),
		api_kwargs=dict(_EXTRA_RIGHTS),
		**rights,
	)


def _seconds(value: Any) -> float:
	"""`RetryAfter.retry_after` 可能是 timedelta，也可能是秒数。"""
	return value.total_seconds() if hasattr(value, "total_seconds") else float(value)


def _warn_failure(chat_id: str | int, user_id: str | int) -> None:
	logger.warning(
		"授予中转频道管理权限失败 chat=%s user=%s：Bot 需要在该频道是管理员，"
		"且拥有要授予的全部权限（含「添加新管理员」）",
		chat_id, user_id, exc_info=True)
