"""管理员命令 `/notice`：向 Bot 记录过的私聊用户群发公告。

执行 `/notice <内容>` 时不会立刻发送：先回复带「✅ 发送 / ❌ 取消」按钮的
确认卡片；点击发送后才真正群发，点击取消则丢弃。待发送内容存在进程内存里，
按钮只携带短 token（`ncy;token` / `ncn;token`），避免超过 Telegram 的
callback_data 64 字节限制；重启或超时后确认按钮失效，需要重新发 `/notice`。

用户名单来自 `storage.bot_users`：`bot.py` 的 `TypeHandler`（group=-1）在收到
私聊 / 群聊更新时把发起人记进 `data/users.json`，`type` 区分 `private` / `group`。
Telegram Bot API 不能列出所有私聊过 Bot 的用户，群聊里出现过的人也未必私聊过
Bot；`/notice` 只把公告私聊发给 `type == "private"` 的用户（群聊用户只留档）。

权限与 `/sync`、`/pack` 一致：只认中转频道 `creator` / `administrator`
（`AdminPolicy`，默认拒绝）。广播逐个发送并捕获预期错误（拉黑 / 未启动 /
账号不可达），单个失败不影响其他人；遇到限流（`RetryAfter`）等待后再试一次。
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any

from telegram import Update
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import ContextTypes

from handlers.telegram import transit_admin_policy
from handlers.telegram.admin import chat_type_name
from keyboards import notice_confirm_keyboard
from storage import get_bot_users
from storage.bot_users import TYPE_GROUP, TYPE_PRIVATE


logger = logging.getLogger(__name__)

# Telegram 单条文本消息上限
MAX_NOTICE_CHARS = 4096
# 逐条发送之间的间隔：避免触碰 Telegram 群发速率限制
NOTICE_INTERVAL_SECONDS = 0.05
# 确认卡片有效期 / 同时保留的待确认公告上限
CONFIRM_TTL_SECONDS = 300.0
PENDING_MAX = 100
DENIED = "⚠️ 仅中转频道管理员可以发送公告"
USAGE = "用法：/notice <公告内容>（支持换行）"
TOO_LONG = "⚠️ 公告内容过长（最多 {limit} 字）"
NO_USERS = "ℹ️ 还没有记录到任何私聊用户，无法发送公告"
SENDING = "⏳ 正在向 {total} 位用户发送公告…"
SENT = "✅ 公告发送完成：成功 {ok} 人，失败 {failed} 人（共 {total} 人）"
CONFIRM_TEXT = "📢 确认发送公告？\n收件人：{total} 位私聊用户"
# 中间件记录的用户类型：私聊可被 /notice 私聊送达；群聊 / 超级群只留档
CHAT_USER_TYPES = {
	"private": TYPE_PRIVATE,
	"group": TYPE_GROUP,
	"supergroup": TYPE_GROUP,
}


@dataclass(frozen=True)
class PendingNotice:
	"""一条等待管理员确认发送的公告。"""

	admin_id: int
	text: str
	user_ids: tuple[str, ...]
	expires_at: float


_pending_notices: dict[str, PendingNotice] = {}


def confirmation_text(total: int) -> str:
	"""确认卡片文案：只显示标题与收件人数，不展示正文预览。"""
	return CONFIRM_TEXT.format(total=total)


def prune_pending_notices(now: float | None = None) -> None:
	"""清掉过期的待确认公告。"""
	current = time.monotonic() if now is None else now
	for token, entry in list(_pending_notices.items()):
		if entry.expires_at <= current:
			_pending_notices.pop(token, None)


def create_pending_notice(
		admin_id: int, text: str, user_ids: list[str] | tuple[str, ...]) -> str:
	"""保存一条待确认公告，返回短 token（用于按钮 callback_data）。"""
	now = time.monotonic()
	prune_pending_notices(now)
	if len(_pending_notices) >= PENDING_MAX:
		oldest = min(
			_pending_notices, key=lambda key: _pending_notices[key].expires_at)
		_pending_notices.pop(oldest, None)
	token = secrets.token_hex(4)
	while token in _pending_notices:
		token = secrets.token_hex(4)
	_pending_notices[token] = PendingNotice(
		admin_id=int(admin_id),
		text=text,
		user_ids=tuple(str(item) for item in user_ids),
		expires_at=now + CONFIRM_TTL_SECONDS,
	)
	return token


def get_pending_notice(token: str) -> PendingNotice | None:
	"""取一条待确认公告；不存在 / 已过期返回 None（过期条目顺手清掉）。"""
	entry = _pending_notices.get(token)
	if entry is None:
		return None
	if entry.expires_at <= time.monotonic():
		_pending_notices.pop(token, None)
		return None
	return entry


def pop_pending_notice(token: str) -> PendingNotice | None:
	"""取出并移除一条待确认公告（确认 / 取消时调用）。"""
	entry = get_pending_notice(token)
	if entry is None:
		return None
	_pending_notices.pop(token, None)
	return entry


def discard_pending_notice(token: str) -> None:
	"""丢弃一条待确认公告（创建确认卡片失败时清理）。"""
	_pending_notices.pop(token, None)


def clear_pending_notices() -> None:
	"""清空全部待确认公告（测试 / 重启清理用）。"""
	_pending_notices.clear()


def _user_name(user: Any) -> str:
	"""`名字 姓氏`，都没有就退回 ID。"""
	full = " ".join(filter(None, (
		str(getattr(user, "first_name", "") or ""),
		str(getattr(user, "last_name", "") or ""),
	))).strip()
	return full or str(getattr(user, "id", "") or "")


def parse_notice_text(message: Any) -> str:
	"""取 `/notice` 后面的正文；保留换行，去掉命令本身。"""
	raw = str(getattr(message, "text", "") or "").strip()
	parts = raw.split(None, 1)
	if len(parts) < 2 or not parts[0].startswith("/"):
		return ""
	return parts[1].strip()


def user_type_for_chat(chat: Any) -> str:
	"""按聊天类型给出用户类型；频道等其它场景返回空串（不记录）。"""
	return CHAT_USER_TYPES.get(chat_type_name(getattr(chat, "type", None)), "")


def remember_user(user: Any, user_type: str = TYPE_PRIVATE) -> bool:
	"""把一位用户写进名单；失败只记日志，绝不影响正常处理 update。"""
	user_id = getattr(user, "id", "")
	try:
		return get_bot_users().remember(
			str(user_id),
			_user_name(user),
			str(getattr(user, "username", "") or ""),
			user_type,
		)
	except Exception:
		logger.warning("记录用户失败 user=%s", user_id, exc_info=True)
		return False


async def track_user(
		update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""`TypeHandler`（group=-1）：记录私聊 / 群聊用户，供 `/notice` 群发。

	只记人类用户；频道和机器人直接跳过。`type` 区分出现场景：
	私聊 `private`、群聊 / 超级群 `group`；两者都出现过按 `private` 记。
	"""
	user = getattr(update, "effective_user", None)
	chat = getattr(update, "effective_chat", None)
	if user is None or getattr(user, "is_bot", False):
		return
	user_type = user_type_for_chat(chat)
	if not user_type:
		return
	remember_user(user, user_type)


def _retry_seconds(value: Any) -> float:
	"""`RetryAfter.retry_after` 可能是 timedelta，也可能是秒数。"""
	return value.total_seconds() if hasattr(value, "total_seconds") else float(value)


async def _send_to_user(bot: Any, user_id: str, text: str) -> bool:
	"""向单个用户发公告；`RetryAfter` 等一轮后重试一次，其余失败只记日志。"""
	retried = False
	while True:
		try:
			await bot.send_message(
				chat_id=int(user_id),
				text=text,
				disable_web_page_preview=True,
			)
			return True
		except RetryAfter as exc:
			if retried:
				logger.warning("公告发送重试仍被限流 user=%s", user_id)
				return False
			retried = True
			wait = _retry_seconds(exc.retry_after)
			logger.info("公告发送被限流，%.0f 秒后重试 user=%s", wait, user_id)
			await asyncio.sleep(wait)
		except Forbidden:
			logger.info("公告跳过 user=%s：对方未启动 Bot 或已拉黑", user_id)
			return False
		except BadRequest as exc:
			logger.info("公告跳过 user=%s：%s", user_id, exc)
			return False
		except Exception:
			logger.warning("公告发送失败 user=%s", user_id, exc_info=True)
			return False


async def broadcast_notice(
		bot: Any, user_ids: list[str], text: str) -> tuple[int, int]:
	"""逐个用户发送公告；返回 `(成功数, 失败数)`。"""
	ok = 0
	total = len(user_ids)
	for index, user_id in enumerate(user_ids):
		if await _send_to_user(bot, user_id, text):
			ok += 1
		if NOTICE_INTERVAL_SECONDS and index + 1 < total:
			await asyncio.sleep(NOTICE_INTERVAL_SECONDS)
	return ok, total - ok


async def notice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/notice <内容>：仅管理员；先发确认按钮，确认后才群发公告。"""
	message = update.effective_message
	user = update.effective_user
	if message is None or user is None:
		return

	decision = await transit_admin_policy(context.bot).check(user.id)
	if not decision.allowed:
		logger.warning(
			"非管理员尝试发送公告 user=%s status=%s", user.id, decision.status)
		await message.reply_text(DENIED)
		return

	text = parse_notice_text(message)
	if not text:
		await message.reply_text(USAGE)
		return
	if len(text) > MAX_NOTICE_CHARS:
		await message.reply_text(TOO_LONG.format(limit=MAX_NOTICE_CHARS))
		return

	try:
		user_ids = get_bot_users().user_ids(TYPE_PRIVATE)
	except Exception:
		logger.warning("读取公告用户名单失败", exc_info=True)
		user_ids = []
	if not user_ids:
		await message.reply_text(NO_USERS)
		return

	token = create_pending_notice(user.id, text, user_ids)
	try:
		await message.reply_text(
			confirmation_text(len(user_ids)),
			reply_markup=notice_confirm_keyboard(token),
		)
	except Exception:
		discard_pending_notice(token)
		raise
