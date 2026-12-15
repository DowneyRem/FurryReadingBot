"""作者相关命令：`/black` 申请下架、`/furry` 申请加入兽人作者名单，
以及管理员快捷方式 `/blackadd`、`/furryadd`、`/blackremove`、`/furryremove`。

前两个命令共用同一套参数解析（作者 ID 或作者主页链接）；后续流程分别复用
`handlers.callbacks.blacklist`（材料 → 送审 → 核验）与
`handlers.callbacks.apply`（后果告知 → 确认 → 送审）。

四个管理命令强制校验中转频道管理员后，委托 `AdminAuthorService` 执行名单增删，
再把回执留在中转频道：

  - `add`：加名单（`blackadd` 还会同步下架频道里的历史分享）；
  - `remove`：移出名单（`blackremove` 会先把没删干净的历史分享重试一遍，
    仍有失败就不解除拉黑，否则「🔁 重试删除」按钮会失效）。
"""

from __future__ import annotations

import logging

from telegram import Message, Update, User
from telegram.ext import ContextTypes

from handlers.callbacks.apply import apply_furry
from handlers.callbacks.blacklist import (
	BLACKLIST_NOTICE,
	review_receipt,
	takedown_history,
	takedown_notice,
)
from handlers.callbacks.review import receipt_text
from handlers.telegram import send_transit_message, transit_admin_policy
from keyboards import confirm_black_keyboard, retry_takedown_keyboard
from services import (
	AdminAuthorService,
	BLACK_NOTE,
	BlacklistReview,
	FURRY_NOTE,
	ReviewResult,
	extract_author_links,
	normalize_author_link,
)
from sources.errors import SourceError


logger = logging.getLogger(__name__)


BLACK_USAGE = "\n".join([
	"发送 Pixiv 或 Linpx 作者主页链接即可申请下架",
	"如：https://www.pixiv.net/users/12345",
	"也可以发送作者 ID 或使用命令：/black 12345",
])

FURRY_USAGE = "\n".join([
	"发送 Pixiv 或 Linpx 作者主页链接即可申请加入兽人作者名单",
	"如：https://www.pixiv.net/users/12345",
	"也可以发送作者 ID 或使用命令：/furry 12345",
])

# 管理员快捷方式：参数解析与 /black、/furry 完全一致，只是跳过申请 / 核验流程
ADMIN_DENIED = "⚠️ 仅中转频道管理员可以直接修改名单"
ADD_FURRY_USAGE = "\n".join([
	"用法：/furryadd 作者 ID 或主页链接（仅中转频道管理员）",
	"支持批量：/furryadd 123 456（也可用逗号 / 顿号分隔，或回复含多条作者链接的消息）",
])
ADD_BLACK_USAGE = "用法：/blackadd 作者 ID 或主页链接（仅中转频道管理员）"
# 移除类命令的用法与回执尾注（与添加类对称）
FURRY_REMOVE_USAGE = "\n".join([
	"用法：/furryremove 作者 ID 或主页链接（仅中转频道管理员）",
	"支持批量：/furryremove 123 456（也可用逗号 / 顿号分隔，或回复含多条作者链接的消息）",
])
BLACK_REMOVE_USAGE = "用法：/blackremove 作者 ID 或主页链接（仅中转频道管理员）"
FURRY_REMOVE_FOOTER = "🛡 管理员直接移除"
BLACK_REMOVE_FOOTER = "🛡 管理员解除拉黑"


def _reply_text(message) -> str:
	"""取被回复消息的正文：管理员可回复一条含多条作者链接的消息再发命令。"""
	replied = getattr(message, "reply_to_message", None)
	if replied is None:
		return ""
	return str(getattr(replied, "text", "") or getattr(replied, "caption", "") or "")


def _first_author_link(context: ContextTypes.DEFAULT_TYPE) -> str:
	"""取命令的第一个参数并归一化成作者主页链接；没有参数返回空串。"""
	args = context.args or []
	return normalize_author_link(args[0]) if args else ""


async def black(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/black：带作者 ID / 主页链接时给出下架确认键盘，否则回用法提示。"""
	message = update.effective_message
	if message is None:
		return

	link = _first_author_link(context)
	if not link:
		await message.reply_text(BLACK_USAGE, disable_web_page_preview=True)
		return

	await message.reply_text(
		BLACKLIST_NOTICE,
		reply_markup=confirm_black_keyboard(link),
		disable_web_page_preview=True,
	)


async def furry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/furry：带作者 ID / 主页链接时给出兽人作者申请确认键盘。"""
	message = update.effective_message
	if message is None:
		return

	link = _first_author_link(context)
	if not link:
		await message.reply_text(FURRY_USAGE, disable_web_page_preview=True)
		return

	try:
		# 复用按钮入口：已拉黑 / 已在名单 / 审核中的状态检查都在这里
		await apply_furry(update, context, data=f"af;{link}")
	except SourceError as e:
		await message.reply_text(str(e))
	except Exception:
		logger.exception("兽人作者申请检查失败 link=%s", link)
		await message.reply_text(
			"获取作者信息失败，请稍后再试，或直接发送作者主页链接。")


async def _ensure_admin(
		update: Update, context: ContextTypes.DEFAULT_TYPE, command: str) -> bool:
	"""快捷方式的强制校验：非管理员只回一句拒绝，不透露参数用法。"""
	message = update.effective_message
	user = update.effective_user
	if message is None or user is None:
		return False

	decision = await transit_admin_policy(context.bot).check(user.id)
	if decision.allowed:
		return True

	logger.warning(
		"非管理员尝试执行 %s user=%s status=%s",
		command, user.id, decision.status)
	await message.reply_text(
		"无法确认你的管理员身份，请稍后重试"
		if decision.status is None else ADMIN_DENIED)
	return False


async def _admin_links(
		update: Update,
		context: ContextTypes.DEFAULT_TYPE,
		*,
		command: str,
		usage: str) -> tuple[Message, User, list[str]] | None:
	"""管理命令的公共前置：校验管理员 → 取消息 / 操作人 → 解析作者列表。

	返回 None 表示已经回复过拒绝或用法提示，调用方直接返回即可。
	"""
	if not await _ensure_admin(update, context, command):
		return None
	message = update.effective_message
	user = update.effective_user
	if message is None or user is None:
		return None
	links = extract_author_links(context.args, _reply_text(message))
	if not links:
		await message.reply_text(usage)
		return None
	return message, user, links


def _append_missing_names(lines: list[str], entries: list[tuple]) -> None:
	"""汇总没抓到名字的作者：名单照常写入，只是暂时只记了 ID。"""
	missing = [author_id for author_id, name, *_ in entries if not name]
	if not missing:
		return
	lines.append(
		"⚠️ 没抓到作者名，名单里暂时只记了 ID："
		+ "、".join(f"#a{author_id}" for author_id in missing))


def _append_receipt_failure(lines: list[str], failed: int) -> None:
	"""中转回执发送失败时的统一提示；failed 为 0 时不占篇幅。"""
	if failed:
		lines.append(
			f"⚠️ 中转频道回执发送失败 {failed} 条，请检查 TRANSIT_CHANNEL")


async def add_furry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/furryadd：管理员直接把作者写进兽人作者名单，回执留在中转频道。"""
	parsed = await _admin_links(
		update, context, command="/furryadd", usage=ADD_FURRY_USAGE)
	if parsed is None:
		return
	message, user, links = parsed

	batch = await AdminAuthorService().add_furry(links, note=FURRY_NOTE)
	receipt_failed = 0
	for author_id, name in batch.added:
		receipt = receipt_text(
			ReviewResult("approved", author_id, name or author_id), user)
		receipt += f"\n🛡 {FURRY_NOTE}"
		if not await send_transit_message(context, receipt):
			receipt_failed += 1

	lines = [
		f"✅ 已加入兽人作者名单：{name or author_id}（#a{author_id}）"
		for author_id, name in batch.added
	]
	lines += [
		f"ℹ️ 已在兽人作者名单中，未重复写入：{name}（#a{author_id}）"
		for author_id, name in batch.existing
	]
	if batch.blacklisted:
		lines += [
			f"⚠️ 已在黑名单中，未写入：{name}（#a{author_id}）"
			for author_id, name in batch.blacklisted
		]
		lines.append("黑名单优先于兽人作者名单：如需放行，请先把作者移出黑名单")
	_append_missing_names(lines, batch.added)
	if batch.added and not receipt_failed:
		lines.append(f"中转频道已留下回执（{len(batch.added)} 条）")
	_append_receipt_failure(lines, receipt_failed)
	await message.reply_text("\n".join(lines))


async def add_black(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/blackadd：管理员直接把作者写进黑名单，并下架频道里的历史分享。"""
	parsed = await _admin_links(
		update, context, command="/blackadd", usage=ADD_BLACK_USAGE)
	if parsed is None:
		return
	message, user, links = parsed

	batch = await AdminAuthorService().add_black(
		links,
		takedown=lambda author_id: takedown_history(context, author_id),
		note=BLACK_NOTE,
	)
	receipt_failed = 0
	added_notices: list[tuple[str, str, str]] = []
	for item in batch.added:
		notice = takedown_notice(item.takedown)
		added_notices.append((item.author_id, item.name, notice))
		retry = retry_takedown_keyboard(item.author_id) if item.takedown.failed else None
		receipt = review_receipt(
			BlacklistReview("approved", item.author_id, item.name or item.author_id),
			user,
			item.takedown,
		)
		receipt += f"\n🛡 {BLACK_NOTE}"
		if not await send_transit_message(context, receipt, reply_markup=retry):
			receipt_failed += 1

	lines = [
		f"✅ 已加入黑名单：{name or author_id}（#a{author_id}）"
		for author_id, name, _ in added_notices
	]
	lines += [
		f"ℹ️ 已在黑名单中，未重复写入：{name}（#a{author_id}）"
		for author_id, name in batch.existing
	]
	_append_missing_names(lines, added_notices)
	if len(added_notices) == 1:
		if added_notices[0][2]:
			lines.append(added_notices[0][2])
	elif added_notices:
		for author_id, _, notice in added_notices:
			if notice:
				lines.append(f"#a{author_id} 下架结果：")
				lines.append(notice)
	_append_receipt_failure(lines, receipt_failed)
	await message.reply_text("\n".join(lines))


def _remove_receipt(
		title: str,
		author_id: str,
		name: str,
		user,
		*,
		footer: str,
		extra: str = "") -> str:
	"""移除类命令留在中转频道的回执：版式与核验回执一致，尾注标明是管理员改的。"""
	operator = f"{user.first_name} {user.last_name if user.last_name else ''}".strip()
	lines = [title, f"➖ 已移除：{name}（#a{author_id}）"]
	if extra:
		lines.append(extra)
	lines.append(f"👤 操作：{operator}（#u{user.id}）")
	lines.append(footer)
	return "\n".join(lines)


async def remove_furry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/furryremove：管理员把作者移出兽人作者名单（不拉黑、不删历史分享）。"""
	parsed = await _admin_links(
		update, context, command="/furryremove", usage=FURRY_REMOVE_USAGE)
	if parsed is None:
		return
	message, user, links = parsed

	batch = AdminAuthorService().remove_furry(links)
	receipt_failed = 0
	for author_id, name in batch.removed:
		if not await send_transit_message(context, _remove_receipt(
			"🐺 #兽人作者名单已移除", author_id, name, user,
			footer=FURRY_REMOVE_FOOTER)):
			receipt_failed += 1

	lines = [
		f"✅ 已移出兽人作者名单：{name}（#a{author_id}）"
		for author_id, name in batch.removed
	]
	lines += [
		f"ℹ️ 不在兽人作者名单中，跳过：{name}（#a{author_id}）"
		for author_id, name in batch.missing
	]
	if batch.still_blacklisted:
		lines.append(
			f"其中 {batch.still_blacklisted} 位仍在黑名单中，依然不能下载 / 分享")
	if len(batch.removed) > batch.still_blacklisted:
		lines.append("移出的作者不再允许下载与分享；用户可重新申请收录")
	_append_receipt_failure(lines, receipt_failed)
	await message.reply_text("\n".join(lines))


async def remove_black(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/blackremove：管理员解除拉黑；历史分享没删干净时先不放行。"""
	parsed = await _admin_links(
		update, context, command="/blackremove", usage=BLACK_REMOVE_USAGE)
	if parsed is None:
		return
	message, user, links = parsed

	batch = await AdminAuthorService().remove_black(
		links,
		takedown=lambda author_id: takedown_history(context, author_id),
	)
	receipt_failed = 0
	for item in batch.removed:
		notice = takedown_notice(item.takedown) if item.takedown.total else ""
		if not await send_transit_message(context, _remove_receipt(
			"🈲 #作者黑名单已解除", item.author_id, item.name, user,
			footer=BLACK_REMOVE_FOOTER, extra=notice)):
			receipt_failed += 1

	lines = [
		f"✅ 已解除拉黑：{item.name}（#a{item.author_id}）"
		for item in batch.removed
	]
	lines += [
		f"ℹ️ 不在黑名单中，跳过：{name}（#a{author_id}）"
		for author_id, name in batch.missing
	]
	for item in batch.blocked:
		notice = takedown_notice(item.takedown)
		lines.append(f"⚠️ 未解除拉黑：{item.name}（#a{item.author_id}）")
		if notice:
			lines.append(notice)
	if batch.removed:
		lines.append(
			"作者回到未收录状态，历史分享不会恢复；"
			"如需恢复下载 / 分享，请用 /furryadd 或让用户重新申请")
	if batch.blocked:
		lines.append(
			"请先在中转频道点「🔁 重试删除」，或稍后重新执行 /blackremove")
	_append_receipt_failure(lines, receipt_failed)
	await message.reply_text("\n".join(lines))
