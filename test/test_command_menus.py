"""handlers.telegram.commands：普通用户 / 群聊菜单配置与同步。

运行（在项目根目录）:
	.venv\\Scripts\\python.exe -m pytest test/test_command_menus.py -q
"""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace

from telegram import (
	BotCommandScopeAllGroupChats,
	BotCommandScopeAllPrivateChats,
	BotCommandScopeChat,
	MenuButtonCommands,
)
from telegram.error import BadRequest, Forbidden, RetryAfter


commands_module = importlib.import_module("handlers.telegram.commands")


def run(coro):
	return asyncio.run(coro)


class FakeBot:
	"""记录命令菜单请求。"""

	def __init__(
			self,
			bot_id: int = 999,
			admins: list | None = None,
			*,
			public_error: Exception | None = None,
			admin_error: Exception | None = None,
			set_errors: dict[int, Exception] | None = None,
			delete_errors: dict[int, Exception] | None = None) -> None:
		self.id = bot_id
		self.admins = list(admins or [])
		self.public_error = public_error
		self.admin_error = admin_error
		self.set_errors = dict(set_errors or {})
		self.delete_errors = dict(delete_errors or {})
		self.deleted_commands: list[dict] = []
		self.set_commands: list[dict] = []
		self.menu_buttons: list[dict] = []
		self.admin_queries: list = []

	async def get_chat_administrators(self, chat_id):
		self.admin_queries.append(chat_id)
		if self.admin_error is not None:
			raise self.admin_error
		return self.admins

	async def delete_my_commands(self, **kwargs) -> bool:
		scope = kwargs.get("scope")
		if isinstance(scope, BotCommandScopeChat):
			if scope.chat_id in self.delete_errors:
				raise self.delete_errors[scope.chat_id]
		elif self.public_error is not None:
			raise self.public_error
		self.deleted_commands.append(kwargs)
		return True

	async def set_my_commands(self, commands, **kwargs) -> bool:
		scope = kwargs.get("scope")
		if isinstance(scope, BotCommandScopeChat):
			if scope.chat_id in self.set_errors:
				raise self.set_errors[scope.chat_id]
		elif self.public_error is not None:
			raise self.public_error
		self.set_commands.append({"commands": tuple(commands), **kwargs})
		return True

	async def set_chat_menu_button(self, **kwargs) -> bool:
		if self.public_error is not None:
			raise self.public_error
		self.menu_buttons.append(kwargs)
		return True


def make_member(user_id: int, *, is_bot: bool = False) -> SimpleNamespace:
	return SimpleNamespace(user=SimpleNamespace(id=user_id, is_bot=is_bot))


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


def test_setup_bot_commands_sets_public_and_admin_menus(monkeypatch) -> None:
	commands_module.clear_command_menu_cache()
	monkeypatch.setattr(commands_module, "TRANSIT_CHANNEL", "-100123")
	bot = FakeBot(
		bot_id=999,
		admins=[
			make_member(999, is_bot=True),
			make_member(888, is_bot=True),
			make_member(101),
			make_member(102),
			make_member(101),
		],
	)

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
		{
			"commands": commands_module.ADMIN_PRIVATE_COMMANDS,
			"scope": BotCommandScopeChat(chat_id=101),
		},
		{
			"commands": commands_module.ADMIN_PRIVATE_COMMANDS,
			"scope": BotCommandScopeChat(chat_id=102),
		},
	]
	assert bot.admin_queries == ["-100123"]


def test_setup_bot_commands_survives_menu_failure() -> None:
	bot = FakeBot(public_error=RuntimeError("network error"))

	run(commands_module.setup_bot_commands(bot))

	assert bot.set_commands == []


EXPECTED_ADMIN_COMMANDS = (
	"start", "help", "sponsor", "down", "furry", "black",
	"review", "sync", "pack", "check",
	"furryadd", "furryremove", "blackadd", "blackremove", "promote",
)


def test_admin_menus_are_valid_and_extend_private() -> None:
	"""管理员菜单必须完整包含普通私聊命令（BotCommandScopeChat 是替换而非追加）。"""
	assert (
		commands_module.ADMIN_PRIVATE_COMMANDS
		== commands_module.PRIVATE_COMMANDS + commands_module.ADMIN_ONLY_COMMANDS
	)
	admin_names = [cmd.command for cmd in commands_module.ADMIN_PRIVATE_COMMANDS]
	assert len(admin_names) == len(set(admin_names))
	assert tuple(admin_names) == EXPECTED_ADMIN_COMMANDS
	assert len(admin_names) <= 100
	for cmd in commands_module.ADMIN_PRIVATE_COMMANDS:
		assert 1 <= len(cmd.command) <= 32
		assert cmd.command.replace("_", "").isalnum()
		assert cmd.command == cmd.command.lower()
		assert cmd.description.strip()


def test_set_and_clear_admin_commands_reject_invalid_ids() -> None:
	bot = FakeBot()

	for invalid in ("", "abc", -100123, 0, True, None):
		assert run(commands_module.set_admin_commands(bot, invalid)) is False
		assert run(commands_module.clear_admin_commands(bot, invalid)) is False

	assert bot.set_commands == []
	assert bot.deleted_commands == []


def test_set_and_clear_admin_commands_retry_after_flood_wait() -> None:
	class FlakyBot(FakeBot):
		def __init__(self) -> None:
			super().__init__()
			self.set_attempts = 0
			self.del_attempts = 0

		async def set_my_commands(self, commands, **kwargs) -> bool:
			self.set_attempts += 1
			if self.set_attempts == 1:
				raise RetryAfter(0)
			return await super().set_my_commands(commands, **kwargs)

		async def delete_my_commands(self, **kwargs) -> bool:
			self.del_attempts += 1
			if self.del_attempts == 1:
				raise RetryAfter(0)
			return await super().delete_my_commands(**kwargs)

	commands_module.clear_command_menu_cache()
	bot = FlakyBot()

	assert run(commands_module.set_admin_commands(bot, 42)) is True
	assert bot.set_attempts == 2
	assert len(bot.set_commands) == 1
	assert run(commands_module.clear_admin_commands(bot, 42)) is True
	assert bot.del_attempts == 2
	assert bot.deleted_commands == [{"scope": BotCommandScopeChat(chat_id=42)}]


def test_admin_commands_skip_unreachable_users() -> None:
	"""对方没私聊过 Bot / 已拉黑时只记日志，不影响调用方。"""
	bot = FakeBot(
		set_errors={42: BadRequest("Chat not found")},
		delete_errors={43: Forbidden("bot was blocked by the user")},
	)

	assert run(commands_module.set_admin_commands(bot, 42)) is False
	assert run(commands_module.clear_admin_commands(bot, 43)) is False
	assert bot.set_commands == []
	assert bot.deleted_commands == []


def test_sync_transit_admin_commands_skips_when_channel_missing(
		monkeypatch) -> None:
	commands_module.clear_command_menu_cache()
	monkeypatch.setattr(commands_module, "TRANSIT_CHANNEL", "")
	bot = FakeBot(admins=[make_member(101)])

	assert run(commands_module.sync_transit_admin_commands(bot)) == (0, 0)
	assert bot.admin_queries == []
	assert bot.set_commands == []


def test_sync_transit_admin_commands_survives_admin_query_failure(
		monkeypatch) -> None:
	commands_module.clear_command_menu_cache()
	monkeypatch.setattr(commands_module, "TRANSIT_CHANNEL", "-100123")
	bot = FakeBot(admin_error=RuntimeError("network error"))

	assert run(commands_module.sync_transit_admin_commands(bot)) == (0, 0)
	assert bot.set_commands == []


def test_sync_transit_admin_commands_continues_after_chat_not_found(
		monkeypatch) -> None:
	"""某个管理员没点过 Start（Chat not found）或已拉黑时，不影响其他管理员与启动。"""
	commands_module.clear_command_menu_cache()
	monkeypatch.setattr(commands_module, "TRANSIT_CHANNEL", "-100123")
	bot = FakeBot(
		admins=[make_member(101), make_member(102), make_member(103)],
		set_errors={
			101: BadRequest("Chat not found"),
			102: Forbidden("bot was blocked by the user"),
		},
	)

	assert run(commands_module.sync_transit_admin_commands(bot)) == (1, 3)
	assert bot.set_commands == [{
		"commands": commands_module.ADMIN_PRIVATE_COMMANDS,
		"scope": BotCommandScopeChat(chat_id=103),
	}]


def test_sync_user_commands_deduplicates_same_state() -> None:
	commands_module.clear_command_menu_cache()
	bot = FakeBot()

	assert run(commands_module.sync_user_commands(bot, 42, is_admin=True)) is True
	assert len(bot.set_commands) == 1
	# 同一身份重复同步：不再请求 Telegram
	assert run(commands_module.sync_user_commands(bot, 42, is_admin=True)) is True
	assert len(bot.set_commands) == 1

	assert run(commands_module.sync_user_commands(bot, 42, is_admin=False)) is True
	assert len(bot.set_commands) == 1
	assert len(bot.deleted_commands) == 1
	assert run(commands_module.sync_user_commands(bot, 42, is_admin=False)) is True
	assert len(bot.deleted_commands) == 1

	# force=True 强刷
	assert run(commands_module.sync_user_commands(
		bot, 42, is_admin=False, force=True)) is True
	assert len(bot.deleted_commands) == 2
