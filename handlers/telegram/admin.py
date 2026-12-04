"""中转频道授予管理权限：只给审核需要的最小集合。

产品语义：**只授审核相关的 4 项**——管理聊天 / 发消息 / 编辑消息 / 删除消息。
`is_anonymous` 也不开——那是「匿名身份」，不是管理能力，审核回执得对得上人。

不授改频道信息 / 邀请用户 / 限制成员 / 故事 / 私信 / 视频聊天：
这些权限 Bot 自己通常也没有（授出会直接 `Right_forbidden`），
而且给每个申请者这些能力是明显的权限扩散。

注意 `can_restrict_members` **必须显式传 False**：广播频道（`chat.type == channel`）
的 promotion 在缺省该项时会被 Bot API 自动补成 True
（见 telegram-bot-api `process_promote_chat_member_query`），Bot 自己没有
「限制成员」权限就会直接 `Right_forbidden`——这是「只授 4 项却仍然失败」的真正原因。

Bot API 的权限项分聊天类型（见 `promoteChatMember`）：

	频道专属      can_post_messages / can_edit_messages
	群组专属      can_pin_messages
	两种都支持    can_manage_chat / can_delete_messages

所以按 `chat.type` 只传对应的那一组，不给不支持的聊天类型塞参数。

前提：Bot 自己在中转频道是管理员，并且**拥有这里要授予的每一项权限
（含「添加新管理员」）**——Telegram 不允许把管理员自己没有的权限授出去，
缺权限时接口会报 `Right_forbidden`。失败只记日志、返回 False：
一次授权失败不该打断轮询。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from telegram.error import RetryAfter

from handlers.telegram.takedown import chat_target


logger = logging.getLogger(__name__)

# 审核够用的最小集合：Bot 在频道里能稳定拿到、也确实用得上
_COMMON_RIGHTS: dict[str, bool] = {
	"can_manage_chat": True,
	"can_delete_messages": True,
}
# 频道专属：发消息 / 编辑消息（编辑别人的消息 = 审核台改卡片）
_CHANNEL_RIGHTS: dict[str, bool] = {
	"can_post_messages": True,
	"can_edit_messages": True,
}
# 群组 / 超级群组专属：置顶审核卡片
_GROUP_RIGHTS: dict[str, bool] = {
	"can_pin_messages": True,
}
# 明确不授予的三项：加新管理员是这次特意留出的口子；匿名不是管理能力；
# can_restrict_members 必须显式传 False —— 广播频道的 promotion 缺省会被
# Bot API 自动补成 True，Bot 没有这项权限就会 Right_forbidden。
_DENIED_RIGHTS: dict[str, bool] = {
	"can_promote_members": False,
	"can_restrict_members": False,
	"is_anonymous": False,
}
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
