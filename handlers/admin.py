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
from typing import Any, Iterable

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import ContextTypes

from config import TRANSIT_CHANNEL
from handlers.telegram import (
	clear_admin_commands,
	clear_membership_cache,
	promote_to_transit_admin,
	send_transit_message,
	set_admin_commands,
)
from handlers.telegram.admin import SUPPORTED_CHAT_TYPES, chat_type_name
from policy.admin import ADMIN_STATUSES, is_admin_status
from storage import get_transit_members


logger = logging.getLogger(__name__)

# 加进来之前的状态：本来不在频道里（`kicked` = 被踢后再拉回来，等同于重新加入）
ABSENT_STATUSES = frozenset({"left", "kicked"})
# 人在频道里、可以被授权的状态（`restricted` 也算在频道里，合并了原来的
# JOINED_STATUSES / MEMBER_STATUSES 两份同值常量）
MEMBER_STATUSES = frozenset({"member", "restricted"})

# 私聊 `/promote` 的拒绝 / 结果文案
PRIVATE_ONLY = "⚠️ 请私聊 Bot 发送 /promote"
NO_TRANSIT = "⚠️ 未配置中转频道，暂时无法申请管理权限"
NOT_IN_TRANSIT = "⚠️ 你还不在中转频道，先加入频道再申请管理权限"
NOT_MEMBER = "⚠️ 暂时查不到你在中转频道的成员状态（Bot 可能不是频道管理员），请稍后重试"
ADMIN_QUERY_FAILED = "⚠️ 查不到中转频道管理员列表，本次已中止"
NO_TARGETS = "ℹ️ 中转频道里没有需要授权的成员"
PROMOTE_BUSY = "⏳ 已有 /promote 正在执行，请稍后再试"
PROMOTE_USAGE = (
	"用法：/promote [用户名或用户 UID]；不带参数 = 给频道内所有非管理员授权")
TARGET_NOT_FOUND = (
	"⚠️ 名册里找不到这个用户名：改用数字 UID，或让对方先私聊发一次 /promote")
TARGET_NOT_MEMBER = "⚠️ 这个用户不在中转频道里（或查询失败）：先把 TA 拉进频道"
TARGET_ALREADY = "✅ {name} 已经是管理员"
TARGET_DONE = "✅ 已给 {name} 授予中转频道管理权限"
TARGET_FAILED = "❌ 给 {name} 授权失败：Bot 可能缺少要授予的权限（发 /check 查看）"
PROMOTE_START = "⏳ 开始授权（{total} 人）……"
PROMOTE_SUMMARY = (
	"✅ /promote 完成：名册 {total} 人，成功 {ok} 人，"
	"失败 {fail} 人，已是管理员跳过 {skipped} 人，私聊通知 {notified} 人")
# 私聊发给「这次真的拿到权限」的人；发起人自己只看汇总，不重复收一条
PROMOTED_DM = "✅ 你已获得中转频道管理权限（由 {inviter} 通过 /promote 授予）"
# 逐个授权之间的间隔：Telegram 对 promoteChatMember 有限流
PROMOTE_INTERVAL_SECONDS = 0.05
# 并发互斥：一次 /promote 会调用很多次 Telegram，两个同时跑只会互相打架
_promote_lock = asyncio.Lock()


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


def is_new_member(change: Any, status: str | None = None) -> bool:
	"""这次成员变更是不是「新成员加入」。

	`status` 可以传已解析好的新状态，避免调用方重复解析 `_status_name`。
	"""
	before = _status_name(change.old_chat_member)
	after = status or _status_name(change.new_chat_member)
	if before not in ABSENT_STATUSES or after not in MEMBER_STATUSES:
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
	"""新成员入群提示：点深链直接申请管理权限。

	`?start=promote` 会让 Telegram 打开 Bot 并自动发送 `/start promote`，
	Bot 侧把它当作「只给自己授权」；拿不到 username 时退回手打命令。
	"""
	lines = [
		"#中转频道新成员",
		"想获得本频道管理权限：点下面的链接直接申请",
	]
	if bot_username:
		lines.append(f"👉 https://t.me/{bot_username}?start=promote")
	else:
		lines.append("👉 私聊 Bot 发送 /promote")
	return "\n".join(lines)


def batch_log_text(user: Any, ok: int, fail: int) -> str:
	"""批量授权的回执：只留一条汇总，不逐人发消息。"""
	result = f"成功 {ok} 人" + (f"，失败 {fail} 人" if fail else "")
	return "\n".join([
		"#中转频道批量授权",
		f"发起人：{user_link(user)}",
		result,
	])


def _call_store(method: str, *args: Any) -> Any:
	"""调用名册方法；名册不可用 / 抛错一律记日志并返回 None。

	一处兜住「存储坏了不能挡住入群提示 / 授权」的边界，四个包装函数因此都只有一行。
	"""
	try:
		store = get_transit_members()
	except Exception:
		logger.warning("中转频道成员名册不可用", exc_info=True)
		return None
	try:
		return getattr(store, method)(*args)
	except Exception:
		logger.warning("中转频道成员名册 %s 失败", method, exc_info=True)
		return None


def remember_member(user: Any) -> None:
	"""把一位频道成员记进名册（入群、以及发起 `/promote` 时调用）。"""
	_call_store(
		"remember", user.id, user_name(user),
		str(getattr(user, "username", "") or ""))


def forget_member(user_id: Any) -> None:
	"""成员离开 / 被踢：从名册里删掉。"""
	_call_store("forget", user_id)


def member_ids() -> list[str]:
	"""名册里的全部 user_id；读取失败按空名单处理。"""
	return _call_store("user_ids") or []


def remember_users(users: Iterable[Any]) -> None:
	"""把现查到的管理员写进名册（以后谁被降权，`/promote` 仍能覆盖到他）。"""
	_call_store("remember_users", list(users))


def find_member_id(username: str) -> str | None:
	"""按用户名反查 user_id；名册里没有返回 None。"""
	return _call_store("find_user_id", username)


async def notify_promoted(bot: Any, user_id: str | int, inviter: Any) -> bool:
	"""私聊告诉刚拿到权限的人；失败只返回 False，不打断批量授权。

	`Forbidden`（对方没启动过 Bot / 拉黑）和 `BadRequest`（对方账号不可达）
	都是预期情况，只记一行 INFO；其它异常才是需要 traceback 的问题。
	"""
	try:
		await bot.send_message(
			chat_id=int(user_id),
			text=PROMOTED_DM.format(inviter=user_name(inviter)),
		)
		return True
	except Forbidden:
		logger.info("私聊通知跳过 user=%s：对方未启动 Bot 或已拉黑", user_id)
		return False
	except BadRequest as exc:
		logger.info("私聊通知跳过 user=%s：%s", user_id, exc)
		return False
	except Exception:
		logger.warning("私聊通知失败 user=%s", user_id, exc_info=True)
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

	before = _status_name(change.old_chat_member)
	status = _status_name(change.new_chat_member)
	user = change.new_chat_member.user
	# 离开 / 被踢：从名册里删掉，`/promote` 不再尝试给 TA 授权；
	# 如果原本是管理员，还要清掉专属私聊菜单，避免残留管理命令。
	if status in ABSENT_STATUSES:
		forget_member(user.id)
		if before in ADMIN_STATUSES and not getattr(user, "is_bot", False):
			clear_membership_cache(user.id)
			await clear_admin_commands(context.bot, user.id)
		return

	if getattr(user, "is_bot", False):
		logger.info("跳过机器人成员 user=%s：机器人加不了管理员", user.id)
		return

	# 手动升成管理员也记进名册：以后被降权成普通成员，`/promote` 还能覆盖到他
	if status in ADMIN_STATUSES:
		remember_member(user)
		# administrator → administrator 的权限微调不重复刷菜单
		if before not in ADMIN_STATUSES:
			clear_membership_cache(user.id)
			await set_admin_commands(context.bot, user.id)
		# 授权本身已有 INFO 日志（这里多半是 /promote 的回推），名册记录降到 DEBUG
		logger.debug(
			"中转频道成员 %s（#u%s）已是管理员，记入名册", user_name(user), user.id)
		return

	# 管理员降权成普通成员：立刻退回普通私聊菜单
	if before in ADMIN_STATUSES:
		clear_membership_cache(user.id)
		await clear_admin_commands(context.bot, user.id)

	if not is_new_member(change, status=status):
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


def target_log_text(inviter: Any, name: str, *, ok: bool) -> str:
	"""指定用户授权的频道回执（`/promote <UID / @用户名>`）。"""
	return "\n".join([
		"#中转频道手动授权",
		f"发起人：{user_link(inviter)}",
		f"对象：{html.escape(str(name))}",
		"✅ 已授予管理权限" if ok else "❌ 授权失败",
	])


async def _admin_users(bot: Any) -> list[Any] | None:
	"""当前中转频道管理员（ChatMember 列表）；查不到返回 None。

	查不到时必须中止：`promote_chat_member` 会把 `can_promote_members=False`
	一起写进去，对被误当成普通成员的现有管理员等于**降权**。
	"""
	try:
		return list(await bot.get_chat_administrators(TRANSIT_CHANNEL))
	except Exception:
		logger.warning("查询中转频道管理员失败", exc_info=True)
		return None


def _target_arg(context: Any) -> str:
	"""`/promote` 的第一个参数（用户名或 UID）；没有就返回空串。"""
	args = list(getattr(context, "args", []) or [])
	return str(args[0]).strip() if args else ""


def resolve_target(arg: str) -> tuple[str | None, str | None]:
	"""把参数解析成 user_id：纯数字直接用，`@名字` 查名册。

	返回 `(user_id, 错误文案)`；两者只会有一个非 None。
	"""
	value = str(arg or "").strip()
	if value.isdigit():
		return value, None
	user_id = find_member_id(value)
	if user_id is None:
		return None, TARGET_NOT_FOUND
	return user_id, None


async def promote_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/promote：给频道成员授权（可指定一个用户名 / UID）。

	- `/promote`：发起人优先，再给名册里所有「原本没有管理权限」的成员授权；
	- `/promote <UID / @用户名>`：只给指定用户授权（用户名靠名册反查——
	  Bot API 没有「按用户名查人」的接口，只能查 Bot 见过的人）。

	只认私聊；同一时间只允许一个 `/promote` 执行（`_promote_lock`）。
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

	arg = _target_arg(context)
	if arg and not (arg.isdigit() or arg.lstrip("@").strip()):
		await message.reply_text(PROMOTE_USAGE)
		return

	if _promote_lock.locked():
		await message.reply_text(PROMOTE_BUSY)
		return

	async with _promote_lock:
		await _run_promote(message, context, user, arg)


async def promote_from_deeplink(
		update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/start promote 深链：只给点链接的人自己授权。

	入群提示里的 `?start=promote` 会触发它；和 `/promote` 共用校验与回执，
	但目标固定为发起人自己，**不会**因为「没带参数」而批量授权所有人。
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

	if _promote_lock.locked():
		await message.reply_text(PROMOTE_BUSY)
		return

	async with _promote_lock:
		await _run_promote(message, context, user, str(user.id))


async def _run_promote(
		message: Any, context: Any, user: Any, arg: str) -> None:
	"""`/promote` 主体：校验发起人身份，再按有无参数走单人或批量。"""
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

	if arg:
		await _promote_target(message, context, user, transit, arg)
		return

	await _promote_all(message, context, user, transit)


async def _promote_target(
		message: Any, context: Any, caller: Any, transit: Any, arg: str) -> None:
	"""指定一个用户授权：先确认 TA 在频道里、还不是管理员。"""
	user_id, error = resolve_target(arg)
	if error is not None or user_id is None:
		await message.reply_text(error or TARGET_NOT_FOUND)
		return

	try:
		member = await context.bot.get_chat_member(TRANSIT_CHANNEL, int(user_id))
	except Exception:
		logger.warning("查询目标成员失败 user=%s", user_id, exc_info=True)
		await message.reply_text(TARGET_NOT_MEMBER)
		return

	target = getattr(member, "user", None)
	name = user_name(target) if target is not None else user_id
	if is_admin_status(_status_name(member)):
		await message.reply_text(TARGET_ALREADY.format(name=name))
		return
	if not is_transit_member(member):
		await message.reply_text(TARGET_NOT_MEMBER)
		return

	if target is not None:
		remember_member(target)

	ok = await promote_to_transit_admin(
		context.bot, transit.id, user_id, chat_type=transit.type)
	if not ok:
		await message.reply_text(TARGET_FAILED.format(name=name))
		await send_transit_message(
			context, target_log_text(caller, name, ok=False),
			parse_mode=ParseMode.HTML)
		return

	clear_membership_cache(user_id)
	await set_admin_commands(context.bot, user_id)
	notified = False
	if user_id != str(caller.id):
		notified = await notify_promoted(context.bot, user_id, caller)
	logger.info(
		"/promote 指定用户完成 user=%s target=%s notified=%s",
		caller.id, user_id, notified)
	await message.reply_text(TARGET_DONE.format(name=name))
	await send_transit_message(
		context, target_log_text(caller, name, ok=True),
		parse_mode=ParseMode.HTML)


async def _promote_all(
		message: Any, context: Any, user: Any, transit: Any) -> None:
	"""批量：管理员现查现排，发起人优先，其余逐个授权并私聊通知。"""
	admins = await _admin_users(context.bot)
	if admins is None:
		await message.reply_text(ADMIN_QUERY_FAILED)
		return

	# 管理员也写进名册：以后谁被降权，`/promote` 还能覆盖到
	remember_users(item.user for item in admins if getattr(item, "user", None))

	admin_ids = {str(getattr(item.user, "id", "")) for item in admins}
	ids = member_ids()
	caller_id = str(user.id)
	targets = [uid for uid in ids if uid not in admin_ids]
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
			await set_admin_commands(context.bot, uid)
			# 发起人自己看汇总就够了，不重复发一条私聊
			if uid != caller_id and await notify_promoted(context.bot, uid, user):
				notified += 1
		if PROMOTE_INTERVAL_SECONDS:
			await asyncio.sleep(PROMOTE_INTERVAL_SECONDS)

	logger.info(
		"/promote 批量完成 user=%s ok=%s fail=%s skipped=%s notified=%s",
		user.id, ok, fail, skipped, notified)
	await message.reply_text(PROMOTE_SUMMARY.format(
		total=len(ids), ok=ok, fail=fail, skipped=skipped, notified=notified))
	await send_transit_message(
		context, batch_log_text(user, ok, fail), parse_mode=ParseMode.HTML)

