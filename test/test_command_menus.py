"""handlers.telegram.commands：普通用户 / 群聊菜单配置与同步。

运行（在项目根目录）:
	.venv\\Scripts\\python.exe -m pytest test/test_command_menus.py -q
"""

from __future__ import annotations

import asyncio
import importlib

from telegram import (
	BotCommandScopeAllGroupChats,
	BotCommandScopeAllPrivateChats,
	MenuButtonCommands,
)


commands_module = importlib.import_module("handlers.telegram.commands")


def run(coro):
	return asyncio.run(coro)


class FakeBot:
	"""记录命令菜单请求。"""

	def __init__(self, *, public_error: Exception | None = None) -> None:
		self.public_error = public_error
		self.deleted_commands: list[dict] = []
		self.set_commands: list[dict] = []
		self.menu_buttons: list[dict] = []

	async def delete_my_commands(self, **kwargs) -> bool:
		if self.public_error is not None:
			raise self.public_error
		self.deleted_commands.append(kwargs)
		return True

	async def set_my_commands(self, commands, **kwargs) -> bool:
		if self.public_error is not None:
			raise self.public_error
		self.set_commands.append({"commands": tuple(commands), **kwargs})
		return True

	async def set_chat_menu_button(self, **kwargs) -> bool:
		if self.public_error is not None:
			raise self.public_error
		self.menu_buttons.append(kwargs)
		return True


def test_public_menus_are_valid() -> None:
	"""公开命令必须符合 Telegram 的 BotCommand 限制。"""
	for commands in (
			commands_module.PRIVATE_COMMANDS,
			commands_module.GROUP_COMMANDS):
		names = [cmd.command for cmd in commands]
		assert len(names) == len(set(names))
		for cmd in commands:
			assert 1 <= len(cmd.command) <= 32
			assert cmd.command.replace("_", "").isalnum()
			assert cmd.command == cmd.command.lower()
			assert cmd.description.strip()


def test_setup_bot_commands_sets_public_menus() -> None:
	bot = FakeBot()

	run(commands_module.setup_bot_commands(bot))

	assert bot.deleted_commands == [
		{"language_code": "zh"},
		{"language_code": "en"},
	]
	assert bot.menu_buttons == [{"menu_button": MenuButtonCommands()}]
	assert bot.set_commands == [
		{"commands": commands_module.PRIVATE_COMMANDS},
		{
			"commands": commands_module.PRIVATE_COMMANDS,
			"scope": BotCommandScopeAllPrivateChats(),
		},
		{
			"commands": commands_module.GROUP_COMMANDS,
			"scope": BotCommandScopeAllGroupChats(),
		},
	]


def test_setup_bot_commands_survives_menu_failure() -> None:
	bot = FakeBot(public_error=RuntimeError("network error"))

	run(commands_module.setup_bot_commands(bot))

	assert bot.set_commands == []
