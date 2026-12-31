"""分享类 callback（Telegram 展示层）。

用户侧：snp / sna / snn（公开 / 私密 / 拒绝分享）。
中转频道：cfy（按分享目标规则放行到正式频道）/ cfn（不通过，结掉卡片）。
超时：下载后 `AUTO_PRIVATE_SHARE_MINUTES` 内没有任何分享选择 → 到期自动按私密分享发送
（`schedule_auto_share` / `auto_private_share` / `resume_auto_shares`）；点任一分享按钮即取消。

WebDAV：无临时区。仅在以下时机上传长期区（root/小说/年/月）：
  1. 用户公开 / 匿名分享且进入正式频道；
  2. 中转管理员 cfy 放行。
  SHARE_MODE=test 不写生产根目录：未配 WEBDAV_TEST_ROOT 时直接跳过。

本地文件删除：
  1. 正式频道分享成功并完成归档后；
  2. 用户拒绝分享 / 中转 cfn / 作者禁止；
  3. 下载后按 LOCAL_FILE_KEEP_SECONDS 超时（含中转等待审核未处理）。
  中转分享成功时不删本地，留给 cfy 优先读源文件。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

from telegram import Update
from telegram.ext import ContextTypes

from config import AUTO_PRIVATE_SHARE_MINUTES, AUTO_SHARE_NOTICE_DELETE_SECONDS
from handlers.callbacks.review import close_transit_message, ensure_transit_admin
from handlers.callbacks.texts import forbidden_text
from handlers.telegram import reply, upload_file
from handlers.telegram.reply import delete_later
from infra.files import remove_file, safe_filename
from keyboards import check_furry_keyboard, import_to_legado_keyboard
from services import (
	AutoShareService,
	AutoShareTask,
	ShareRequest,
	ShareResult,
	ShareService,
	WebDAVService,
)
from services.share_service import official_caption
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
	update: Update | None,
	context: ContextTypes.DEFAULT_TYPE,
	*,
	file_id: str,
	filename: str,
	item_id: str,
	local_path: str = "",
) -> None:
	"""上传长期区：优先本地源文件，否则 get_file(file_id)。

	失败不影响已经完成的频道分享，只记日志并可选提示用户
	（自动私密分享没有 Update，`update` 为 None 时只记日志）。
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
		if update is not None:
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
	await ShareService().discard_local(cache_key, local_path)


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
	update: Update | None,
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
	"""按缓存 key 删本地源文件（拒绝 / 禁止分享时）；路径由服务层查缓存。"""
	cache_key = f"{kind}:{item_id}:{file_type}"
	schedule_delete_local(context, cache_key=cache_key)


async def send_share_document(
	update: Update | None,
	context: ContextTypes.DEFAULT_TYPE,
	*,
	chat_id: str,
	file_id: str,
	local_path: str,
	filename: str | None,
	caption: str,
	reply_markup,
) -> tuple[int, str]:
	"""向一个目标上传分享文件，返回 (message_id, file_id)。

	显式传了 chat_id（频道 / 群组）时 `update` 可以是 None（超时自动私密分享没有 Update）。
	"""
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
	return sent.message_id, (sent.file_id or file_id)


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


def share_uploader(update: Update | None, context: ContextTypes.DEFAULT_TYPE):
	"""生成「把分享产物发到一个频道」的上传适配器（手动 / 超时自动私密分享共用）。

	中转挂核验键盘，正式频道挂开源阅读键盘；优先 file_id，没有则用本地源文件。
	"""

	async def send(artifact, chat_id: str) -> tuple[int, str]:
		markup = (
			check_furry_keyboard(artifact.link)
			if artifact.transit
			else import_to_legado_keyboard(artifact.link)
		)
		return await send_share_document(
			update, context,
			chat_id=chat_id,
			file_id=artifact.file_id,
			local_path=artifact.local_path,
			filename=artifact.filename or None,
			caption=artifact.caption,
			reply_markup=markup,
		)

	return send


async def share(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str, public: bool) -> ShareResult | None:
	"""把缓存中的文件分享到目标频道：成功返回结果，失败返回 None。"""
	parsed = parse_share_data(data)
	if parsed is None:
		await reply(update, context, "分享参数不完整")
		return None

	kind, item_id, file_type = parsed
	# 用户已经做了分享选择：撤掉「超时自动私密分享」的待办（不论这次成功与否）
	AutoShareService().cancel(kind, item_id, file_type)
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

	result = await ShareService().share(
		request, upload=share_uploader(update, context))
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
	# 按钮已由 router 在进入这里之前清掉。再清一次会让 Telegram 返回
	# 「Message is not modified」，异常发生在取消待办之前，超时自动私密分享就不会停。
	parsed = parse_share_data(data)
	if parsed is None:
		return
	kind, item_id, file_type = parsed
	# 用户拒绝分享：撤掉「超时自动私密分享」的待办，再删本地
	AutoShareService().cancel(kind, item_id, file_type)
	# 拒绝分享：立刻删本地，不上传网盘
	schedule_delete_cached(
		context, kind=kind, item_id=item_id, file_type=file_type)


# ----- 中转频道核验：cfy / cfn -----
def link_from_data(data: str) -> str:
	"""解析 `cfy;{link}` / `cfn;{link}` 里的作品链接。"""
	parts = data.split(";", 1)
	return parts[1].strip() if len(parts) > 1 else ""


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


async def share_transit_approve(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	"""cfy：按当前分享目标规则放行中转作品，并结掉卡片。"""
	if not await ensure_transit_admin(update, context, "cfy"):
		return

	link = link_from_data(data)
	query = update.callback_query
	message = query.message if query else None

	async def send(artifact, chat_id: str) -> tuple[int, str]:
		return await send_share_document(
			update, context,
			chat_id=chat_id,
			file_id=artifact.file_id,
			local_path=artifact.local_path,
			filename=artifact.filename or None,
			caption=artifact.caption,
			reply_markup=import_to_legado_keyboard(artifact.link),
		)

	result = await ShareService().approve_transit(
		link,
		raw_caption=getattr(message, "caption", "") or "",
		transit_chat_id=getattr(message, "chat_id", None),
		transit_message_id=getattr(message, "message_id", None),
		upload=send,
	)
	if result.status == "invalid_link":
		await close_transit_message(update, context, "链接无法解析，未转发")
		return
	if result.status == "cache_missing":
		await close_transit_message(
			update, context, "缓存已失效，无法转发；请让分享者重新下载后再分享")
		return
	if result.status == "forbidden":
		await close_transit_message(update, context, "该作者当前已不可分享，未转发")
		return
	if result.status == "no_channel":
		await close_transit_message(update, context, "未配置分享频道")
		return
	if result.status == "failed":
		await close_transit_message(
			update, context, "转发到分享频道失败，请稍后重试")
		return

	artifact = result.artifact
	if artifact is not None:
		# 中转放行 = 确认进入正式频道：上传 WebDAV 长期区后再删本地
		schedule_archive_then_delete(
			update, context,
			cache_key=artifact.cache_key,
			file_id=artifact.file_id or "",
			filename=artifact.filename or f"{artifact.item_id}.txt",
			item_id=artifact.item_id,
			local_path=artifact.local_path or "",
		)

	receipt = transit_receipt(
		approved=True, link=link, user=update.effective_user)
	if result.partial_failed:
		receipt += "\n⚠️ 部分目标发送失败"
	await close_transit_message(update, context, receipt)


async def share_transit_reject(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, data: str) -> None:
	"""cfn：不通过，结掉中转卡片，不发布到正式频道。"""
	if not await ensure_transit_admin(update, context, "cfn"):
		return

	link = link_from_data(data)
	query = update.callback_query
	message = query.message if query else None
	result = ShareService().reject_transit(
		link,
		transit_chat_id=getattr(message, "chat_id", None),
		transit_message_id=getattr(message, "message_id", None),
	)
	if result.cache_key:
		# 未通过：不上传网盘，删本地
		schedule_delete_local(
			context,
			cache_key=result.cache_key,
			local_path=result.local_path,
		)
	await close_transit_message(
		update, context,
		transit_receipt(
			approved=False, link=link, user=update.effective_user))


# ----- 超时自动私密分享 -----
@dataclass
class _AutoShareContext:
	"""自动私密分享没有 Update：只带 bot 与 application 的最小上下文。"""

	bot: object
	application: object


def auto_shared_text(result: ShareResult) -> str:
	"""自动私密分享后给下载者的私聊提示：说明是超时自动发、不加下载作者次数。"""
	reason = f"下载后超过 {AUTO_PRIVATE_SHARE_MINUTES} 分钟没有选择分享方式"
	if result.transit:
		text = (
			f"⏰ {reason}，作品已自动转入中转频道 {format_channels(result.channels)} 等待核验")
	else:
		text = f"⏰ {reason}，作品已自动私密分享至 {format_channels(result.channels)}"
	if result.failed_channels:
		text += f"\n{format_channels(result.failed_channels)} 发送失败"
	if result.group_failed:
		text += "\n群组发送失败"
	return text


async def _notify_auto_shared(
		context, task: AutoShareTask, result: ShareResult) -> None:
	"""私聊告诉下载者作品已被自动私密分享；发送失败只记日志。

	提示发出后按 `AUTO_SHARE_NOTICE_DELETE_SECONDS` 自动删除（不留长期占着会话）；
	删除调度失败也只记日志，不影响已经完成的分享。
	"""
	user_id = str(task.user_id or "")
	if not user_id.isdigit():
		return
	try:
		message = await context.bot.send_message(
			chat_id=int(user_id), text=auto_shared_text(result))
	except Exception:
		logger.warning(
			"通知用户自动私密分享失败 user=%s", user_id, exc_info=True)
		return
	try:
		delete_later(context, message, AUTO_SHARE_NOTICE_DELETE_SECONDS)
	except Exception:
		logger.warning(
			"调度自动私密分享提示过期删除失败 user=%s", user_id, exc_info=True)


async def auto_private_share(
		context: ContextTypes.DEFAULT_TYPE, *, cache_key: str) -> ShareResult | None:
	"""到期自动私密分享：取走待办 → 按私密分享发送 → 归档 / 删本地 / 通知下载者。

	待办已被取消（用户点了任一分享按钮）或还没到点返回 None，不发送。
	"""
	outcome = await AutoShareService(share=ShareService()).run(
		cache_key, upload=share_uploader(None, context))
	task, result = outcome.task, outcome.result
	if task is None or result is None:
		return None
	if result.status != "shared":
		logger.info("自动私密分享未发送 %s：%s", cache_key, result.status)
		if result.status == "forbidden":
			# 与手动分享一致：作者已被禁止时不留本地源文件
			schedule_delete_cached(
				context, kind=task.kind, item_id=task.item_id, file_type=task.file_type)
		return result

	artifact = result.artifact
	if artifact is not None and not result.transit and artifact.file_type == "txt":
		# 正式频道：与手动分享一致，先归档长期区再删本地
		schedule_archive_then_delete(
			None, context,
			cache_key=artifact.cache_key,
			file_id=artifact.file_id or "",
			filename=artifact.filename or "",
			item_id=artifact.item_id,
			local_path=artifact.local_path or "",
		)
	# 中转：不归档、不删本地（等 cfy / cfn 或缓存 TTL）
	await _notify_auto_shared(context, task, result)
	return result


def _auto_share_context(
		context: ContextTypes.DEFAULT_TYPE) -> _AutoShareContext | None:
	"""从回调上下文取出「bot + application」；没有 Application 时返回 None。"""
	application = getattr(context, "application", None)
	if application is None:
		return None
	return _AutoShareContext(bot=context.bot, application=application)


async def _auto_share_after(context, task: AutoShareTask) -> None:
	"""等到点再执行自动私密分享；整段异常只记日志，不影响其他待办。"""
	try:
		if task.delay_seconds > 0:
			await asyncio.sleep(task.delay_seconds)
		await auto_private_share(context, cache_key=task.cache_key)
	except Exception:
		logger.exception("自动私密分享失败 %s", task.cache_key)


def schedule_auto_share(
		context: ContextTypes.DEFAULT_TYPE,
		*,
		kind: str,
		item_id: str,
		file_type: str = "txt",
		user_id: int | str | None = None,
		user_name: str = "") -> AutoShareTask | None:
	"""下载成功：登记「超时自动私密分享」待办并挂后台任务。

	只有 txt 有分享按钮（zip / 作者整包不进待办）；没有 Application
	（测试替身 / 无事件循环）时既不登记也不调度：没有任务能把它执行掉。
	"""
	shim = _auto_share_context(context)
	if shim is None or file_type != "txt":
		return None
	task = AutoShareService().schedule(
		kind, item_id, file_type, user_id=user_id, user_name=user_name)
	if not task.cache_key:
		return None
	_spawn(shim, _auto_share_after(shim, task))
	logger.info(
		"已登记自动私密分享 %s：%.0f 秒后未选择分享方式就按私密分享发送",
		task.cache_key, task.delay_seconds)
	return task


def resume_auto_shares(application) -> int:
	"""启动时把没执行的待办重新挂上任务（进程重启不丢）；到点的立即执行。"""
	shim = _AutoShareContext(
		bot=getattr(application, "bot", None), application=application)
	pending = AutoShareService().pending()
	for task in pending:
		_spawn(shim, _auto_share_after(shim, task))
	if pending:
		logger.info("恢复 %s 条自动私密分享待办", len(pending))
	return len(pending)
