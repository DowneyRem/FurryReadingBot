"""分享类 callback（Telegram 展示层）。

用户侧：snp / sna / snn（公开 / 私密 / 拒绝分享）。
中转频道：cfy（放行到兽人小说频道 + 群组）/ cfn（不通过，结掉卡片）。

WebDAV 两段式：下载时已把 txt 暂存到临时区（`root/待确认/…`），
这里只负责「确认后 MOVE 到长期区」或「拒绝后删除临时文件」。
只有确认分享的内容才会长期保存。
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
from services.share_service import TRANSIT_NOTICE
from sources import resolve_source
from storage.file_cache import FileCacheStore, get_file_cache
from storage.share_records import get_share_records
from utils.links import get_id
from utils.time import format_remaining


logger = logging.getLogger(__name__)

# MOVE 失败 / 临时区已过期时，从 Telegram 取回一次再上传长期区；单文件删
FALLBACK_DIR = Path(__file__).resolve().parents[2] / "files" / "webdav"


async def upload_official(
	update: Update,
	context: ContextTypes.DEFAULT_TYPE,
	*,
	file_id: str,
	filename: str,
	item_id: str,
	local_path: str = "",
) -> None:
	"""兜底：优先用本地源文件上传长期区；否则从 Telegram get_file。

	延迟删除尚未到期时本地文件还在，可直接上传，不必再绕 Telegram。
	只有确认分享才会走到这里；失败不影响已经完成的分享，只单独提示。
	"""
	service = WebDAVService()
	if not service.enabled:
		return

	# 1) 本地源文件仍在：直接上传，不再下载/拷贝
	source = Path(local_path) if local_path else None
	if source is not None and source.is_file():
		try:
			result = await service.upload(source)
			if not result.ok:
				raise RuntimeError(result.detail or "上传失败")
			logger.info("WebDAV 本地源文件归档完成：%s", result.remote_path)
			return
		except Exception as error:
			logger.warning(
				"WebDAV 本地源文件归档失败，改走 get_file：%s", error, exc_info=True)

	# 2) 没有本地文件时，从 Telegram 取回
	if not file_id:
		logger.warning("WebDAV 兜底归档跳过：无 file_id 也无本地文件 item=%s", item_id)
		return
	target: Path | None = None
	try:
		FALLBACK_DIR.mkdir(parents=True, exist_ok=True)
		target = FALLBACK_DIR / safe_filename(
			filename or f"{item_id}.txt", max_len=120)
		tg_file = await context.bot.get_file(file_id)
		await tg_file.download_to_drive(custom_path=target)
		result = await service.upload(target)
		if not result.ok:
			raise RuntimeError(result.detail or "上传失败")
		logger.info("WebDAV 兜底归档完成：%s", result.remote_path)
	except Exception as error:
		logger.warning(
			"WebDAV 兜底归档失败 %s：%s", file_id, error, exc_info=True)
		try:
			await reply(
				update, context,
				f"⚠️ 已分享，但 WebDAV 归档失败：{error}", delete_after=10)
		except Exception:
			logger.warning("提示 WebDAV 归档失败时出错", exc_info=True)
	finally:
		if target is not None:
			await remove_file(target)


async def promote_archive(
	update: Update,
	context: ContextTypes.DEFAULT_TYPE,
	*,
	remote_path: str,
	file_id: str,
	filename: str,
	item_id: str,
	cache_key: str,
	local_path: str = "",
) -> None:
	"""确认分享：临时区 MOVE 到长期区；否则本地源文件 / get_file 兜底。"""
	try:
		service = WebDAVService()
		if not service.enabled:
			return
		if remote_path:
			result = await service.promote(remote_path)
			if result.ok:
				logger.info("WebDAV 转正完成：%s", result.remote_path)
				get_file_cache().clear_remote_path(cache_key)
				return
			logger.warning(
				"WebDAV 转正失败，改走兜底归档：%s", result.detail)
	except Exception:
		logger.exception("WebDAV 转正异常 %s", remote_path)
	# 临时区没有时：本地源文件还在就直接上传，否则 get_file
	if not local_path:
		cached = get_file_cache().get_valid(cache_key)
		if cached is not None:
			local_path = str(cached.local_path or "")
	await upload_official(
		update, context,
		file_id=file_id, filename=filename, item_id=item_id,
		local_path=local_path)
	get_file_cache().clear_remote_path(cache_key)


async def discard_archive(
	context: ContextTypes.DEFAULT_TYPE,
	*,
	remote_path: str,
	cache_key: str,
) -> None:
	"""拒绝分享：删除临时区文件（幂等），并清掉缓存里的临时路径。"""
	try:
		service = WebDAVService()
		if service.enabled and remote_path:
			result = await service.discard(remote_path)
			if not result.ok:
				logger.warning(
					"WebDAV 临时文件删除失败：%s", result.detail)
	finally:
		get_file_cache().clear_remote_path(cache_key)


def schedule_promote(update, context, **kwargs) -> None:
	"""把「转正」放到后台，不阻塞分享回执；没有 application（单测）时跳过。"""
	application = getattr(context, "application", None)
	if application is None:
		return
	application.create_task(promote_archive(update, context, **kwargs))


def schedule_discard(context, **kwargs) -> None:
	"""把「删除临时文件」放到后台；没有 application（单测）时跳过。"""
	application = getattr(context, "application", None)
	if application is None:
		return
	application.create_task(discard_archive(context, **kwargs))


def schedule_promote_cached(
	update: Update,
	context: ContextTypes.DEFAULT_TYPE,
	*,
	kind: str,
	item_id: str,
	file_type: str,
) -> None:
	"""按缓存里的临时区路径转正（撞冷却时用：该作品此前已确认分享过）。"""
	cache_key = FileCacheStore.make_key(kind, item_id, file_type)
	cached = get_file_cache().get_valid(cache_key)
	if cached is None:
		return
	schedule_promote(
		update, context,
		remote_path=str(cached.remote_path or ""),
		file_id=cached.file_id or "",
		filename=cached.file_name or "",
		item_id=item_id,
		cache_key=cache_key,
		local_path=str(cached.local_path or ""),
	)


def schedule_discard_cached(
	context: ContextTypes.DEFAULT_TYPE,
	*,
	kind: str,
	item_id: str,
	file_type: str,
) -> None:
	"""按缓存里的临时区路径删除副本（拒绝分享 / 作者被禁止时用）。"""
	cache_key = FileCacheStore.make_key(kind, item_id, file_type)
	cached = get_file_cache().get_valid(cache_key)
	if cached is None:
		return
	schedule_discard(
		context,
		remote_path=str(cached.remote_path or ""),
		cache_key=cache_key,
	)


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
	parts = data.split(";")
	# data 如 "snp;{kind};{item_id};{file_type}"
	if len(parts) < 3:
		await reply(update, context, "分享参数不完整")
		return None

	kind, item_id = parts[1], parts[2]
	file_type = parts[3] if len(parts) > 3 else "txt"
	query = update.callback_query
	user = query.from_user if query else None
	user_name = f"{user.first_name} {user.last_name if user.last_name else ''}".strip() if user else ""
	request = ShareRequest(
		kind=kind,
		item_id=item_id,
		file_type=file_type,
		public=public,
		user_id=user.id if user else None,
		user_name=user_name,
	)

	async def send(artifact, chat_id: str) -> int:
		"""发到一个频道：优先 file_id；没有则用本地源文件（首次下载场景）。

		中转挂核验键盘，正式频道挂开源阅读键盘。
		"""
		markup = (
			check_furry_keyboard(artifact.link)
			if artifact.transit
			else import_to_legado_keyboard(artifact.link)
		)
		file_id = artifact.file_id or None
		local = artifact.local_path or None
		if local and not Path(local).is_file():
			local = None
		sent = await upload_file(
			update, context,
			file_id=file_id,
			path=local,
			filename=artifact.filename,
			chat_id=chat_id,
			caption=artifact.caption,
			reply_markup=markup,
		)
		# 首次只有本地路径时，把频道发出去的 file_id 写回缓存，后续复用
		if sent.file_id and not artifact.file_id:
			get_file_cache().update_file_id(artifact.cache_key, sent.file_id)
		return sent.message_id

	result = await ShareService().share(request, upload=send)
	if result.status == "inflight":
		await reply(update, context, "该作品正在分享中，请稍候再试")
		return None
	if result.status == "cooldown":
		await reply(
			update, context,
			f"该作品刚刚已经分享过，{format_remaining(result.remaining_seconds)}后可再次分享")
		# 能撞到冷却，说明该作品此前已确认分享过：
		# 按已确认处理，确保长期区有副本（临时区已过期时由 get_file 兜底）
		schedule_promote_cached(
			update, context,
			kind=kind, item_id=item_id, file_type=file_type)
		return None
	if result.status == "cache_missing":
		await reply(update, context, "缓存已失效，请重新下载后再分享")
		return None
	if result.status == "forbidden":
		await reply(update, context, forbidden_text(result.author_status, result.author_name))
		# 作者已禁止分享：临时区副本也不能留（DELETE 前会先探测是否存在）
		schedule_discard_cached(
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
	# 确认分享：把 WebDAV 临时区文件 MOVE 到长期区；中转等 cfy 放行后再转
	artifact = result.artifact
	if not result.transit and artifact is not None and artifact.file_type == "txt":
		schedule_promote(
			update, context,
			remote_path=artifact.remote_path,
			file_id=artifact.file_id or "",
			filename=artifact.filename or "",
			item_id=artifact.item_id,
			cache_key=artifact.cache_key,
			local_path=artifact.local_path or "",
		)
	return result


async def share_public(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	result = await share(update, context, data=data, public=True)
	if result is not None:
		await reply(update, context, shared_text(result, public=True))


async def share_private(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	result = await share(update, context, data=data, public=False)
	if result is not None:
		await reply(update, context, shared_text(result, public=False))


async def share_reject(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	query = update.callback_query
	if query is not None:
		await query.edit_message_reply_markup(reply_markup=None)

	# 拒绝分享 = 未确认：立刻删掉 WebDAV 临时区副本，不进入长期区
	parts = data.split(";")
	if len(parts) < 3:
		return
	schedule_discard_cached(
		context,
		kind=parts[1],
		item_id=parts[2],
		file_type=parts[3] if len(parts) > 3 else "txt",
	)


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
		user_name = f"{user.first_name} {user.last_name if user.last_name else ''}".strip()
		lines.append(f"👤 操作人：{user_name}（#u{user.id}）")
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
	"""cfy：把中转卡片里的作品发到兽人小说频道，并结掉卡片。"""
	if not await ensure_transit_admin(update, context, "cfy"):
		return

	link = link_from_data(data)
	work = work_from_link(link)
	if work is None:
		await close_transit_message(update, context, "链接无法解析，未转发")
		return
	kind, item_id = work

	# 分享按钮只挂在 txt 上，中转卡片也只会是 txt
	cached = get_file_cache().get_valid(
		FileCacheStore.make_key(kind, item_id, "txt"))
	if not cached:
		await close_transit_message(
			update, context, "缓存已失效，无法转发；请让分享者重新下载后再分享")
		return
	if not AuthorPolicy().check(cached.author_id, cached.author_name).can_download:
		await close_transit_message(update, context, "该作者当前已不可分享，未转发")
		return

	# 放行的作品就是兽人小说：与低分分享一致（兽人小说频道 + 群组）
	targets = ShareService().novels_channels()
	if not targets:
		await close_transit_message(update, context, "未配置兽人小说频道")
		return

	query = update.callback_query
	message = query.message if query else None
	caption = official_caption(getattr(message, "caption", "") or "")
	keyboard = import_to_legado_keyboard(str(cached.link or ""))
	sent: list[tuple[str, int]] = []
	failed: list[str] = []
	for chat_id in targets:
		try:
			message_sent = await upload_file(
				update, context,
				file_id=cached.file_id,
				filename=cached.file_name or None,
				chat_id=chat_id,
				caption=caption,
				reply_markup=keyboard,
			)
		except Exception:
			logger.exception(
				"中转放行转发失败 %s:%s chat=%s", kind, item_id, chat_id)
			failed.append(chat_id)
			continue
		sent.append((chat_id, message_sent.message_id))

	if not sent:
		await close_transit_message(
			update, context, "转发到兽人小说频道失败，请稍后重试")
		return

	# 管理员放行 = 确认分享：临时区转长期区；否则本地源文件 / get_file 兜底
	schedule_promote(
		update, context,
		remote_path=str(cached.remote_path or ""),
		file_id=cached.file_id or "",
		filename=cached.file_name or f"{item_id}.txt",
		item_id=item_id,
		cache_key=FileCacheStore.make_key(kind, item_id, "txt"),
		local_path=str(cached.local_path or ""),
	)

	# 正式频道 / 群组的消息都要进分享记录，作者下架时才删得到
	get_share_records().record(
		author_id=cached.author_id,
		author_name=cached.author_name,
		kind=kind,
		item_id=item_id,
		messages=sent,
		title=(caption.splitlines()[0] if caption else ""),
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
		if cached is not None:
			# 未通过 = 未确认：删掉 WebDAV 临时区副本
			schedule_discard_cached(
				context, kind=kind, item_id=item_id, file_type="txt")
	await close_transit_message(
		update, context,
		transit_receipt(
			approved=False, link=link, user=update.effective_user))
