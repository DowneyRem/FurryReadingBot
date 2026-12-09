"""Bot 命令菜单配置：普通用户私聊 / 群聊菜单。

从 `bot.py` 抽出来，启动时由 `post_init` 调用一次：

	- 清掉可能干扰的中英文语言覆盖；
	- 设置默认、全员私聊、群聊三套菜单；
	- 私聊左下角菜单按钮保持为命令模式。
"""

from __future__ import annotations

import logging
from typing import Any

from telegram import (
	BotCommand,
	BotCommandScopeAllGroupChats,
	BotCommandScopeAllPrivateChats,
	MenuButtonCommands,
)


logger = logging.getLogger(__name__)

# 普通用户私聊菜单：与 bot.py 原来直接注册的公开命令保持一致
PRIVATE_COMMANDS: tuple[BotCommand, ...] = (
	BotCommand("start", "开始使用"),
	BotCommand("help", "查看命令"),
	BotCommand("sponsor", "众筹以及开源地址"),
	BotCommand("down", "下载分享指定小说"),
	BotCommand("furry", "申请收录兽人作者"),
	BotCommand("black", "作者本人申请下架"),
)

# 群聊菜单：群内不需要申请类命令，保留下载与帮助
GROUP_COMMANDS: tuple[BotCommand, ...] = (
	BotCommand("help", "查看帮助"),
	BotCommand("down", "下载分享指定小说"),
	BotCommand("sponsor", "众筹以及开源地址"),
)


async def setup_bot_commands(bot: Any) -> None:
	"""初始化默认 / 私聊 / 群聊菜单。"""
	if bot is None:
		return

	try:
		# 清掉可能干扰的中英文语言覆盖
		await bot.delete_my_commands(language_code="zh")
		await bot.delete_my_commands(language_code="en")
		# 默认作用域兜底 + 私聊 / 群聊分别覆盖
		await bot.set_my_commands(PRIVATE_COMMANDS)
		await bot.set_my_commands(
			PRIVATE_COMMANDS, scope=BotCommandScopeAllPrivateChats())
		await bot.set_my_commands(
			GROUP_COMMANDS, scope=BotCommandScopeAllGroupChats())
		# 私聊左下角菜单按钮保持为命令模式
		await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
	except Exception:
		# 菜单设置失败（Token 无效等）不该拦住启动，后面还有权限自检
		logger.warning("设置公开命令菜单失败", exc_info=True)
		return

	logger.info("已设置私聊与群聊命令菜单")
