"""分享类 callback（Telegram 展示层）。

用户侧：snp / sna / snn（公开 / 私密 / 拒绝分享）。
中转频道：cfy（按分享目标规则放行到正式频道）/ cfn（不通过，结掉卡片）。

WebDAV：无临时区。仅在以下时机上传长期区（root/小说/年/月）：
  1. 用户公开 / 匿名分享且进入正式频道；
  2. 中转管理员 cfy 放行。

本地文件删除：
  1. 正式频道分享成功并完成归档后；
  2. 用户拒绝分享 / 中转 cfn / 作者禁止；
  3. 下载后按 LOCAL_FILE_KEEP_SECONDS（默认 3 天）超时（含中转等待审核未处理）。
  中转分享成功时不删本地，留给 cfy 优先读源文件。
"""

from __future__ import annotations

import logging
from pathlib import Path

from telegram import Update
from telegram.ext import ContextTypes

from handlers.callbacks.download import forbidden_text
from handlers.callbacks.review import close_transit_message, ensure_transit_admin
from handlers.telegram import reply, upload_file
from infra.files import remove_file, safe_filename
from keyboards import check_furry_keyboard, import_to_legado_keyboard
from policy.author import AuthorPolicy
from services import ShareRequest, ShareResult, ShareService, WebDAVService
from services.packaging import discard as packaging_discard
from services.share_service import TRANSIT_NOTICE
from sources import resolve_source
from storage.file_cache import FileCacheStore, get_file_cache
from storage.share_records import get_share_records
from utils.links import get_id
from utils.time import format_remaining


logger = logging.getLogger(__name__)

# 无本地源文件时从 Telegram 取回再上传长期区；单文件用完即删
FALLBACK_DIR = Path(__file__).resolve().parents[2] / "files" / "webdav"


async def _upload_archive(service: WebDAVService, path: Path) -> str:
	"""上传单个文件到长期区；失败抛异常，返回远端路径。"""
	result = await service.upload(path)
	if not result.ok:
		raise RuntimeError(result.detail or "上传失败")
	return str(result.remote_path or "")


async def archive_official(
	update: Update,
	context: ContextTypes.DEFAULT_TYPE,
	*,
	file_id: str,
	filename: str,
	item_id: str,
	local_path: str = "",
) -> None:
	"""上传长期区：优先本地源文件，否则 get_file(file_id)。

	失败不影响已经完成的频道分享，只记日志并可选提示用户。
	"""
	service = WebDAVService()
	if not service.enabled:
		return

	source = Path(local_path) if local_path else None
	if source is not None and source.is_file():
		try:
			remote = await _upload_archive(service, source)
			logger.info("WebDAV 本地源文件归档完成：%s", remote)
			return
		except Exception as error:
			logger.warning(
				"WebDAV 本地源文件归档失败，改走 get_file：%s", error, exc_info=True)

	if not file_id:
		logger.warning("WebDAV 归档跳过：无 file_id 也无本地文件 item=%s", item_id)
		return

	target: Path | None = None
	try:
		FALLBACK_DIR.mkdir(parents=True, exist_ok=True)
		target = FALLBACK_DIR / safe_filename(
			filename or f"{item_id}.txt", max_len=120)
		tg_file = await context.bot.get_file(file_id)
		await tg_file.download_to_drive(custom_path=target)
		remote = await _upload_archive(service, target)
		logger.info("WebDAV 归档完成：%s", remote)
	except Exception as error:
		logger.warning(
			"WebDAV 归档失败 %s：%s", file_id, error, exc_info=True)
		try:
			await reply(
				update, context,
				f"⚠️ 已分享，但 WebDAV 归档失败：{error}", delete_after=10)
		except Exception:
			logger.warning("提示 WebDAV 归档失败时出错", exc_info=True)
	finally:
		if target is not None:
			await remove_file(target)


async def delete_local(cache_key: str, local_path: str = "") -> None:
	"""立刻删除本地源文件，并清掉缓存里的 local_path。"""
	path = local_path
	if not path:
		cached = get_file_cache().get_valid(cache_key)
		if cached is not None:
			path = str(cached.local_path or "")
	if path:
		try:
			await packaging_discard(Path(path))
		except Exception:
			logger.exception("删除本地文件失败 %s", path)
	try:
		get_file_cache().clear_local_path(cache_key)
	except Exception:
		logger.exception("清理缓存 local_path 失败 %s", cache_key)


def _spawn(context: ContextTypes.DEFAULT_TYPE, coro) -> None:
	application = getattr(context, "application", None)
	if application is None:
		return
	application.create_task(coro)


def schedule_delete_local(
	context: ContextTypes.DEFAULT_TYPE,
	*,
	cache_key: str,
	local_path: str = "",
) -> None:
	"""后台删本地文件。"""
	_spawn(context, delete_local(cache_key, local_path))


def schedule_archive_then_delete(
	update: Update,
	context: ContextTypes.DEFAULT_TYPE,
	*,
	cache_key: str,
	file_id: str,
	filename: str,
	item_id: str,
	local_path: str = "",
) -> None:
	"""先归档长期区，再删本地，避免上传读到一半文件被删。"""

	async def _run() -> None:
		await archive_official(
			update, context,
			file_id=file_id, filename=filename, item_id=item_id,
			local_path=local_path)
		await delete_local(cache_key, local_path)

	_spawn(context, _run())


def schedule_delete_cached(
	context: ContextTypes.DEFAULT_TYPE,
	*,
	kind: str,
	item_id: str,
	file_type: str,
) -> None:
	"""按缓存 key 删本地源文件（拒绝 / 禁止分享时）；路径由 `delete_local()` 查缓存。"""
	cache_key = FileCacheStore.make_key(kind, item_id, file_type)
	schedule_delete_local(context, cache_key=cache_key)


async def send_share_document(
	update: Update,
	context: ContextTypes.DEFAULT_TYPE,
	*,
	chat_id: str,
	cache_key: str,
	file_id: str,
	local_path: str,
	filename: str | None,
	caption: str,
	reply_markup,
) -> tuple[int, str]:
	"""向一个目标上传分享文件；拿到新 file_id 时写回缓存，返回 (message_id, file_id)。"""
	local = local_path or None
	if local and not Path(local).is_file():
		local = None
	sent = await upload_file(
		update, context,
		file_id=file_id or None,
		path=local,
		filename=filename,
		chat_id=chat_id,
		caption=caption,
		reply_markup=reply_markup,
	)
	current_file_id = file_id
	if sent.file_id and not file_id:
		get_file_cache().update_file_id(cache_key, sent.file_id)
		current_file_id = sent.file_id
	return sent.message_id, current_file_id


def parse_share_data(data: str) -> tuple[str, str, str] | None:
	"""解析 `{action};{kind};{item_id};{file_type}` 里的作品参数。"""
	parts = data.split(";")
	if len(parts) < 3:
		return None
	file_type = parts[3] if len(parts) > 3 else "txt"
	return parts[1], parts[2], file_type


def display_name(user) -> str:
	"""Telegram 用户展示名；`user` 为空时返回空串。"""
	if user is None:
		return ""
	return f"{user.first_name} {user.last_name if user.last_name else ''}".strip()


def format_channels(channels: tuple[str, ...]) -> str:
	"""把目标频道拼成展示文案；没配频道时给一个兜底词。"""
	return "、".join(channels) if channels else "频道"


def shared_text(result: ShareResult, *, public: bool) -> str:
	if result.transit:
		text = f"暂时无法判断是否为兽人小说\n现已转入中转频道 {format_channels(result.channels)}\n等待核验"
	else:
		text = f"已经{'公开' if public else '匿名'}分享至 {format_channels(result.channels)}"
	if result.failed_channels:
		text += f"\n{format_channels(result.failed_channels)} 发送失败"
	if result.group_failed:
		text += "\n群组发送失败"
	return text


async def share(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str, public: bool) -> ShareResult | None:
	"""把缓存中的文件分享到目标频道：成功返回结果，失败返回 None。"""
	parsed = parse_share_data(data)
	if parsed is None:
		await reply(update, context, "分享参数不完整")
		return None

	kind, item_id, file_type = parsed
	query = update.callback_query
	user = query.from_user if query else None
	request = ShareRequest(
		kind=kind,
		item_id=item_id,
		file_type=file_type,
		public=public,
		user_id=user.id if user else None,
		user_name=display_name(user),
	)

	async def send(artifact, chat_id: str) -> int:
		"""发到一个频道：优先 file_id；没有则用本地源文件。

		中转挂核验键盘，正式频道挂开源阅读键盘。
		"""
		markup = (
			check_furry_keyboard(artifact.link)
			if artifact.transit
			else import_to_legado_keyboard(artifact.link)
		)
		message_id, _ = await send_share_document(
			update, context,
			chat_id=chat_id,
			cache_key=artifact.cache_key,
			file_id=artifact.file_id,
			local_path=artifact.local_path,
			filename=artifact.filename,
			caption=artifact.caption,
			reply_markup=markup,
		)
		return message_id

	result = await ShareService().share(request, upload=send)
	if result.status == "inflight":
		await reply(update, context, "该作品正在分享中，请稍候再试")
		return None
	if result.status == "cooldown":
		await reply(
			update, context,
			f"该作品刚刚已经分享过，{format_remaining(result.remaining_seconds)}后可再次分享")
		return None
	if result.status == "cache_missing":
		await reply(update, context, "缓存已失效，请重新下载后再分享")
		return None
	if result.status == "forbidden":
		await reply(update, context, forbidden_text(result.author_status, result.author_name))
		schedule_delete_cached(
			context, kind=kind, item_id=item_id, file_type=file_type)
		return None
	if result.status == "no_channel":
		await reply(
			update, context,
			"未配置中转频道" if result.transit else "未配置分享频道")
		return None
	if result.status == "failed":
		await reply(update, context, "分享失败，请稍后重试")
		return None

	artifact = result.artifact
	if artifact is None:
		return result

	# 正式频道：上传 WebDAV 长期区后再删本地。
	# 中转：不上传网盘、不删本地——等 cfy/cfn 或本地 TTL 超时，保证审查期有源文件。
	if not result.transit and artifact.file_type == "txt":
		schedule_archive_then_delete(
			update, context,
			cache_key=artifact.cache_key,
			file_id=artifact.file_id or "",
			filename=artifact.filename or "",
			item_id=artifact.item_id,
			local_path=artifact.local_path or "",
		)
	return result


async def _share_entry(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str, public: bool) -> None:
	result = await share(update, context, data=data, public=public)
	if result is not None:
		await reply(update, context, shared_text(result, public=public))


async def share_public(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	await _share_entry(update, context, data=data, public=True)


async def share_private(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	await _share_entry(update, context, data=data, public=False)


async def share_reject(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	query = update.callback_query
	if query is not None:
		await query.edit_message_reply_markup(reply_markup=None)

	parsed = parse_share_data(data)
	if parsed is None:
		return
	kind, item_id, file_type = parsed
	# 拒绝分享：立刻删本地，不上传网盘
	schedule_delete_cached(
		context, kind=kind, item_id=item_id, file_type=file_type)


# ----- 中转频道核验：cfy / cfn -----
def official_caption(caption: str) -> str:
	"""去掉中转 caption 顶部的「待核验」提示，得到正式频道用的文案。"""
	text = (caption or "").strip()
	if text.startswith(TRANSIT_NOTICE):
		text = text[len(TRANSIT_NOTICE):].lstrip("\n")
	return text


def link_from_data(data: str) -> str:
	"""解析 `cfy;{link}` / `cfn;{link}` 里的作品链接。"""
	parts = data.split(";", 1)
	return parts[1].strip() if len(parts) > 1 else ""


def work_from_link(link: str) -> tuple[str, str] | None:
	"""作品链接 → (kind, item_id)；来源不认识 / 解析不出 id 时返回 None。"""
	source = resolve_source(link)
	if source is None:
		return None
	if source.is_series_link(link):
		kind = "series"
	elif source.is_novel_link(link):
		kind = "novel"
	elif source.is_author_link(link):
		kind = "author"
	else:
		return None
	item_id = get_id(link)
	return (kind, item_id) if item_id else None


def transit_receipt(
		*, approved: bool, link: str, user) -> str:
	"""结掉中转卡片后，留在频道里的回执。"""
	lines = [
		"✅ #兽人小说已放行" if approved else "❌ #兽人小说未通过",
		f"🔗 {link}" if link else "🔗 （链接缺失）",
	]
	if user is not None:
		lines.append(f"👤 操作人：{display_name(user)}（#u{user.id}）")
	return "\n".join(lines)


def drop_transit_record(
		kind: str, item_id: str, author_id: str, message) -> None:
	"""卡片即将删除：先把这条中转消息从分享记录里摘掉。

	不摘的话，作者日后被下架时 `TakedownService` 会去删一条已经删掉的消息，
	在回执里留下永远失败的「删除失败」。
	"""
	if message is None or not author_id:
		return
	chat_id = getattr(message, "chat_id", None)
	message_id = getattr(message, "message_id", None)
	if not chat_id or not message_id:
		return
	get_share_records().remove_message(
		author_id, kind, item_id, chat_id, message_id)


async def share_transit_approve(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	"""cfy：按当前分享目标规则放行中转作品，并结掉卡片。"""
	if not await ensure_transit_admin(update, context, "cfy"):
		return

	link = link_from_data(data)
	work = work_from_link(link)
	if work is None:
		await close_transit_message(update, context, "链接无法解析，未转发")
		return
	kind, item_id = work

	cache_key = FileCacheStore.make_key(kind, item_id, "txt")
	cached = get_file_cache().get_valid(cache_key)
	if not cached:
		await close_transit_message(
			update, context, "缓存已失效，无法转发；请让分享者重新下载后再分享")
		return
	if not AuthorPolicy().check(cached.author_id, cached.author_name).can_download:
		await close_transit_message(update, context, "该作者当前已不可分享，未转发")
		return

	# cfy 放行与用户分享共用同一套目标规则（按模式与评分选频道 + 群组）
	targets = ShareService().targets(cached.score).send
	if not targets:
		await close_transit_message(update, context, "未配置分享频道")
		return

	query = update.callback_query
	message = query.message if query else None
	caption = official_caption(getattr(message, "caption", "") or "")
	keyboard = import_to_legado_keyboard(str(cached.link or ""))
	file_id = str(cached.file_id or "")
	local_path = str(cached.local_path or "")
	sent: list[tuple[str, int]] = []
	failed: list[str] = []
	for chat_id in targets:
		try:
			message_id, file_id = await send_share_document(
				update, context,
				chat_id=chat_id, cache_key=cache_key,
				file_id=file_id, local_path=local_path,
				filename=cached.file_name or None,
				caption=caption, reply_markup=keyboard,
			)
		except Exception:
			logger.exception(
				"中转放行转发失败 %s:%s chat=%s", kind, item_id, chat_id)
			failed.append(chat_id)
			continue
		sent.append((chat_id, message_id))

	if not sent:
		await close_transit_message(
			update, context, "转发到分享频道失败，请稍后重试")
		return

	# 中转放行 = 确认进入正式频道：上传 WebDAV 长期区后再删本地
	schedule_archive_then_delete(
		update, context,
		cache_key=cache_key,
		file_id=file_id or "",
		filename=str(cached.file_name or f"{item_id}.txt"),
		item_id=item_id,
		local_path=local_path or "",
	)

	get_share_records().record(
		author_id=cached.author_id,
		author_name=cached.author_name,
		kind=kind,
		item_id=item_id,
		messages=sent,
		title=(caption.splitlines()[0] if caption else ""),
		count=False,
	)
	drop_transit_record(kind, item_id, str(cached.author_id or ""), message)
	receipt = transit_receipt(
		approved=True, link=link, user=update.effective_user)
	if failed:
		receipt += "\n⚠️ 部分目标发送失败"
	await close_transit_message(update, context, receipt)


async def share_transit_reject(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	"""cfn：不通过，结掉中转卡片，不发布到正式频道。"""
	if not await ensure_transit_admin(update, context, "cfn"):
		return

	link = link_from_data(data)
	work = work_from_link(link)

	query = update.callback_query
	message = query.message if query else None
	if work is not None:
		kind, item_id = work
		cache_key = FileCacheStore.make_key(kind, item_id, "txt")
		cached = get_file_cache().get_valid(cache_key)
		drop_transit_record(
			kind, item_id,
			str(cached.author_id or "") if cached else "",
			message)
		# 未通过：不上传网盘，删本地（已有 cached 时不再重复查缓存）
		schedule_delete_local(
			context,
			cache_key=cache_key,
			local_path=str(cached.local_path or "") if cached else "",
		)
	await close_transit_message(
		update, context,
		transit_receipt(
			approved=False, link=link, user=update.effective_user))
