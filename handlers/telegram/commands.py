"""Bot 命令菜单配置与同步：普通用户 / 群聊 / 管理员专属私聊菜单。

管理员判定只看 `TRANSIT_CHANNEL` 的 `creator` / `administrator`，不单独维护 ID 名单：

	- 启动时（`post_init`）：设置默认 / 全员私聊 / 群聊菜单，并读取中转频道管理员列表，
	  为每一位非 Bot 管理员写入 `BotCommandScopeChat(chat_id=uid)` 专属私聊菜单；
	- `/promote` 授权成功或 `chat_member` 监听到升为管理员：立即写入专属私聊菜单；
	- `chat_member` 监听到管理员降权 / 退群 / 被踢：立即删除 `BotCommandScopeChat`，
	  回退到普通私聊菜单；
	- 私聊 `/start` / `/help` / 管理命令：补全启动时因未私聊过 Bot（`Chat not found`）
	  而跳过的管理员菜单，或在停机期间被撤权后即时清理残留菜单。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable, Iterable

from telegram import (
	BotCommand,
	BotCommandScopeAllGroupChats,
	BotCommandScopeAllPrivateChats,
	BotCommandScopeChat,
	MenuButtonCommands,
)
from telegram.error import BadRequest, Forbidden, RetryAfter

from config import TRANSIT_CHANNEL
from handlers.telegram.admin import chat_type_name


logger = logging.getLogger(__name__)

# 普通用户私聊菜单：与 bot.py 原来直接注册的公开命令保持一致
PRIVATE_COMMANDS: tuple[BotCommand, ...] = (
	BotCommand("start", "开始使用"),
	BotCommand("help", "查看命令"),
	BotCommand("down", "下载分享指定小说"),
	
	BotCommand("furry", "申请收录兽人作者"),
	BotCommand("black", "作者本人申请下架"),
	BotCommand("sponsor", "会员购买以及开源地址"),
	BotCommand("redeem", "激活会员"),
)

# 群聊菜单：群内不需要申请类命令，保留下载与帮助
GROUP_COMMANDS: tuple[BotCommand, ...] = (
	BotCommand("help", "查看帮助"),
	BotCommand("down", "下载分享指定小说"),
	BotCommand("sponsor", "会员购买以及开源地址"),
)

ADMIN_PRIVATE_COMMANDS: tuple[BotCommand, ...] = (
	BotCommand("start", "开始使用"),
	BotCommand("help", "查看命令"),
	BotCommand("down", "下载分享指定小说"),
	
	BotCommand("redeem", "激活会员"),
	BotCommand("check", "检测 Bot 权限"),
	BotCommand("promote", "获取管理权限"),

	BotCommand("review", "推送待审核申请"),
	BotCommand("sync", "同步运行数据"),
	BotCommand("notice", "向所有用户发送公告"),
	BotCommand("pack", "打包小说合集"),

	BotCommand("furryadd", "添加兽人作者"),
	BotCommand("furryremove", "删除兽人作者"),
	BotCommand("blackadd", "下架指定作者"),
	BotCommand("blackremove", "取消下架作者"),

	BotCommand("codeadd", "生成激活码"),
	BotCommand("coderemove", "作废激活码"),
	BotCommand("grant", "手动增加会员"),
)

# 进程内记录每个用户上次写入的菜单状态（True = 管理员菜单），
# 避免每次 /start、/help、权限微调都重复调用 Telegram。
_menu_synced: dict[str, bool] = {}


def clear_command_menu_cache(user_id: str | int | None = None) -> None:
	"""清空进程内的个人菜单同步状态（测试或强刷用）。"""
	if user_id is None:
		_menu_synced.clear()
		return
	_menu_synced.pop(str(user_id), None)


def _parse_user_id(user_id: Any) -> int | None:
	"""解析正整数用户 UID；频道负数 ID、布尔值或非数字返回 None。"""
	if isinstance(user_id, bool) or user_id is None:
		return None
	raw = str(user_id).strip()
	if not raw.isdigit():
		return None
	uid = int(raw)
	return uid if uid > 0 else None


def _seconds(value: Any) -> float:
	"""`RetryAfter.retry_after` 可能是 timedelta，也可能是秒数。"""
	return value.total_seconds() if hasattr(value, "total_seconds") else float(value)


async def _call_with_retry(action: Callable[[], Awaitable[Any]]) -> Any:
	"""调用 Telegram 命令菜单接口；遇到 `RetryAfter` 等一轮后再试一次。"""
	try:
		return await action()
	except RetryAfter as exc:
		wait = _seconds(exc.retry_after)
		logger.info("命令菜单设置被限流，%.0f 秒后重试", wait)
		await asyncio.sleep(wait)
		return await action()


def _human_admin_ids(
		members: Iterable[Any], *, bot_id: Any = None) -> list[int]:
	"""从频道管理员列表里提取非 Bot 管理员的用户数字 ID（保序去重）。"""
	self_id = _parse_user_id(bot_id)
	ids: list[int] = []
	seen: set[int] = set()
	for member in members:
		user = getattr(member, "user", None)
		if user is None or getattr(user, "is_bot", False):
			continue
		uid = _parse_user_id(getattr(user, "id", None))
		if uid is None or uid == self_id or uid in seen:
			continue
		seen.add(uid)
		ids.append(uid)
	return ids


async def set_admin_commands(bot: Any, user_id: str | int) -> bool:
	"""为指定管理员设置私聊专属菜单；失败只记日志，不抛异常。"""
	if bot is None:
		return False
	uid = _parse_user_id(user_id)
	if uid is None:
		return False

	try:
		await _call_with_retry(lambda: bot.set_my_commands(
			ADMIN_PRIVATE_COMMANDS,
			scope=BotCommandScopeChat(chat_id=uid),
		))
		_menu_synced[str(uid)] = True
		return True
	except (Forbidden, BadRequest) as exc:
		logger.info("设置管理员专属菜单跳过 user=%s：%s", uid, exc)
		return False
	except Exception:
		logger.warning("设置管理员专属菜单失败 user=%s", uid, exc_info=True)
		return False


async def clear_admin_commands(bot: Any, user_id: str | int) -> bool:
	"""删除指定用户的私聊专属菜单，使其退回普通私聊菜单。"""
	if bot is None:
		return False
	uid = _parse_user_id(user_id)
	if uid is None:
		return False

	try:
		await _call_with_retry(lambda: bot.delete_my_commands(
			scope=BotCommandScopeChat(chat_id=uid),
		))
		_menu_synced[str(uid)] = False
		return True
	except (Forbidden, BadRequest) as exc:
		logger.info("清除管理员专属菜单跳过 user=%s：%s", uid, exc)
		# 对方没私聊过 Bot / 已拉黑时无法删除菜单；仍记成非管理员，
		# 避免之后每次 /start、/help 都重复撞同一个错误。
		_menu_synced[str(uid)] = False
		return False
	except Exception:
		logger.warning("清除管理员专属菜单失败 user=%s", uid, exc_info=True)
		return False


async def sync_user_commands(
		bot: Any, user_id: str | int, *,
		is_admin: bool, force: bool = False) -> bool:
	"""按身份同步个人私聊菜单；同一进程内已同步过相同身份时跳过重复请求。"""
	uid = _parse_user_id(user_id)
	if uid is None:
		return False
	key = str(uid)
	if not force and _menu_synced.get(key) is is_admin:
		return True
	if is_admin:
		return await set_admin_commands(bot, uid)
	return await clear_admin_commands(bot, uid)


async def sync_private_menu_for_decision(
		update: Any, bot: Any, user_id: str | int, decision: Any,
		*, clear_unknown: bool = True) -> None:
	"""在私聊中按 `AdminDecision` 同步个人菜单（非私聊或身份未确认时不动）。

	`clear_unknown=False` 时，只有本进程曾经为该用户写过管理员菜单才会清理；
	用于 `/start`，避免普通新用户首次启动都多发一次 `deleteMyCommands`。
	"""
	chat = getattr(update, "effective_chat", None)
	if chat_type_name(getattr(chat, "type", None)) != "private":
		return
	if getattr(decision, "allowed", False):
		await sync_user_commands(bot, user_id, is_admin=True)
		return
	if getattr(decision, "status", None) is None:
		return
	if not clear_unknown and _menu_synced.get(str(user_id)) is not True:
		return
	await sync_user_commands(bot, user_id, is_admin=False)


async def sync_transit_admin_commands(bot: Any) -> tuple[int, int]:
	"""启动时读取中转频道管理员列表，批量写入专属私聊菜单；返回 `(成功数, 总人数)`。"""
	if bot is None or not TRANSIT_CHANNEL:
		logger.info("未配置中转频道，跳过管理员专属菜单同步")
		return 0, 0

	try:
		members = list(await bot.get_chat_administrators(TRANSIT_CHANNEL))
	except Exception:
		logger.warning(
			"查询中转频道管理员失败，跳过管理员专属菜单同步", exc_info=True)
		return 0, 0

	admin_ids = _human_admin_ids(members, bot_id=getattr(bot, "id", None))
	synced = 0
	for uid in admin_ids:
		if await set_admin_commands(bot, uid):
			synced += 1
	return synced, len(admin_ids)


async def setup_bot_commands(bot: Any) -> None:
	"""初始化默认 / 私聊 / 群聊菜单，并同步中转频道管理员的专属私聊菜单。"""
	if bot is None:
		return

	try:
		# 清掉可能干扰的中英文语言覆盖
		await bot.delete_my_commands(language_code="zh")
		await bot.delete_my_commands(language_code="en")
		# 默认作用域兜底 + 私聊 / 群聊分别覆盖
		await bot.set_my_commands(PRIVATE_COMMANDS)
		await bot.set_my_commands(
			PRIVATE_COMMANDS, scope=BotCommandScopeAllPrivateChats())
		await bot.set_my_commands(
			GROUP_COMMANDS, scope=BotCommandScopeAllGroupChats())
		# 私聊左下角菜单按钮保持为命令模式
		await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
	except Exception:
		# 菜单设置失败（Token 无效等）不该拦住启动，后面还有权限自检
		logger.warning("设置公开命令菜单失败", exc_info=True)

	synced, total = await sync_transit_admin_commands(bot)
	logger.info(
		"已设置私聊、群聊命令菜单及 %d/%d 位管理员专属菜单", synced, total)
