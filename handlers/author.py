"""作者相关命令：`/black` 申请下架、`/furry` 申请加入兽人作者名单，
以及管理员快捷方式 `/blackadd`、`/furryadd`、`/blackremove`、`/furryremove`。

前两个命令共用同一套参数解析（作者 ID 或作者主页链接）；后续流程分别复用
`handlers.callbacks.blacklist`（材料 → 送审 → 核验）与
`handlers.callbacks.apply`（后果告知 → 确认 → 送审）。

四个管理命令都强制校验中转频道管理员，通过后不做任何前置要求（不要截图、
不二次确认、不写申请记录），直接改 `data/*.json`，再把回执留在中转频道：

  - `add`：加名单（`blackadd` 还会同步下架频道里的历史分享）；
  - `remove`：移出名单（`blackremove` 会先把没删干净的历史分享重试一遍，
    仍有失败就不解除拉黑，否则「🔁 重试删除」按钮会失效）。

四个管理命令都支持批量：参数可给多个 ID / 链接（空格、逗号、顿号等分隔），
也可以回复一条含多条作者链接的消息再发命令。每个作者单独写名单、单独发一条
中转回执；已在名单（add）或不在名单（remove）的作者跳过，不重复发消息。
`blackadd` 的下架失败按钮、`blackremove` 的「删除失败不解除」都按作者各自处理。
"""

from __future__ import annotations

import logging
import re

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
from services import BlacklistReview, ReviewResult
from sources import fetch, resolve_source
from sources.errors import SourceError
from sources.pixiv.urls import url_author
from storage import get_lists
from utils.links import get_id, get_url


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
# 名单 note：与走流程写下的「兽人作者申请通过」/「作者本人申请下架」区分开
FURRY_NOTE = "管理员直接添加"
BLACK_NOTE = "管理员直接拉黑"
# 移除类命令的用法与回执尾注（与添加类对称）
FURRY_REMOVE_USAGE = "\n".join([
	"用法：/furryremove 作者 ID 或主页链接（仅中转频道管理员）",
	"支持批量：/furryremove 123 456（也可用逗号 / 顿号分隔，或回复含多条作者链接的消息）",
])
BLACK_REMOVE_USAGE = "用法：/blackremove 作者 ID 或主页链接（仅中转频道管理员）"
FURRY_REMOVE_FOOTER = "🛡 管理员直接移除"
BLACK_REMOVE_FOOTER = "🛡 管理员解除拉黑"


# 批量参数分隔：空白 + 中英文逗号、顿号、分号、竖线
_BATCH_SEPARATORS = re.compile(r"[\s,，、;；|]+")


def _author_link(arg: str, *, allow_id: bool = True) -> str:
	"""把 /black、/furry、/blackadd、/furryadd 的参数归一化成 Pixiv 作者主页链接。

	`allow_id=False` 时只认作者主页链接，用于扫描被回复消息的正文，
	避免把正文里的普通数字误当成作者 ID。
	"""
	value = (arg or "").strip()
	if not value:
		return ""
	if allow_id and value.isdigit():
		return url_author(value)
	source = resolve_source(value)
	if source is None or not source.is_author_link(value):
		return ""
	author_id = get_id(value)
	return url_author(author_id) if author_id else ""


def _reply_text(message) -> str:
	"""取被回复消息的正文：管理员可回复一条含多条作者链接的消息再发命令。"""
	replied = getattr(message, "reply_to_message", None)
	if replied is None:
		return ""
	return str(getattr(replied, "text", "") or getattr(replied, "caption", "") or "")


def _links_in(text: str, *, allow_id: bool) -> list[str]:
	"""从一段文本里取出作者主页链接；`allow_id` 控制裸数字是否算作者 ID。"""
	urls = get_url(text)
	if isinstance(urls, str):
		urls = [urls]
	links = [link for link in (_author_link(url) for url in urls) if link]
	# 没有 http(s) 前缀的裸 ID / 简写链接，交给 _author_link 兜底
	if not links and allow_id:
		link = _author_link(text)
		if link:
			links.append(link)
	return links


def _author_links(args, reply_text: str = "") -> list[str]:
	"""把命令参数 / 被回复正文里的所有作者 ID 归一化成 Pixiv 主页链接。

	既支持空格分隔的多个参数（`/furryadd 123 456`），也支持逗号、顿号等
	紧凑写法（`/furryadd 123,456`），还会扫描一段包含多个作者主页链接的
	文本；结果按出现顺序按作者 ID 去重。
	"""
	links: list[str] = []
	seen: set[str] = set()

	def push(link: str) -> None:
		author_id = get_id(link)
		if not link or not author_id or author_id in seen:
			return
		seen.add(author_id)
		links.append(link)

	for arg in args or []:
		raw = str(arg or "").strip()
		if not raw:
			continue
		for chunk in _BATCH_SEPARATORS.split(raw):
			for link in _links_in(chunk, allow_id=True):
				push(link)

	# 被回复的正文只认真正的作者链接，不把普通数字当作者 ID
	for chunk in _BATCH_SEPARATORS.split(reply_text or ""):
		for link in _links_in(chunk, allow_id=False):
			push(link)

	return links


def _first_author_link(context: ContextTypes.DEFAULT_TYPE) -> str:
	"""取命令的第一个参数并归一化成作者主页链接；没有参数返回空串。"""
	args = context.args or []
	return _author_link(args[0]) if args else ""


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
	links = _author_links(context.args, _reply_text(message))
	if not links:
		await message.reply_text(usage)
		return None
	return message, user, links


async def _author_name(link: str) -> str:
	"""抓一次作者名；失败只记日志（写名单不依赖网络，名单允许只记 ID）。"""
	try:
		author = await fetch(link)
		return str(getattr(author, "author_name", "") or "")
	except Exception:
		logger.warning("抓取作者信息失败 link=%s", link, exc_info=True)
		return ""


def _list_name(store, author_id: str) -> str:
	"""名单里没记名字时回落到作者 ID，回复 / 回执文案统一走这里。"""
	return store.get_name(author_id) or author_id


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
	"""/furryadd：管理员直接把作者写进兽人作者名单，回执留在中转频道。

	支持批量：每个作者单独写名单、单独发一条中转回执；已在名单里的作者跳过，
	不重复发回执。
	"""
	parsed = await _admin_links(
		update, context, command="/furryadd", usage=ADD_FURRY_USAGE)
	if parsed is None:
		return
	message, user, links = parsed

	# 不做任何前置要求：不写申请记录、不占冷却，直接写名单
	lists = get_lists()
	added: list[tuple[str, str]] = []
	existing: list[tuple[str, str]] = []
	blacklisted: list[tuple[str, str]] = []
	receipt_failed = 0

	for link in links:
		author_id = get_id(link)
		if lists.is_blacklisted(author_id):
			blacklisted.append(
				(author_id, _list_name(lists.blacklist, author_id)))
			continue
		if lists.is_furryauthor(author_id):
			existing.append(
				(author_id, _list_name(lists.furrylist, author_id)))
			continue

		# 只给真正要写入的作者抓名字：批量时省掉已存在作者的请求
		name = await _author_name(link)
		lists.add_furrylist(author_id, name=name, note=FURRY_NOTE)
		added.append((author_id, name))

		# 一个作者一条回执；回执复用核验通过的 receipt_text（没有申请记录，
		# 会自动省掉「🈸 申请」那行），末尾加一行尾注，标明这次是管理员直接加的
		receipt = receipt_text(
			ReviewResult("approved", author_id, name or author_id), user)
		receipt += f"\n🛡 {FURRY_NOTE}"
		if not await send_transit_message(context, receipt):
			receipt_failed += 1

	lines = [
		f"✅ 已加入兽人作者名单：{name or author_id}（#a{author_id}）"
		for author_id, name in added
	]
	lines += [
		f"ℹ️ 已在兽人作者名单中，未重复写入：{name}（#a{author_id}）"
		for author_id, name in existing
	]
	if blacklisted:
		lines += [
			f"⚠️ 已在黑名单中，未写入：{name}（#a{author_id}）"
			for author_id, name in blacklisted
		]
		lines.append("黑名单优先于兽人作者名单：如需放行，请先把作者移出黑名单")
	_append_missing_names(lines, added)
	if added and not receipt_failed:
		lines.append(f"中转频道已留下回执（{len(added)} 条）")
	_append_receipt_failure(lines, receipt_failed)
	await message.reply_text("\n".join(lines))


async def add_black(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/blackadd：管理员直接把作者写进黑名单，并下架频道里的历史分享。

	支持批量：每个作者单独写名单、单独发一条中转回执；已在黑名单里的作者跳过，
	不重复发回执。
	"""
	parsed = await _admin_links(
		update, context, command="/blackadd", usage=ADD_BLACK_USAGE)
	if parsed is None:
		return
	message, user, links = parsed

	lists = get_lists()
	added: list[tuple[str, str, str]] = []
	existing: list[tuple[str, str]] = []
	receipt_failed = 0

	for link in links:
		author_id = get_id(link)
		if lists.is_blacklisted(author_id):
			existing.append(
				(author_id, _list_name(lists.blacklist, author_id)))
			continue

		name = await _author_name(link)
		# 与核验通过一致：先移出兽人名单再加黑；写盘后再删历史分享，
		# 删除失败不回头改名单，回执上给「重试删除」入口
		lists.remove_furrylist(author_id)
		lists.add_blacklist(author_id, name=name, note=BLACK_NOTE)
		takedown = await takedown_history(context, author_id)
		notice = takedown_notice(takedown)
		added.append((author_id, name, notice))

		retry = retry_takedown_keyboard(author_id) if takedown.failed else None
		# 回执复用核验通过的 review_receipt（含「🗑️ 已删除」、省掉「🈸 申请人」），
		# 末尾加一行尾注，标明这次是管理员直接拉黑的
		receipt = review_receipt(
			BlacklistReview("approved", author_id, name or author_id), user, takedown)
		receipt += f"\n🛡 {BLACK_NOTE}"
		if not await send_transit_message(context, receipt, reply_markup=retry):
			receipt_failed += 1

	lines = [
		f"✅ 已加入黑名单：{name or author_id}（#a{author_id}）"
		for author_id, name, _ in added
	]
	lines += [
		f"ℹ️ 已在黑名单中，未重复写入：{name}（#a{author_id}）"
		for author_id, name in existing
	]
	_append_missing_names(lines, added)
	if len(added) == 1:
		if added[0][2]:
			lines.append(added[0][2])
	elif added:
		for author_id, _, notice in added:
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
	"""/furryremove：管理员把作者移出兽人作者名单（不拉黑、不删历史分享）。

	支持批量：每个作者单独写名单、单独发一条中转回执；不在名单里的作者跳过，
	不发回执。
	"""
	parsed = await _admin_links(
		update, context, command="/furryremove", usage=FURRY_REMOVE_USAGE)
	if parsed is None:
		return
	message, user, links = parsed

	lists = get_lists()
	removed: list[tuple[str, str]] = []
	missing: list[tuple[str, str]] = []
	still_blacklisted = 0
	receipt_failed = 0

	for link in links:
		author_id = get_id(link)
		if not lists.is_furryauthor(author_id):
			missing.append(
				(author_id, _list_name(lists.furrylist, author_id)))
			continue

		name = _list_name(lists.furrylist, author_id)
		lists.remove_furrylist(author_id)
		removed.append((author_id, name))
		if lists.is_blacklisted(author_id):
			still_blacklisted += 1
		if not await send_transit_message(context, _remove_receipt(
			"🐺 #兽人作者名单已移除", author_id, name, user,
			footer=FURRY_REMOVE_FOOTER)):
			receipt_failed += 1

	lines = [
		f"✅ 已移出兽人作者名单：{name}（#a{author_id}）"
		for author_id, name in removed
	]
	lines += [
		f"ℹ️ 不在兽人作者名单中，跳过：{name}（#a{author_id}）"
		for author_id, name in missing
	]
	if still_blacklisted:
		lines.append(
			f"其中 {still_blacklisted} 位仍在黑名单中，依然不能下载 / 分享")
	if len(removed) > still_blacklisted:
		lines.append("移出的作者不再允许下载与分享；用户可重新申请收录")
	_append_receipt_failure(lines, receipt_failed)
	await message.reply_text("\n".join(lines))


async def remove_black(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
	"""/blackremove：管理员解除拉黑；历史分享没删干净时先不放行。

	支持批量：每个作者单独处理、单独发一条中转回执；不在黑名单里的作者跳过，
	删除失败的那个作者保持拉黑。
	"""
	parsed = await _admin_links(
		update, context, command="/blackremove", usage=BLACK_REMOVE_USAGE)
	if parsed is None:
		return
	message, user, links = parsed

	lists = get_lists()
	removed: list[tuple[str, str]] = []
	missing: list[tuple[str, str]] = []
	blocked: list[tuple[str, str, str]] = []
	receipt_failed = 0

	for link in links:
		author_id = get_id(link)
		if not lists.is_blacklisted(author_id):
			missing.append(
				(author_id, _list_name(lists.blacklist, author_id)))
			continue

		name = _list_name(lists.blacklist, author_id)
		# 先处理完待重试的下架：还有删不掉的记录就不解除拉黑，
		# 否则解除后「🔁 重试删除」会因作者已不在黑名单而拒绝执行
		takedown = await takedown_history(context, author_id)
		if takedown.failed:
			blocked.append((author_id, name, takedown_notice(takedown)))
			continue

		lists.remove_blacklist(author_id)
		removed.append((author_id, name))
		notice = takedown_notice(takedown) if takedown.total else ""
		if not await send_transit_message(context, _remove_receipt(
			"🈲 #作者黑名单已解除", author_id, name, user,
			footer=BLACK_REMOVE_FOOTER, extra=notice)):
			receipt_failed += 1

	lines = [
		f"✅ 已解除拉黑：{name}（#a{author_id}）"
		for author_id, name in removed
	]
	lines += [
		f"ℹ️ 不在黑名单中，跳过：{name}（#a{author_id}）"
		for author_id, name in missing
	]
	for author_id, name, notice in blocked:
		lines.append(f"⚠️ 未解除拉黑：{name}（#a{author_id}）")
		if notice:
			lines.append(notice)
	if removed:
		lines.append(
			"作者回到未收录状态，历史分享不会恢复；"
			"如需恢复下载 / 分享，请用 /furryadd 或让用户重新申请")
	if blocked:
		lines.append(
			"请先在中转频道点「🔁 重试删除」，或稍后重新执行 /blackremove")
	_append_receipt_failure(lines, receipt_failed)
	await message.reply_text("\n".join(lines))
