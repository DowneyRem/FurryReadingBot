from __future__ import annotations

import logging
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from telegram import LinkPreviewOptions
from telegram.constants import ParseMode
from telegram.ext import (
	Application,
	CommandHandler,
	MessageHandler,
	CallbackQueryHandler,
	filters,
	Defaults
)

from handlers import *
from config import *
from infra.http import close_http
from services.packaging import clear_work_root
from services.tag_service import install_tag_archive
from utils.error_report import (
	ErrorReporter,
	error_report_text,
	error_signature,
	redact_secrets,
)


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
# 本地日志固定写 logs/bot.log（已 gitignore）；同时写 stderr → systemd journald
LOG_FILE = "logs/bot.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5
# 错误上报复用中转频道；config 里 TRANSIT_CHANNEL 未配置时会自动回落 TEST_CHANNEL
ERROR_REPORT_CHANNEL = TRANSIT_CHANNEL
logger = logging.getLogger(__name__)
# 同一异常 10 分钟内只报一次，全局 1 小时最多 20 条
_error_reporter = ErrorReporter()
# traceback 里可能带请求 URL / 登录态，上报前统一替换成 ***
_ERROR_SECRETS = (BOT_TOKEN, PIXIV_COOKIE, WEBDAV_PASSWORD)


def setup_logging() -> None:
	"""日志同时写 stderr（systemd 下进 journald）和 logs/bot.log（轮转）。"""
	handlers: list[logging.Handler] = [logging.StreamHandler()]
	try:
		path = Path(LOG_FILE)
		path.parent.mkdir(parents=True, exist_ok=True)
		handlers.append(RotatingFileHandler(
			path,
			maxBytes=LOG_MAX_BYTES,
			backupCount=LOG_BACKUP_COUNT,
			encoding="utf-8",
		))
	except OSError:
		print(f"日志文件 {LOG_FILE} 打不开，只写 stderr", flush=True)

	logging.basicConfig(
		format=LOG_FORMAT, level=logging.INFO, handlers=handlers, force=True)
	# httpx 在 INFO 级别会打印带 BOT_TOKEN 的请求 URL
	logging.getLogger("httpx").setLevel(logging.WARNING)


async def send_error_report(context, text: str) -> None:
	"""后台上报；失败只写日志，绝不影响 Bot 运行。"""
	try:
		await context.bot.send_message(
			chat_id=ERROR_REPORT_CHANNEL,
			text=text,
			disable_web_page_preview=True,
		)
	except Exception:
		logger.exception("错误上报发送失败")


async def error_handler(update: object, context) -> None:
	"""未捕获异常：写日志，并按限流把脱敏后的 traceback 发到中转频道。"""
	logger.error("更新处理出错: %s", context.error, exc_info=context.error)
	if not ERROR_REPORT_CHANNEL:
		return
	if not _error_reporter.should_send(error_signature(context.error)):
		return

	text = error_report_text(
		update,
		context.error,
		suppressed=_error_reporter.take_suppressed(),
		when=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
	)
	application = getattr(context, "application", None)
	if application is None:
		logger.warning("没有 Application，错误上报已跳过")
		return
	# 后台上报：不让 Telegram 超时 / 限流拖慢 update 处理
	application.create_task(
		send_error_report(context, redact_secrets(text, _ERROR_SECRETS)))


async def post_shutdown(application: Application) -> None:
	"""退出时关闭复用的 aiohttp 会话。"""
	await close_http()


def main() -> None:
	setup_logging()
	errors = config_errors()
	if errors:
		raise SystemExit("配置有误，请检查 .env：\n- " + "\n- ".join(errors))
	clear_work_root()
	# 标签接线：未识别写法 → data/unknown_tags.json（模型构造时自动留档）
	install_tag_archive()
	
	defaults = Defaults(
		# parse_mode=ParseMode.HTML,  # 全局默认使用 HTML 解析（可选）
		link_preview_options=LinkPreviewOptions(is_disabled=True),  # 全局默认关闭链接预览
	)
	# 构建应用（v20+ 的核心对象）
	# concurrent_updates：update 并行处理；用 config 里的有界值，不用 True（True = 256 路）
	# post_shutdown：退出时关掉复用的 aiohttp 会话（v20+ 只能通过 builder 传，不是 setter）
	app = (
		Application.builder()
		.token(BOT_TOKEN)
		.defaults(defaults)
		.concurrent_updates(CONCURRENT_UPDATES)
		.post_shutdown(post_shutdown)
		.build()
	)

	# 注册命令
	app.add_handler(CommandHandler("start", start))
	app.add_handler(CommandHandler("help", help_cmd))
	app.add_handler(CommandHandler("ping", ping))
	app.add_handler(CommandHandler("sponsor", sponsor))
	app.add_handler(CommandHandler("down", download))
	app.add_handler(CommandHandler("review", review))
	app.add_handler(CommandHandler("sync", sync))
	app.add_handler(CommandHandler("pack", pack))
	app.add_handler(CommandHandler("black", black))
	app.add_handler(CommandHandler("furry", furry))
	# 管理员快捷方式：强制校验中转频道管理员后直接写名单，回执留在中转频道
	app.add_handler(CommandHandler("blackadd", add_black))
	app.add_handler(CommandHandler("furryadd", add_furry))
	app.add_handler(CommandHandler("blackremove", remove_black))
	app.add_handler(CommandHandler("furryremove", remove_furry))

	# 注册「非命令的私聊文字」
	app.add_handler(
		MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, download)
	)
	# 私聊图片：作者下架申请的材料（图片消息，或以「文件」形式发送的图片）
	app.add_handler(
		MessageHandler(
			(filters.PHOTO | filters.Document.IMAGE) & filters.ChatType.PRIVATE,
			on_photo,
		)
	)

	app.add_handler(CallbackQueryHandler(button_callback))
	app.add_error_handler(error_handler)

	logger.info("Bot 启动中……")
	print("Bot 启动中……")
	app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
	main()
