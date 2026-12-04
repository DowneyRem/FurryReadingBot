"""Bot 自身权限自检：启动时只看中转频道，`/check` 看所有配置过的聊天。

新成员入群只发提示；`/promote` 授权要求 Bot 自己拥有要授予的权限（Telegram 不允许
把管理员自己没有的权限授出去），所以启动时先看自己是管理员、缺了哪几项；缺了就发一条
`✅ / ❌` 清单到中转频道，方便直接在客户端补权限。

权限项（频道 4 项）：发送消息 / 编辑消息 / 删除消息 / 添加管理员；
群组没有「发送消息」「编辑消息」两个开关，只查剩下的两项。

`/check` 用 `configured_chats()` 逐个查 `.env` 里配置的频道（正式 / 中转 / 测试，
群组暂不查）：齐全的只回一行「✅ 权限齐全」，缺权限的只列缺的那几项。
"""

from __future__ import annotations

import logging
from typing import Any

from config import FURRY_NOVELS, FURRY_READING, TEST_CHANNEL, TRANSIT_CHANNEL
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
	"""`标题 + ✅ / ❌ 清单`；标题按结果变化，启动自检和 `/check` 共用。"""
	missing = [label for ok, label in report if not ok]
	title = (
		f"⚠️ Bot 在中转频道权限不足（缺 {len(missing)} 项）" if missing
		else "✅ Bot 在中转频道权限齐全")
	lines = [title, ""]
	lines.extend(f"{'✅' if ok else '❌'} {label}" for ok, label in report)
	return "\n".join(lines)


def chat_label(chat: Any, fallback: str | int) -> str:
	"""聊天名：`@username` 优先，其次标题，最后原始 ID。"""
	username = str(getattr(chat, "username", "") or "")
	if username:
		return f"@{username}"
	title = str(getattr(chat, "title", "") or "")
	return title or str(fallback)


def configured_chats() -> list[str]:
	"""`/check` 要查的频道：`.env` 里配置过的，去重且顺序固定。

	顺序：正式频道 → 中转 → 测试；`TRANSIT_CHANNEL` 回退到 `TEST_CHANNEL`
	时两者相同，靠这里的去重避免重复查。

	群组（`FURRY_READING_NEW_GROUP` / `TEST_GROUP`）暂不检查：分享用的群组
	里 Bot 通常只是普通成员，「删除消息 / 添加管理员」缺了也正常，报出来是噪音。
	"""
	chats: list[str] = []
	for raw in (FURRY_READING, FURRY_NOVELS, TRANSIT_CHANNEL, TEST_CHANNEL):
		key = str(raw or "").strip()
		if key and key not in chats:
			chats.append(key)
	return chats


async def all_chats_rights(
		bot: Any) -> list[tuple[str, list[tuple[bool, str]] | None]]:
	"""逐个聊天查 Bot 自己的权限；查不到的聊天对应 `None`（不中断其它聊天）。"""
	results: list[tuple[str, list[tuple[bool, str]] | None]] = []
	for chat_id in configured_chats():
		try:
			chat = await bot.get_chat(chat_id)
			member = await bot.get_chat_member(chat_id, bot.id)
		except Exception:
			logger.warning("权限查询失败 chat=%s", chat_id, exc_info=True)
			results.append((str(chat_id), None))
			continue
		results.append((
			chat_label(chat, chat_id),
			rights_report(member, getattr(chat, "type", None)),
		))
	return results


def chats_report_text(
		entries: list[tuple[str, list[tuple[bool, str]] | None]]) -> str:
	"""`@频道` + 一行结论；齐全不列项，缺权限只列缺的那几项。"""
	lines: list[str] = []
	for label, report in entries:
		lines.append(label)
		if report is None:
			lines.append("⚠️ 查不到该聊天（Bot 未加入，或 ID 填错）")
			continue
		missing = [item for ok, item in report if not ok]
		lines.append(
			f"❌ 缺少{'、'.join(missing)}权限" if missing
			else "✅ 权限齐全")
	return "\n".join(lines)


async def transit_rights(bot: Any) -> list[tuple[bool, str]] | None:
	"""查 Bot 自己在中转频道的权限；未配频道 / 查询失败返回 None。"""
	if not TRANSIT_CHANNEL:
		return None

	try:
		chat = await bot.get_chat(TRANSIT_CHANNEL)
		member = await bot.get_chat_member(TRANSIT_CHANNEL, bot.id)
	except Exception:
		logger.warning("中转频道权限查询失败", exc_info=True)
		return None
	return rights_report(member, getattr(chat, "type", None))


async def check_transit_rights(application: Any) -> None:
	"""`post_init`：启动时自检中转频道权限，缺了就在频道里发清单。

	自检失败（查不到频道 / 不是管理员看不到成员）只记日志，绝不能拦住启动：
	Bot 起不来，管理员连这条提示都看不到。权限全齐时只记日志、不发消息。
	"""
	bot = application.bot
	if not TRANSIT_CHANNEL:
		logger.info("未配置中转频道，跳过权限自检")
		return

	report = await transit_rights(bot)
	if report is None:
		return

	missing = [label for ok, label in report if not ok]
	if not missing:
		logger.info("中转频道权限自检通过")
		return

	logger.warning("中转频道缺少权限：%s", "、".join(missing))
	await send_transit_text(bot, report_text(report))
