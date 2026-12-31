"""下载类 callback：dn / ds / dst / dsz / dan（Telegram 展示层）。"""

from __future__ import annotations

import asyncio
import html
import logging

from telegram import Update, User
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from handlers.callbacks.share import display_name, schedule_auto_share
from handlers.callbacks.texts import forbidden_text
from handlers.telegram import log_to_test_channel, reply, report_unhandled_error, upload_file
from handlers.telegram.reply import delete_later
from keyboards import down_series_keyboard, share_novel_keyboard
from services import (
	DownloadArtifact,
	DownloadForbiddenError,
	DownloadOutcome,
	DownloadQuotaExceededError,
	DownloadService,
	DownloadInvalidLinkError,
	DownloadUnsupportedActionError,
	get_author_pack_limiter,
	get_series_zip_limiter,
)


logger = logging.getLogger(__name__)

STARTED = "开始打包下载，请稍后……"
BUSY = "该作者正在打包下载"
SERIES_BUSY = "该系列正在打包下载"
SUPPORT = "还请去源网站，给作者一个收藏/评论，以表支持"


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


def _chat_id(update: Update) -> int | str | None:
	chat = getattr(update, "effective_chat", None)
	return chat.id if chat is not None else None


def _background_pack(
	action: str,
	user: User | None,
	context: ContextTypes.DEFAULT_TYPE,
	service: DownloadService,
	link: str,
) -> bool:
	"""未命中缓存的作者整包 / 系列 zip 放到后台。

	没有 Application 时仍在当前更新里做完。系列 txt 与单篇不走这里。
	"""
	if user is None or getattr(context, "application", None) is None:
		return False
	if action == "dan":
		return not service.has_cached_author_pack(link)
	if action == "dsz":
		return not service.has_cached_series_zip(link)
	return False


def _pack_slot(action: str):
	"""作者整包与系列 zip 各有一个名额，互不占用。"""
	if action == "dsz":
		return get_series_zip_limiter(), SERIES_BUSY
	return get_author_pack_limiter(), BUSY


async def _tell(query, context, chat_id, text: str) -> None:
	"""改原提示；改不了再发一条新消息。"""
	if query is not None:
		try:
			await query.edit_message_text(text)
			return
		except Exception:
			logger.warning("编辑下载提示失败", exc_info=True)
	if chat_id is None:
		return
	try:
		await context.bot.send_message(chat_id=chat_id, text=text)
	except Exception:
		logger.warning("发送下载提示失败", exc_info=True)


def _error_text(error: Exception) -> str | None:
	"""下载失败时给用户看的句子。未识别的异常返回 None，由调用方另报。"""
	if isinstance(error, DownloadInvalidLinkError):
		return "请发送一个有效的小说、系列或作者链接。"
	if isinstance(error, DownloadUnsupportedActionError):
		return "暂不支持该下载操作。"
	if isinstance(error, FileNotFoundError):
		return "抱歉，未找到生成的文件"
	if isinstance(error, OSError):
		# 落盘失败（磁盘满 / 无权限 / 路径被占）：不把 WinError / 服务器路径甩给用户
		return "生成文件失败（磁盘或权限问题），请稍后重试。"
	if isinstance(error, DownloadQuotaExceededError):
		return quota_text(error)
	if isinstance(error, DownloadForbiddenError):
		return forbidden_text(error.access.status, error.access.author_name)
	return None


async def _send_artifact(
	update: Update,
	context: ContextTypes.DEFAULT_TYPE,
	artifact: DownloadArtifact,
	*,
	user: User | None,
	chat_id: int | str | None,
) -> str:
	"""把产物发给用户，回传 file_id 供服务层写缓存。"""
	sent = await upload_file(
		update, context,
		path=artifact.path,
		file_id=artifact.file_id,
		filename=artifact.filename,
		chat_id=chat_id,
		reply_markup=share_novel_keyboard(
			artifact.kind, artifact.item_id, artifact.file_type),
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


async def _finish(
	update: Update,
	context: ContextTypes.DEFAULT_TYPE,
	query,
	user: User | None,
	outcome: DownloadOutcome,
) -> None:
	"""文件已经发出：登记自动私密分享，并把按钮消息改成支持作者的提示。"""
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
		await query.edit_message_text(SUPPORT)
		delete_later(context, query.message, 2)


async def _enqueue_pack(
	update: Update,
	context: ContextTypes.DEFAULT_TYPE,
	*,
	action: str,
	service: DownloadService,
	link: str,
	user: User,
) -> None:
	"""占一个打包名额，然后把抓取和上传交给后台任务。

	只有作者整包扣每日配额。系列 zip 不扣。
	"""
	query = update.callback_query
	chat_id = _chat_id(update)
	limiter, busy = _pack_slot(action)
	if not limiter.try_acquire():
		await reply(update, context, busy)
		return

	if action == "dan":
		try:
			service.reserve_author_quota(user.id)
		except DownloadQuotaExceededError as error:
			limiter.release()
			await reply(update, context, quota_text(error))
			return
		except Exception:
			limiter.release()
			raise

	await _tell(query, context, chat_id, STARTED)
	try:
		context.application.create_task(_run_pack(
			update, context, action=action, service=service, link=link,
			user=user, chat_id=chat_id,
		))
	except Exception:
		limiter.release()
		if action == "dan":
			service.refund_author_quota(user.id)
		raise


async def _run_pack(
	update: Update,
	context: ContextTypes.DEFAULT_TYPE,
	*,
	action: str,
	service: DownloadService,
	link: str,
	user: User,
	chat_id: int | str | None,
) -> None:
	"""后台打包。名额在结束时归还；作者整包失败时的额度由 deliver 归还。

	任务若在 ``deliver`` 还没开始时就被取消，作者整包在这里补一次归还。
	``deliver`` 自己失败时已经归还，不能再退一次。系列 zip 没有配额。
	"""
	query = update.callback_query
	limiter, _busy = _pack_slot(action)
	entered = False

	async def run() -> DownloadOutcome:
		nonlocal entered
		entered = True
		return await service.deliver(
			action, link,
			upload=lambda artifact: _send_artifact(
				update, context, artifact, user=user, chat_id=chat_id),
			user_id=user.id,
			quota_reserved=action == "dan",
		)

	try:
		try:
			outcome = await run()
		finally:
			limiter.release()
	except asyncio.CancelledError:
		if action == "dan" and not entered:
			service.refund_author_quota(user.id)
		raise
	except Exception as error:
		text = _error_text(error)
		if text is None:
			logger.exception("打包失败 action=%s link=%s", action, link)
			report_unhandled_error(update, context, error)
			text = "生成文件失败，请稍后重试。"
		await _tell(query, context, chat_id, text)
		return

	await _finish(update, context, query, user, outcome)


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

	# 作者整包 / 系列 zip 未命中缓存：先回复再返回，抓取不占用这条 update
	if user is not None and _background_pack(
			action, user, context, service, link):
		await _enqueue_pack(
			update, context, action=action, service=service,
			link=link, user=user)
		return

	if query:
		await query.edit_message_text("正在获取文件，请稍候……")

	chat_id = _chat_id(update)

	async def send(artifact: DownloadArtifact) -> str:
		return await _send_artifact(
			update, context, artifact, user=user, chat_id=chat_id)

	try:
		# 下载阶段不上传 WebDAV：确认分享 / 中转放行后再归档长期区
		# 下载作者（dan）按 TG 用户扣减每日配额；缓存命中走这里，不进后台
		outcome = await service.deliver(
			action, link, upload=send,
			user_id=user.id if user is not None else None)
	except Exception as error:
		text = _error_text(error)
		if text is None:
			raise
		await reply(update, context, text)
		return

	if outcome.format_choice_link:
		await choose_series_format(
			update, context, link=outcome.format_choice_link)
		return

	await _finish(update, context, query, user, outcome)
