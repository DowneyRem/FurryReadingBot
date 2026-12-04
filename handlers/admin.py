"""中转频道准入与授权：入群发提示 + 记名册；`/promote` 批量授权。

产品语义（自动授权已取消：进频道不等于拿权限）：

	left → member（新成员加入）  → 记进成员名册，并在频道里发「私聊 /promote」提示
	离开 / 被踢                  → 从名册里删掉
	member / administrator / restricted 互转 → 手动调整不插手；升成管理员的也记进名册
	私聊 /promote                → 发起人优先（本人不是管理员就先授他自己），再给名册里
	                               所有原本没有管理权限的成员批量授权；已是管理员的人
	                               现查现排，不重复授权、不发提示
	授权完成后                   → 私聊通知每个新拿到权限的人；发起人另外收到汇总

Telegram 没有「列出频道全体成员」的接口，名册只能靠 `chat_member` 更新累积
（见 `storage/transit_members.py`）；Bot 上线前就已入群的人需要手工补进
`data/transit_members.json`，或者在频道里退群重进一次。

触发源是 `chat_member` 更新，只有频道管理员才会收到这类更新，所以这条链路
本身就要求 Bot 一直在频道里。Telegram 默认**不推送**这类更新，`bot.py` 里
用 `ALLOWED_UPDATES` 显式订阅了它。

真正调用 Telegram 的部分在 `handlers.telegram.admin`，本模块只管判断
「该不该发提示 / 给谁授权」和回执文案，便于单测。
"""

from __future__ import annotations

import asyncio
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
from handlers.telegram.admin import SUPPORTED_CHAT_TYPES, chat_type_name
from policy.admin import ADMIN_STATUSES, is_admin_status
from storage import get_transit_members


logger = logging.getLogger(__name__)

# 加进来之前的状态：本来不在频道里（`kicked` = 被踢后再拉回来，等同于重新加入）
ABSENT_STATUSES = frozenset({"left", "kicked"})
# 加进来之后的状态：member / restricted（受限成员也算在频道里）
JOINED_STATUSES = frozenset({"member", "restricted"})
# 可被批量授权的成员状态：人在频道里、但还没有管理权限
MEMBER_STATUSES = frozenset({"member", "restricted"})

# 私聊 `/promote` 的拒绝 / 结果文案
PRIVATE_ONLY = "⚠️ 请私聊 Bot 发送 /promote"
NO_TRANSIT = "⚠️ 未配置中转频道，暂时无法申请管理权限"
NOT_IN_TRANSIT = "⚠️ 你还不在中转频道，先加入频道再申请管理权限"
NOT_MEMBER = "⚠️ 暂时查不到你在中转频道的成员状态（Bot 可能不是频道管理员），请稍后重试"
ADMIN_QUERY_FAILED = "⚠️ 查不到中转频道管理员列表，本次已中止"
NO_TARGETS = "ℹ️ 中转频道里没有需要授权的成员"
PROMOTE_START = "⏳ 开始授权（{total} 人）……"
PROMOTE_SUMMARY = (
	"✅ /promote 完成：名册 {total} 人，成功 {ok} 人，"
	"失败 {fail} 人，已是管理员跳过 {skipped} 人，私聊通知 {notified} 人")
# 私聊发给「这次真的拿到权限」的人；发起人自己只看汇总，不重复收一条
PROMOTED_DM = "✅ 你已获得中转频道管理权限（由 {inviter} 通过 /promote 授予）"
# 逐个授权之间的间隔：Telegram 对 promoteChatMember 有限流
PROMOTE_INTERVAL_SECONDS = 0.05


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
	# restricted 的 is_member=False 表示「人被限制但还不在群里」，不算加入
	return getattr(change.new_chat_member, "is_member", True) is not False


def is_transit_member(member: Any) -> bool:
	"""成员是不是「人在中转频道里」：member / restricted 且 is_member 不为 False。"""
	if _status_name(member) not in MEMBER_STATUSES:
		return False
	return getattr(member, "is_member", True) is not False


def user_link(user: Any) -> str:
	"""`tg://user` 链接；昵称可能带 ``&`` / ``<`` / ``>``，必须转义。"""
	return f'<a href="tg://user?id={user.id}">{html.escape(user_name(user))}</a>'


def join_hint_text(bot_username: str = "") -> str:
	"""新成员入群提示：私聊 Bot 发 `/promote` 就能拿管理权限。

	带 Bot 的 `t.me` 链接，省得对方再去搜；拿不到 username 就只写命令。
	"""
	lines = [
		"#中转频道新成员",
		"想获得本频道管理权限：私聊 Bot 发送 /promote",
	]
	if bot_username:
		lines.append(f"👉 https://t.me/{bot_username}")
	return "\n".join(lines)


def batch_log_text(user: Any, ok: int, fail: int) -> str:
	"""批量授权的回执：只留一条汇总，不逐人发消息。"""
	result = f"成功 {ok} 人" + (f"，失败 {fail} 人" if fail else "")
	return "\n".join([
		"#中转频道批量授权",
		f"发起人：{user_link(user)}",
		result,
	])


def _member_store():
	"""成员名册；读取失败返回 None（不能因为存储问题挡住入群提示）。"""
	try:
		return get_transit_members()
	except Exception:
		logger.warning("中转频道成员名册不可用", exc_info=True)
		return None


def remember_member(user: Any) -> None:
	"""把一位频道成员记进名册（入群、以及发起 `/promote` 时调用）。"""
	store = _member_store()
	if store is None:
		return
	try:
		store.remember(user.id, user_name(user))
	except Exception:
		logger.warning(
			"记录中转频道成员失败 user=%s",
			getattr(user, "id", ""), exc_info=True)


def forget_member(user_id: Any) -> None:
	"""成员离开 / 被踢：从名册里删掉。"""
	store = _member_store()
	if store is None:
		return
	try:
		store.forget(user_id)
	except Exception:
		logger.warning("移除中转频道成员失败 user=%s", user_id, exc_info=True)


def member_ids() -> list[str]:
	"""名册里的全部 user_id；读取失败按空名单处理。"""
	store = _member_store()
	if store is None:
		return []
	try:
		return store.user_ids()
	except Exception:
		logger.warning("读取中转频道成员名册失败", exc_info=True)
		return []


def remember_admins(admin_ids: set[str]) -> None:
	"""把现查到的管理员也写进名册。

	管理员现在不参与授权（`/promote` 会跳过），但先记下来，
	以后谁被降权成普通成员，`/promote` 仍然覆盖得到他。
	"""
	store = _member_store()
	if store is None or not admin_ids:
		return
	try:
		store.remember_many(admin_ids)
	except Exception:
		logger.warning("记录中转频道管理员失败", exc_info=True)


async def notify_promoted(bot: Any, user_id: str | int, inviter: Any) -> bool:
	"""私聊告诉刚拿到权限的人；失败（没启动过 Bot / 拉黑）只记日志。"""
	try:
		await bot.send_message(
			chat_id=int(user_id),
			text=PROMOTED_DM.format(inviter=user_name(inviter)),
		)
		return True
	except Exception:
		logger.info("私聊通知授权结果失败 user=%s", user_id, exc_info=True)
		return False


async def on_member_joined(
		update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""`chat_member`：维护成员名册，并给新成员发「私聊 /promote」提示。

	这里**不再授权**：进频道只代表「可以申请」，权限要本人私聊发 `/promote`。
	"""
	change = update.chat_member
	if change is None:
		logger.debug("不是 chat_member（my_chat_member 等），跳过")
		return
	if not is_transit_chat(change.chat):
		logger.debug("chat_member 不是中转频道，跳过 chat=%s", change.chat.id)
		return

	name = chat_type_name(change.chat.type)
	if name not in SUPPORTED_CHAT_TYPES:
		logger.warning(
			"中转频道 %s 是 %s，Telegram 不支持在这里加管理员，不记录成员",
			change.chat.id, name or "未知")
		return

	status = _status_name(change.new_chat_member)
	# 离开 / 被踢：从名册里删掉，`/promote` 不再尝试给 TA 授权
	if status in ABSENT_STATUSES:
		forget_member(change.new_chat_member.user.id)
		return

	user = change.new_chat_member.user
	if getattr(user, "is_bot", False):
		logger.info("跳过机器人成员 user=%s：机器人加不了管理员", user.id)
		return

	# 手动升成管理员也记进名册：以后被降权成普通成员，`/promote` 还能覆盖到他
	if status in ADMIN_STATUSES:
		remember_member(user)
		logger.info(
			"中转频道成员 %s（#u%s）已是管理员，记入名册", user_name(user), user.id)
		return

	if not is_new_member(change):
		# 中转频道里的成员变动本来就少，这里用 INFO 方便排查「为什么没发提示」
		logger.info(
			"中转频道成员变动，不发提示：user=%s %s → %s",
			user.id,
			_status_name(change.old_chat_member),
			status)
		return

	remember_member(user)
	logger.info("中转频道新成员 %s（#u%s），已记入名册", user_name(user), user.id)
	await send_transit_message(
		context,
		join_hint_text(str(getattr(context.bot, "username", "") or "")),
	)


async def _admin_ids(bot: Any) -> set[str] | None:
	"""当前中转频道管理员 ID 集合；查不到返回 None。

	查不到时必须中止：`promote_chat_member` 会把 `can_promote_members=False`
	一起写进去，对被误当成普通成员的现有管理员等于**降权**。
	"""
	try:
		admins = await bot.get_chat_administrators(TRANSIT_CHANNEL)
	except Exception:
		logger.warning("查询中转频道管理员失败", exc_info=True)
		return None
	return {str(getattr(item.user, "id", "")) for item in admins}


async def promote_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/promote：给中转频道里所有「原本没有管理权限」的成员批量授权。

	只认私聊（频道里发没有「发起人」，也拿不到可回复的会话）。
	流程：确认发起人在频道里 → 拉一次管理员列表 → 遍历成员名册，
	跳过已是管理员的，逐个授予除「添加新管理员」外的全部权限。

	Telegram 不提供「列出全体成员」的接口，名册由 `chat_member` 累积；
	发起人自己也会补进名册，所以至少本人这一条一定覆盖得到。
	"""
	message = update.effective_message
	user = update.effective_user
	if message is None or user is None:
		return

	chat = update.effective_chat
	if chat_type_name(getattr(chat, "type", None)) != "private":
		await message.reply_text(PRIVATE_ONLY)
		return

	if not TRANSIT_CHANNEL:
		await message.reply_text(NO_TRANSIT)
		return

	try:
		transit = await context.bot.get_chat(TRANSIT_CHANNEL)
		member = await context.bot.get_chat_member(TRANSIT_CHANNEL, user.id)
	except Exception:
		logger.warning(
			"查询中转频道成员失败 chat=%s user=%s",
			TRANSIT_CHANNEL, user.id, exc_info=True)
		await message.reply_text(NOT_MEMBER)
		return

	if not (is_admin_status(_status_name(member)) or is_transit_member(member)):
		await message.reply_text(NOT_IN_TRANSIT)
		return

	# 发起人自己也记进名册：历史成员可能不在名册里
	remember_member(user)

	admins = await _admin_ids(context.bot)
	if admins is None:
		await message.reply_text(ADMIN_QUERY_FAILED)
		return

	# 管理员也写进名册：以后谁被降权，`/promote` 还能覆盖到
	bot_id = str(getattr(context.bot, "id", "") or "")
	remember_admins(admins - {bot_id})

	ids = member_ids()
	caller_id = str(user.id)
	targets = [uid for uid in ids if uid not in admins]
	# 发起人优先：在频道里且不是管理员时，先给他授权，再处理其他人
	targets.sort(key=lambda uid: uid != caller_id)
	skipped = len(ids) - len(targets)
	if not targets:
		await message.reply_text(NO_TARGETS)
		return

	await message.reply_text(PROMOTE_START.format(total=len(targets)))
	ok = fail = notified = 0
	for uid in targets:
		if not await promote_to_transit_admin(
				context.bot, transit.id, uid, chat_type=transit.type):
			fail += 1
		else:
			ok += 1
			clear_membership_cache(uid)
			# 发起人自己看汇总就够了，不重复发一条私聊
			if uid != caller_id and await notify_promoted(context.bot, uid, user):
				notified += 1
		if PROMOTE_INTERVAL_SECONDS:
			await asyncio.sleep(PROMOTE_INTERVAL_SECONDS)

	logger.info(
		"/promote 完成 user=%s ok=%s fail=%s skipped=%s notified=%s",
		user.id, ok, fail, skipped, notified)
	await message.reply_text(PROMOTE_SUMMARY.format(
		total=len(ids), ok=ok, fail=fail, skipped=skipped, notified=notified))
	await send_transit_message(
		context,
		batch_log_text(user, ok, fail),
		parse_mode=ParseMode.HTML,
	)

