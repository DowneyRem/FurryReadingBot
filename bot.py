from __future__ import annotations

import logging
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
from services.webdav_service import cleanup_pending_loop


logging.basicConfig(
	format="%(asctime)s %(levelname)s %(name)s: %(message)s",
	level=logging.INFO,
)
# httpx 在 INFO 级别会打印带 BOT_TOKEN 的请求 URL
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


async def error_handler(update: object, context) -> None:
	logger.error("更新处理出错: %s", context.error, exc_info=context.error)


async def post_init(application: Application) -> None:
	"""启动后台清理：WebDAV 临时区里未确认分享的文件超时删除。"""
	application.bot_data["webdav_cleanup"] = application.create_task(
		cleanup_pending_loop())


async def post_shutdown(application: Application) -> None:
	"""退出时关闭复用的 aiohttp 会话，并取消临时区清理任务。"""
	task = application.bot_data.pop("webdav_cleanup", None)
	if task is not None:
		task.cancel()
	await close_http()


def main() -> None:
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
		.post_init(post_init)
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
