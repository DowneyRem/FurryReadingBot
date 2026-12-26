"""下载类 callback：dn / ds / dst / dsz / dan（Telegram 展示层）。"""

from __future__ import annotations

import html
import logging

from telegram import Update, User
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from handlers.callbacks.share import display_name, schedule_auto_share
from handlers.callbacks.texts import forbidden_text
from handlers.telegram import log_to_test_channel, reply, upload_file
from handlers.telegram.reply import delete_later
from keyboards import down_series_keyboard, share_novel_keyboard
from services import (
	DownloadArtifact,
	DownloadForbiddenError,
	DownloadQuotaExceededError,
	DownloadService,
	DownloadInvalidLinkError,
	DownloadUnsupportedActionError,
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


def quota_text(error: DownloadQuotaExceededError) -> str:
	"""下载作者次数用完时的用户提示：把当天规则和上限说清楚（会员 / 非会员）。"""
	if error.is_member:
		return (
			f"今日下载作者次数已用完（{error.used}/{error.limit} 次）。"
			f"会员每天基础 {error.base_limit + error.member_bonus} 次，"
			f"每公开分享一次可增加 {error.share_bonus} 次，"
			f"最多 {error.member_max_limit} 次，请明天再试。"
		)
	upgrade = (
		f"；开通会员可提升至每天最多 {error.member_max_limit} 次"
		if error.member_max_limit > error.max_limit else "")
	return (
		f"今日下载作者次数已用完（{error.used}/{error.limit} 次）。"
		f"每天可下载作者 {error.base_limit} 次，"
		f"每公开分享一次可增加 {error.share_bonus} 次，"
		f"最多 {error.max_limit} 次{upgrade}，请明天再试。"
	)


# 测试频道日志的标签：按下载动作区分单篇 / 系列 / 作者整包
_KIND_TAGS = {
	"novel": "单篇",
	"series": "系列",
	"author": "作者",
}


def download_log_text(kind: str, user: User | None, caption: str) -> str:
	"""下载留档文案：动作标签 + 申请人（名字挂 tg 链接）同一行 + 文件原有 caption。
	发送时用 HTML 解析：昵称与 caption 都可能带 ``&`` / ``<`` / ``>``，必须转义。
	"""
	tag = _KIND_TAGS.get(kind, "")
	if user is not None:
		name = f"{user.first_name} {user.last_name if user.last_name else ''}".strip()
		linked = f'<a href="tg://user?id={user.id}">{html.escape(name or "未知用户")}</a>'
		header = f"#下载{tag} {linked}（#u{user.id}）"
	else:
		header = tag
	return "\n".join([header, html.escape(caption)])


async def download(
	update: Update, context: ContextTypes.DEFAULT_TYPE,
	*, data: str,) -> None:

	query = update.callback_query
	user = update.effective_user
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
		# 留档：文件已经发到用户手里，再把「动作 + 申请人 + caption」发进测试频道
		# （log_to_test_channel 内部吞异常，日志发不出去不影响下载）
		caption = (artifact.caption or "").strip()
		if caption:
			await log_to_test_channel(
				context,
				download_log_text(artifact.kind, user, caption),
				parse_mode=ParseMode.HTML,
			)
		return sent.file_id

	try:
		# 下载阶段不上传 WebDAV：确认分享 / 中转放行后再归档长期区
		# 下载作者（dan）按 TG 用户扣减每日配额
		outcome = await service.deliver(
			action, link, upload=send,
			user_id=user.id if user is not None else None)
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
	except DownloadQuotaExceededError as e:
		await reply(update, context, quota_text(e))
		return
	except DownloadForbiddenError as e:
		await reply(update, context, forbidden_text(e.access.status, e.access.author_name))
		return

	if outcome.format_choice_link:
		await choose_series_format(
			update, context, link=outcome.format_choice_link)
		return

	# 文件已经发给用户：登记「超时自动私密分享」，到期前点任一分享按钮就会取消待办
	artifact = outcome.artifact
	if artifact is not None:
		schedule_auto_share(
			context,
			kind=artifact.kind,
			item_id=artifact.item_id,
			file_type=artifact.file_type,
			user_id=user.id if user is not None else None,
			user_name=display_name(user),
		)

	if query and query.message:
		await query.edit_message_text("还请去源网站，给作者一个收藏/评论，以表支持")
		delete_later(context, query.message, 2)
