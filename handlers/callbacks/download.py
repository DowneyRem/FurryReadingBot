"""下载类 callback：dn / ds / dst / dsz / dan（Telegram 展示层）。"""

from __future__ import annotations

import asyncio
import logging

from telegram import Update
from telegram.ext import ContextTypes

from config import WEBDAV_PENDING_UPLOAD_TIMEOUT_SECONDS
from handlers.telegram import reply, upload_file
from handlers.telegram.reply import delete_later
from keyboards import down_series_keyboard, share_novel_keyboard
from services import (
	DownloadArtifact,
	DownloadForbiddenError,
	DownloadService,
	DownloadInvalidLinkError,
	DownloadUnsupportedActionError,
	WebDAVService,
)


logger = logging.getLogger(__name__)


async def choose_series_format(
		update: Update, context: ContextTypes.DEFAULT_TYPE,
		*, link: str) -> None:
	"""series 的 txt 与 zip 缓存同时存在时，编辑当前按钮让用户做选择。"""
	text = "该系列已有 txt 与 zip 缓存，请选择要下载的格式"
	markup = down_series_keyboard(link, auto=False)
	query = update.callback_query
	if query:
		await query.edit_message_text(text, reply_markup=markup)
	else:
		await reply(update, context, text, reply_markup=markup, delete_after=0)


def forbidden_text(status: str, author_name: str) -> str:
	if status == "blacklisted":
		return f"作者 {author_name} 已禁止通过本 Bot 下载与分享"
	return f"作者 {author_name} 不在兽人作者名单中，暂不能下载与分享"


async def download(
	update: Update, context: ContextTypes.DEFAULT_TYPE,
	*, data: str,) -> None:

	query = update.callback_query
	action, _, link = data.partition(";")

	service = DownloadService()
	if not service.supports_action(action):
		await reply(update, context, "暂不支持该下载操作。")
		return

	if query:
		await query.edit_message_text("正在获取文件，请稍候……")

	async def send(artifact: DownloadArtifact) -> str:
		"""把 service 的产物发给用户，回传 file_id 供服务层写缓存。"""
		sent = await upload_file(
			update, context,
			path=artifact.path,
			file_id=artifact.file_id,
			filename=artifact.filename,
			reply_markup=share_novel_keyboard(artifact.kind, artifact.item_id, artifact.file_type),
			caption=artifact.caption,
		)
		return sent.file_id

	async def archive(artifact: DownloadArtifact) -> str:
		"""把刚生成的 txt 暂存到 WebDAV 临时区；只有确认分享后才转长期区。

		zip / 作者整包没有分享按钮，不占网盘；未配置 WebDAV 或上传失败返回空，
		分享时会退回 get_file 兜底。
		"""
		if artifact.file_type != "txt" or artifact.path is None:
			return ""
		webdav = WebDAVService()
		if not webdav.enabled:
			return ""
		# 网盘慢不能拖住下载回执：超时就放弃，分享时再走 get_file 兜底
		result = await asyncio.wait_for(
			webdav.upload_pending(artifact.path),
			timeout=WEBDAV_PENDING_UPLOAD_TIMEOUT_SECONDS,
		)
		if not result.ok:
			logger.warning("WebDAV 临时区上传失败：%s", result.detail)
			return ""
		return result.remote_path

	try:
		outcome = await service.deliver(
			action, link, upload=send, archive=archive)
	except DownloadInvalidLinkError:
		await reply(update, context, "请发送一个有效的小说、系列或作者链接。")
		return
	except DownloadUnsupportedActionError:
		await reply(update, context, "暂不支持该下载操作。")
		return
	except OSError:
		# 落盘失败（磁盘满 / 无权限 / 路径被占）：infra 已经带 traceback 记了日志，
		# 这里只回一句中文，不把 WinError / 服务器路径甩给用户
		await reply(update, context, "生成文件失败（磁盘或权限问题），请稍后重试。")
		return
	except DownloadForbiddenError as e:
		await reply(update, context, forbidden_text(e.access.status, e.access.author_name))
		return

	if outcome.format_choice_link:
		await choose_series_format(
			update, context, link=outcome.format_choice_link)
		return

	if query and query.message:
		await query.edit_message_text("还请去源网站，给作者一个收藏/评论，以表支持")
		delete_later(context, query.message, 2)
