from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from telegram import (
	BotCommand,
	BotCommandScopeAllPrivateChats,
	BotCommandScopeAllGroupChats,
	LinkPreviewOptions,
	MenuButtonCommands,
)
from telegram.constants import ParseMode
from telegram.ext import (
	Application,
	ChatMemberHandler,
	CommandHandler,
	MessageHandler,
	CallbackQueryHandler,
	filters,
	Defaults
)

from handlers import *
from handlers.telegram import check_transit_rights, error_handler
from config import *
from infra.http import close_http
from services.packaging import clear_work_root
from services.tag_service import install_tag_archive


LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
# 本地日志固定写 logs/bot.log（已 gitignore）；同时写 stderr → systemd journald
LOG_FILE = "logs/bot.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5
# 轮询订阅的 update 类型：命令 / 私聊文字、按钮回调、成员变动。
# Telegram 默认**不推送** `chat_member`（新成员加入、权限变化），
# 不显式订阅的话「新成员进中转频道发 /promote 提示」永远不会触发。
ALLOWED_UPDATES = ("message", "callback_query", "chat_member")
logger = logging.getLogger(__name__)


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


async def post_init(application: Application) -> None:
	"""启动时分别设置私聊与群聊命令菜单 + 检查中转频道权限。"""
	# 1. 私聊菜单（面向普通用户）
	private_commands = [
		BotCommand("start", "开始使用"),
		BotCommand("help", "查看命令"),
		BotCommand("sponsor", "众筹以及开源地址"),
		BotCommand("down", "下载分享指定小说"),
		BotCommand("furry", "申请收录兽人作者"),
		BotCommand("black", "作者本人申请下架"),
	]
	
	# 2. 群聊菜单（面向群内成员/管理，按需增减）
	group_commands = [
		BotCommand("help", "查看帮助"),
		BotCommand("down", "下载分享指定小说"),
		BotCommand("sponsor", "众筹以及开源地址"),
	]
	
	# noinspection PyUnresolvedReferences
	bot: Bot = application.bot
	# 清掉可能干扰的中英文语言覆盖
	await bot.delete_my_commands(language_code="zh")
	await bot.delete_my_commands(language_code="en")
	
	# 分别设置私聊和群聊的专属菜单，默认作用域兜底（可选，通常放公开命令）
	await bot.set_my_commands(private_commands)
	await bot.set_my_commands(private_commands, scope=BotCommandScopeAllPrivateChats())
	await bot.set_my_commands(group_commands, scope=BotCommandScopeAllGroupChats())
	# 私聊左下角菜单按钮保持为命令模式
	await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
	logger.info("已分别设置私聊与群聊命令菜单")
	
	# 原来的中转频道权限自检
	await check_transit_rights(application)


async def post_shutdown(application: Application) -> None:
	"""退出时关闭复用的 aiohttp 会话。"""
	await close_http()


def build_app() -> Application:
	"""装配 Application 与全部 handler；不联网、不启动轮询（方便装配测试）。"""
	defaults = Defaults(
		# parse_mode=ParseMode.HTML,  # 全局默认使用 HTML 解析（可选）
		link_preview_options=LinkPreviewOptions(is_disabled=True),  # 全局默认关闭链接预览
	)
	# 构建应用（v20+ 的核心对象）
	# concurrent_updates：update 并行处理；用 config 里的有界值，不用 True（True = 256 路）
	# post_shutdown：退出时关掉复用的 aiohttp 会话（v20+ 只能通过 builder 传，不是 setter）
	# post_init：启动时设置命令菜单 + 自检中转频道权限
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
	# /check：查 Bot 在中转频道的权限，谁都能发（不在 /help 的公开段展示）
	app.add_handler(CommandHandler("check", check_cmd))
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
	# /promote：中转频道成员私聊申请管理权限（进频道只发提示，不再自动授权）
	app.add_handler(CommandHandler("promote", promote_cmd))
	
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
	
	# 中转频道：新成员加入后只在频道里发「私聊 /promote」提示（授权要自己申请）
	app.add_handler(ChatMemberHandler(on_member_joined, ChatMemberHandler.CHAT_MEMBER))
	
	app.add_handler(CallbackQueryHandler(button_callback))
	app.add_error_handler(error_handler)
	return app


def main() -> None:
	setup_logging()
	if errors:= config_errors():
		raise SystemExit("配置有误，请检查 .env：\n- " + "\n- ".join(errors))
	clear_work_root()
	# 标签接线：未识别写法 → data/unknown_tags.json（模型构造时自动留档）；
	# 同时清掉词表已经认识的旧写法，补完 aliases 后无需人工销账
	install_tag_archive()
	
	app = build_app()
	logger.info("Bot 启动中……")
	print("Bot 启动中……")
	# 便于确认跑的是哪份配置：Telegram 默认不推送 chat_member，缺了新成员提示就一定不生效
	logger.info("轮询订阅 update 类型：%s", ", ".join(ALLOWED_UPDATES))
	app.run_polling(
		drop_pending_updates=False,
		allowed_updates=ALLOWED_UPDATES,
	)


if __name__ == "__main__":
	main()
	