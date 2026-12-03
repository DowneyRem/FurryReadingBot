"""未捕获异常上报：文案、脱敏、限流与发送。

从 ``bot.py`` 抽出，供全局 ``error_handler`` 与 ``/pack`` 等显式上报复用；
本模块只依赖 ``config`` / ``utils``，不 import ``bot``，避免循环依赖。
"""

from __future__ import annotations

import logging
from datetime import datetime

from config import BOT_TOKEN, PIXIV_COOKIE, TRANSIT_CHANNEL, WEBDAV_PASSWORD
from utils.error_report import (
	ErrorReporter,
	error_report_text,
	error_signature,
	redact_secrets,
)


logger = logging.getLogger(__name__)

# 同一异常 10 分钟内只报一次，全局 1 小时最多 20 条
_error_reporter = ErrorReporter()
# traceback 里可能带请求 URL / 登录态，上报前统一替换成 ***
_ERROR_SECRETS = (BOT_TOKEN, PIXIV_COOKIE, WEBDAV_PASSWORD)


async def send_error_report(context, text: str) -> None:
	"""后台上报；失败只写日志，绝不影响 Bot 运行。"""
	try:
		await context.bot.send_message(
			chat_id=TRANSIT_CHANNEL,
			text=text,
			disable_web_page_preview=True,
		)
	except Exception:
		logger.exception("错误上报发送失败")


def report_unhandled_error(update, context, error: BaseException) -> bool:
	"""把未处理异常按限流上报；返回是否已排队发送。

	全局 ``error_handler`` 与 ``/pack`` 这类「已经 catch 过、但仍需上报」
	的调用方共用；发送放后台任务，不再向外抛异常。
	"""
	if not TRANSIT_CHANNEL:
		return False
	if not _error_reporter.should_send(error_signature(error)):
		return False

	text = error_report_text(
		update,
		error,
		suppressed=_error_reporter.take_suppressed(),
		when=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
	)
	application = getattr(context, "application", None)
	if application is None:
		logger.warning("没有 Application，错误上报已跳过")
		return False
	application.create_task(
		send_error_report(context, redact_secrets(text, _ERROR_SECRETS)))
	return True


async def error_handler(update, context) -> None:
	"""未捕获异常：写日志，并按限流把脱敏后的 traceback 发到中转频道。"""
	logger.error("更新处理出错: %s", context.error, exc_info=context.error)
	report_unhandled_error(update, context, context.error)
