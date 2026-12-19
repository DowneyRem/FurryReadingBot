"""管理员命令 `/notice`：向 Bot 记录过的私聊用户群发公告。

收件人来自 `storage.bot_users`：`bot.py` 的 `TypeHandler`（group=-1）在收到
私聊更新时把发起人记进 `data/users.json`。Telegram Bot API 不能列出所有私聊过
Bot 的用户，所以名单只覆盖 Bot 上线后私聊过 Bot 的人。

权限与 `/sync`、`/pack` 一致：只认中转频道 `creator` / `administrator`
（`AdminPolicy`，默认拒绝）。广播逐个发送并捕获预期错误（拉黑 / 未启动 /
账号不可达），单个失败不影响其他人；遇到限流（`RetryAfter`）等待后再试一次。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from telegram import Update
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import ContextTypes

from handlers.telegram import transit_admin_policy
from handlers.telegram.admin import chat_type_name
from storage import get_bot_users


logger = logging.getLogger(__name__)

# Telegram 单条文本消息上限
MAX_NOTICE_CHARS = 4096
# 逐条发送之间的间隔：避免触碰 Telegram 群发速率限制
NOTICE_INTERVAL_SECONDS = 0.05
DENIED = "⚠️ 仅中转频道管理员可以发送公告"
USAGE = "用法：/notice <公告内容>（支持换行）"
TOO_LONG = "⚠️ 公告内容过长（最多 {limit} 字）"
NO_USERS = "ℹ️ 还没有记录到任何私聊用户，无法发送公告"
SENDING = "⏳ 正在向 {total} 位用户发送公告…"
SENT = "✅ 公告发送完成：成功 {ok} 人，失败 {failed} 人（共 {total} 人）"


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


def remember_user(user: Any) -> bool:
	"""把一位私聊用户写进名单；失败只记日志，绝不影响正常处理 update。"""
	user_id = getattr(user, "id", "")
	try:
		return get_bot_users().remember(
			str(user_id),
			_user_name(user),
			str(getattr(user, "username", "") or ""),
		)
	except Exception:
		logger.warning("记录私聊用户失败 user=%s", user_id, exc_info=True)
		return False


async def track_user(
		update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""`TypeHandler`（group=-1）：记录私聊用户，供 `/notice` 群发。

	只记私聊里出现的人类用户；群聊 / 频道和机器人直接跳过。
	"""
	user = getattr(update, "effective_user", None)
	chat = getattr(update, "effective_chat", None)
	if user is None or getattr(user, "is_bot", False):
		return
	if chat_type_name(getattr(chat, "type", None)) != "private":
		return
	remember_user(user)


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
	"""/notice <内容>：仅中转频道管理员可用；向记录过的私聊用户群发公告。"""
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
		user_ids = get_bot_users().user_ids()
	except Exception:
		logger.warning("读取公告用户名单失败", exc_info=True)
		user_ids = []
	if not user_ids:
		await message.reply_text(NO_USERS)
		return

	status = await message.reply_text(SENDING.format(total=len(user_ids)))
	ok, failed = await broadcast_notice(context.bot, user_ids, text)
	report = SENT.format(ok=ok, failed=failed, total=len(user_ids))
	logger.info(
		"管理员发送公告 user=%s total=%s ok=%s failed=%s",
		user.id, len(user_ids), ok, failed)
	if status is not None:
		try:
			await status.edit_text(report)
			return
		except Exception:
			logger.warning("编辑公告结果消息失败，改为新消息", exc_info=True)
	await message.reply_text(report)
