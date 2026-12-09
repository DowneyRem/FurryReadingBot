"""handlers.admin + handlers.telegram.admin：入群提示与 `/promote` 手动授权。

产品语义：

	left → member（新成员加入）              → 只在频道里发「私聊 /promote」提示，不授权
	member / administrator / restricted 互转 → 管理员的手动调整，不插手
	私聊 /promote                            → 必须是中转频道成员，授予除
	                                           「添加新管理员」外的全部权限
	非私聊 / 不在频道 / 已是管理员 / 失败      → 私聊回执说明原因，不授权

运行（在项目根目录）:
	python -m pytest test/test_admin.py -q
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
from types import SimpleNamespace

from telegram import Bot, BotCommandScopeChat
from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter

from handlers.telegram.admin import admin_rights, promote_to_transit_admin


# handlers/__init__ 导出的是函数，patch 模块属性时要显式取模块
admin_module = importlib.import_module("handlers.admin")
commands_module = importlib.import_module("handlers.telegram.commands")

TRANSIT_ID = -1001234567890


def run(coro):
	return asyncio.run(coro)


class FakeBot:
	"""记录授权请求；`get_chat*` 返回可配置的假数据。"""

	def __init__(
			self,
			*,
			error: Exception | None = None,
			chat_type: str = "channel",
			status: str = "member",
			is_member: bool = True,
			username: str = "TransitBot",
			admins: tuple[int, ...] = (1,),
			admin_error: Exception | None = None,
			dm_error: Exception | None = None,
			statuses: dict[int, str] | None = None) -> None:
		self.calls: list[dict] = []
		self.error = error
		self.chat_type = chat_type
		self.status = status
		self.is_member = is_member
		self.username = username
		self.admins = admins
		self.admin_error = admin_error
		self.statuses = statuses or {}
		self.id = 999  # Bot 自己的 ID：写名册时要排除
		self.messages: list[dict] = []
		self.dm_error = dm_error
		self.chat_queries: list = []
		self.member_queries: list[tuple] = []
		self.admin_queries: list = []
		self.command_sets: list[dict] = []
		self.command_deletes: list[dict] = []

	async def set_my_commands(self, commands, **kwargs) -> bool:
		self.command_sets.append({"commands": tuple(commands), **kwargs})
		return True

	async def delete_my_commands(self, **kwargs) -> bool:
		self.command_deletes.append(kwargs)
		return True

	async def send_message(self, **kwargs) -> None:
		if self.dm_error is not None:
			raise self.dm_error
		self.messages.append(kwargs)

	async def promote_chat_member(self, **kwargs) -> bool:
		if self.error is not None:
			raise self.error
		self.calls.append(kwargs)
		return True

	async def get_chat(self, chat_id):
		self.chat_queries.append(chat_id)
		return SimpleNamespace(id=TRANSIT_ID, type=self.chat_type)

	async def get_chat_member(self, chat_id, user_id):
		self.member_queries.append((chat_id, user_id))
		return SimpleNamespace(
			status=self.statuses.get(user_id, self.status),
			is_member=self.is_member,
			user=SimpleNamespace(id=user_id),
		)

	async def get_chat_administrators(self, chat_id):
		self.admin_queries.append(chat_id)
		if self.admin_error is not None:
			raise self.admin_error
		return [
			SimpleNamespace(user=SimpleNamespace(id=user_id))
			for user_id in self.admins
		]


class FakeContext:
	def __init__(self, bot, args=()) -> None:
		self.bot = bot
		self.args = list(args)


class FakeMessage:
	def __init__(self) -> None:
		self.replies: list[str] = []

	async def reply_text(self, text: str, **kwargs) -> None:
		self.replies.append(text)


class FakeStore:
	"""内存版成员名册：记录写入 / 删除，`user_ids` 给 /promote 遍历。"""

	def __init__(self) -> None:
		self.members: dict[str, str] = {}
		self.usernames: dict[str, str] = {}
		self.removed: list[str] = []

	def remember(self, user_id, name="", username="") -> None:
		key = str(user_id)
		self.members[key] = name or self.members.get(key, "")
		value = str(username or "").lstrip("@").lower()
		if value:
			self.usernames[key] = value

	def remember_users(self, users) -> int:
		added = 0
		for user in users:
			key = str(getattr(user, "id", ""))
			if not key.isdigit():
				continue
			if key not in self.members:
				added += 1
			name = " ".join(filter(None, (
				str(getattr(user, "first_name", "") or ""),
				str(getattr(user, "last_name", "") or ""),
			))).strip()
			self.remember(key, name, getattr(user, "username", ""))
		return added

	def forget(self, user_id) -> bool:
		self.removed.append(str(user_id))
		return self.members.pop(str(user_id), None) is not None

	def find_user_id(self, username) -> str | None:
		key = str(username or "").lstrip("@").lower()
		if not key:
			return None
		for user_id, value in self.usernames.items():
			if value == key:
				return user_id
		return None

	def user_ids(self) -> list[str]:
		return sorted(self.members)


def patch(monkeypatch, *, channel: str = str(TRANSIT_ID)) -> dict:
	"""固定频道配置与旁路副作用（名册 / 缓存 / 回执），返回调用记录。"""
	monkeypatch.setattr(admin_module, "TRANSIT_CHANNEL", channel)
	monkeypatch.setattr(admin_module, "PROMOTE_INTERVAL_SECONDS", 0)
	commands_module.clear_command_menu_cache()
	seen: dict = {"cache": [], "receipts": [], "store": FakeStore()}
	monkeypatch.setattr(
		admin_module, "get_transit_members", lambda: seen["store"])
	monkeypatch.setattr(
		admin_module, "clear_membership_cache",
		lambda user_id=None: seen["cache"].append(user_id))

	async def fake_send(context, text, **kwargs) -> bool:
		seen["receipts"].append((text, kwargs.get("parse_mode")))
		return True

	monkeypatch.setattr(admin_module, "send_transit_message", fake_send)
	return seen


def make_update(
		*,
		before: str = "left",
		after: str = "member",
		chat_id: int = TRANSIT_ID,
		chat_type: str = "channel",
		username: str | None = "transit",
		user_id: int = 42,
		is_bot: bool = False,
		is_member: bool = True) -> SimpleNamespace:
	"""构造一条 `chat_member` 更新（只用 handler 会碰到的字段）。"""
	user = SimpleNamespace(id=user_id, first_name="新", last_name="管理", is_bot=is_bot)
	change = SimpleNamespace(
		chat=SimpleNamespace(id=chat_id, type=chat_type, username=username),
		old_chat_member=SimpleNamespace(status=before, user=user),
		new_chat_member=SimpleNamespace(
			status=after, user=user, is_member=is_member),
	)
	return SimpleNamespace(chat_member=change)


def make_promote_update(
		*,
		chat_type: str = "private",
		user_id: int = 42,
		with_message: bool = True,
		with_user: bool = True) -> SimpleNamespace:
	"""构造一条私聊 `/promote` 更新。"""
	user = (
		SimpleNamespace(id=user_id, first_name="新", last_name="管理")
		if with_user else None)
	return SimpleNamespace(
		effective_chat=SimpleNamespace(id=user_id, type=chat_type),
		effective_user=user,
		effective_message=FakeMessage() if with_message else None,
	)


def test_channel_rights_are_review_minimal() -> None:
	"""频道：只授审核需要的 4 项，其余（含「添加新管理员」）全部 False。"""
	rights = admin_rights("channel")

	assert {name for name, allowed in rights.items() if allowed} == {
		"can_manage_chat", "can_delete_messages",
		"can_post_messages", "can_edit_messages"}
	assert {name for name, allowed in rights.items() if not allowed} == {
		"can_promote_members", "can_restrict_members", "is_anonymous"}


def test_admin_rights_follow_chat_type() -> None:
	"""频道专属 / 群组专属的参数不能混着传。"""
	channel = admin_rights("channel")
	group = admin_rights("supergroup")

	assert set(channel) == {
		"can_manage_chat", "can_delete_messages",
		"can_post_messages", "can_edit_messages",
		"can_promote_members", "can_restrict_members", "is_anonymous"}
	assert set(group) == {
		"can_manage_chat", "can_delete_messages", "can_pin_messages",
		"can_promote_members", "can_restrict_members", "is_anonymous"}
	assert "can_pin_messages" not in channel
	assert "can_post_messages" not in group
	assert group["can_pin_messages"] is True
	assert group["can_promote_members"] is False
	# 必须显式传 False：广播频道 promotion 缺省会被 Bot API 补成 True
	assert channel["can_restrict_members"] is False
	assert group["can_restrict_members"] is False


def test_admin_rights_match_ptb_signature() -> None:
	"""权限名必须与 PTB 的 `promote_chat_member` 参数对得上（拼错会被忽略）。"""
	parameters = inspect.signature(Bot.promote_chat_member).parameters

	for chat_type in ("channel", "supergroup"):
		unknown = set(admin_rights(chat_type)) - set(parameters)
		assert unknown == set()


def test_ptb_builds_the_admin_add_request(monkeypatch) -> None:
	"""真走一遍 PTB 的 `promote_chat_member`（拦掉 HTTP）：参数名 / 类型都得被接受。"""
	captured: dict = {}

	async def fake_do_post(self, endpoint: str, data: dict, **kwargs):
		captured["endpoint"] = endpoint
		captured["data"] = data
		return True

	monkeypatch.setattr(Bot, "_do_post", fake_do_post)
	bot = Bot("123456:AAFakeTokenForWiringTest")

	ok = run(promote_to_transit_admin(
		bot, TRANSIT_ID, 42, chat_type="channel"))

	assert ok is True
	assert captured["endpoint"] == "promoteChatMember"
	data = captured["data"]
	assert data["chat_id"] == TRANSIT_ID
	assert data["user_id"] == 42
	assert data["can_promote_members"] is False
	# 广播频道：缺省 can_restrict_members 会被 Bot API 自动补成 True，必须显式传 False
	assert data["can_restrict_members"] is False
	# 只发审核需要的 4 项 + 两个 False；不认识的参数一个都不传
	assert {name for name, value in data.items() if value is True} == {
		"can_manage_chat", "can_delete_messages",
		"can_post_messages", "can_edit_messages"}
	assert "can_send_welcome_messages" not in data
	assert "can_pin_messages" not in data


def test_admin_add_accepts_username_chat_id() -> None:
	"""`TRANSIT_CHANNEL` 写 `@channel` 时也能调用。"""
	bot = FakeBot()

	ok = run(promote_to_transit_admin(
		bot, "@transit", "42", chat_type="channel"))

	assert ok is True
	assert bot.calls[0]["chat_id"] == "@transit"
	assert bot.calls[0]["user_id"] == 42


def test_admin_add_unsupported_chat_type_only_logs() -> None:
	"""适配层自己挡住普通群组，不往 Telegram 发请求。"""
	bot = FakeBot()

	ok = run(promote_to_transit_admin(bot, TRANSIT_ID, 42, chat_type="group"))

	assert ok is False
	assert bot.calls == []


def test_admin_add_retries_after_flood_wait() -> None:
	"""撞限流（RetryAfter）等一轮再试一次，成功即返回。"""
	class FlakyBot(FakeBot):
		def __init__(self) -> None:
			super().__init__()
			self.attempts = 0

		async def promote_chat_member(self, **kwargs) -> bool:
			self.attempts += 1
			if self.attempts == 1:
				raise RetryAfter(0)
			return await super().promote_chat_member(**kwargs)

	bot = FlakyBot()

	ok = run(promote_to_transit_admin(bot, TRANSIT_ID, 42, chat_type="channel"))

	assert ok is True
	assert bot.attempts == 2
	assert len(bot.calls) == 1


def test_admin_add_gives_up_after_repeated_flood() -> None:
	"""连续限流：重试一次仍失败就放弃，返回 False 不抛异常。"""
	class BusyBot:
		def __init__(self) -> None:
			self.attempts = 0

		async def promote_chat_member(self, **kwargs) -> bool:
			self.attempts += 1
			raise RetryAfter(0)

	bot = BusyBot()

	ok = run(promote_to_transit_admin(bot, TRANSIT_ID, 42, chat_type="channel"))

	assert ok is False
	assert bot.attempts == 2



def test_new_member_gets_promote_hint(monkeypatch) -> None:
	"""新成员进频道：只发深链提示，不授权。"""
	seen = patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(make_update(), FakeContext(bot)))

	assert bot.calls == []  # 自动授权已取消
	assert seen["cache"] == []
	assert seen["store"].members == {"42": "新 管理"}  # 记进名册，/promote 才有对象
	assert seen["receipts"] == [(
		"#中转频道新成员\n"
		"想获得本频道管理权限：点下面的链接直接申请\n"
		"👉 https://t.me/TransitBot?start=promote",
		None,
	)]


def test_hint_goes_to_transit_channel(monkeypatch) -> None:
	"""提示发中转频道（不是测试频道），并关掉链接预览。"""
	transit_module = importlib.import_module("handlers.telegram.transit")
	monkeypatch.setattr(admin_module, "TRANSIT_CHANNEL", str(TRANSIT_ID))
	monkeypatch.setattr(transit_module, "TRANSIT_CHANNEL", str(TRANSIT_ID))
	# 不落真实 data/transit_members.json
	monkeypatch.setattr(admin_module, "get_transit_members", lambda: FakeStore())

	sent: list[dict] = []

	class RecordingBot(FakeBot):
		async def send_message(self, **kwargs) -> None:
			sent.append(kwargs)

	run(admin_module.on_member_joined(make_update(), FakeContext(RecordingBot())))

	assert len(sent) == 1
	assert sent[0]["chat_id"] == str(TRANSIT_ID)
	assert sent[0]["text"].startswith("#中转频道新成员\n")
	assert "?start=promote" in sent[0]["text"]
	assert sent[0]["parse_mode"] is None
	assert sent[0]["disable_web_page_preview"] is True


def test_hint_without_username_still_has_command() -> None:
	"""拿不到 Bot username 时只写命令，不出现空链接。"""
	text = admin_module.join_hint_text("")

	assert "私聊 Bot 发送 /promote" in text
	assert "https://t.me/" not in text


def test_unbanned_member_gets_hint(monkeypatch) -> None:
	"""被踢后再拉回来（kicked → member）等同于重新加入，照常发提示。"""
	seen = patch(monkeypatch)

	run(admin_module.on_member_joined(
		make_update(before="kicked", after="member"), FakeContext(FakeBot())))

	assert len(seen["receipts"]) == 1
	assert "?start=promote" in seen["receipts"][0][0]


def test_manual_admin_add_is_recorded(monkeypatch) -> None:
	"""别人手动把成员设成管理员：不发提示、不授权，但记进名册并设置专属菜单。

	记下来是为了以后被降权成普通成员时，`/promote` 还能覆盖到他。
	"""
	seen = patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(
		make_update(before="member", after="administrator"), FakeContext(bot)))

	assert bot.calls == []
	assert seen["cache"] == [42]
	assert seen["receipts"] == []
	assert seen["store"].members == {"42": "新 管理"}
	assert bot.command_sets == [{
		"commands": commands_module.ADMIN_PRIVATE_COMMANDS,
		"scope": BotCommandScopeChat(chat_id=42),
	}]


def test_admin_removal_is_not_undone(monkeypatch) -> None:
	"""撤销管理员是管理员的明确决定，不能被自动加回来；名册里也保留。"""
	seen = patch(monkeypatch)
	bot = FakeBot()
	seen["store"].members["42"] = "新 管理"

	run(admin_module.on_member_joined(
		make_update(before="administrator", after="member"), FakeContext(bot)))

	assert bot.calls == []
	assert seen["receipts"] == []
	# 不删名册：下次 /promote 要能重新覆盖到他
	assert seen["store"].members == {"42": "新 管理"}
	assert seen["store"].removed == []


def test_bot_member_gets_no_hint(monkeypatch) -> None:
	"""机器人成员不发提示：它也不会私聊发 /promote。"""
	seen = patch(monkeypatch)

	run(admin_module.on_member_joined(
		make_update(is_bot=True), FakeContext(FakeBot())))

	assert seen["receipts"] == []


def test_basic_group_member_gets_no_hint(monkeypatch) -> None:
	"""普通群组加不了管理员，发提示只会误导对方。"""
	seen = patch(monkeypatch)

	run(admin_module.on_member_joined(
		make_update(chat_type="group"), FakeContext(FakeBot())))

	assert seen["receipts"] == []


def test_hint_ignores_other_chats(monkeypatch) -> None:
	seen = patch(monkeypatch)

	run(admin_module.on_member_joined(
		make_update(chat_id=-100999, username="other"), FakeContext(FakeBot())))

	assert seen["receipts"] == []


def test_username_channel_join_gets_hint(monkeypatch) -> None:
	"""`TRANSIT_CHANNEL` 写 `@Transit` 时按 username 匹配。"""
	seen = patch(monkeypatch, channel="@Transit")

	run(admin_module.on_member_joined(
		make_update(username="transit"), FakeContext(FakeBot())))

	assert len(seen["receipts"]) == 1


def test_restricted_non_member_gets_no_hint(monkeypatch) -> None:
	"""`restricted` + `is_member=False`：人被限制但还不在群里，不算加入。"""
	seen = patch(monkeypatch)

	run(admin_module.on_member_joined(
		make_update(after="restricted", is_member=False), FakeContext(FakeBot())))

	assert seen["receipts"] == []


def test_restricted_member_gets_hint(monkeypatch) -> None:
	"""`restricted` + `is_member=True`：人在群里，照常发提示。"""
	seen = patch(monkeypatch)

	run(admin_module.on_member_joined(
		make_update(after="restricted", is_member=True), FakeContext(FakeBot())))

	assert len(seen["receipts"]) == 1


def test_departing_member_is_forgotten(monkeypatch) -> None:
	"""退群（member → left）：从名册里删掉，`/promote` 不再尝试授权。"""
	seen = patch(monkeypatch)
	seen["store"].members["42"] = "新 管理"

	run(admin_module.on_member_joined(
		make_update(before="member", after="left"), FakeContext(FakeBot())))

	assert seen["store"].removed == ["42"]
	assert seen["receipts"] == []


def test_kicked_member_is_forgotten(monkeypatch) -> None:
	"""被踢（member → kicked）：同样从名册里删掉。"""
	seen = patch(monkeypatch)
	seen["store"].members["42"] = "新 管理"

	run(admin_module.on_member_joined(
		make_update(before="member", after="kicked"), FakeContext(FakeBot())))

	assert seen["store"].removed == ["42"]
	assert seen["receipts"] == []




def seed(seen, *user_ids: int) -> None:
	"""往假名册里塞成员。"""
	for user_id in user_ids:
		seen["store"].members[str(user_id)] = f"用户{user_id}"


def test_promote_promotes_all_members_without_rights(monkeypatch) -> None:
	"""名册里所有非管理员都授权（发起人优先）；已是管理员的跳过、不发提示。"""
	seen = patch(monkeypatch)
	seed(seen, 42, 43, 44)
	bot = FakeBot(status="member", admins=(1, 42))
	update = make_promote_update(user_id=44)

	run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert bot.admin_queries == [str(TRANSIT_ID)]
	# 发起人（44）排在最前，其余按 ID 顺序
	assert [call["user_id"] for call in bot.calls] == [44, 43]
	call = bot.calls[0]
	assert call["chat_id"] == TRANSIT_ID
	assert call["can_promote_members"] is False
	assert call["can_restrict_members"] is False  # 频道必须显式 False，否则被补 True
	assert call["is_anonymous"] is False
	assert call["can_post_messages"] is True  # 频道专属权限
	assert "can_pin_messages" not in call  # 群组专属权限不传给频道
	assert "can_send_welcome_messages" not in call
	assert seen["cache"] == ["44", "43"]  # 授权成功立刻作废成员缓存
	# 只私聊通知「本次真的拿到权限」的其他人；发起人自己只看汇总
	assert bot.messages == [{
		"chat_id": 43,
		"text": "✅ 你已获得中转频道管理权限（由 新 管理 通过 /promote 授予）",
	}]
	# 管理员（1、42）也写进名册，以后被降权仍能覆盖
	assert set(seen["store"].members) == {"1", "42", "43", "44"}
	replies = update.effective_message.replies
	assert replies[0] == admin_module.PROMOTE_START.format(total=2)
	assert replies[-1] == admin_module.PROMOTE_SUMMARY.format(
		total=4, ok=2, fail=0, skipped=2, notified=1)
	assert seen["receipts"] == [(
		"#中转频道批量授权\n"
		'发起人：<a href="tg://user?id=44">新 管理</a>\n'
		"成功 2 人",
		ParseMode.HTML,
	)]


def test_promote_records_caller_first(monkeypatch) -> None:
	"""发起人不在名册里（Bot 上线前入群）：先补进名册，并且第一个授权。"""
	seen = patch(monkeypatch)
	bot = FakeBot(status="member", admins=(1,))
	update = make_promote_update(user_id=42)

	run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert seen["store"].members == {"1": "", "42": "新 管理"}
	assert [call["user_id"] for call in bot.calls] == [42]
	assert seen["cache"] == ["42"]
	assert bot.messages == []  # 发起人只看汇总，不重复私聊
	assert update.effective_message.replies[-1] == (
		admin_module.PROMOTE_SUMMARY.format(
			total=2, ok=1, fail=0, skipped=1, notified=0))


def test_supergroup_member_gets_group_rights(monkeypatch) -> None:
	"""中转频道是超级群组时传群组专属权限。"""
	seen = patch(monkeypatch)
	seed(seen, 42)
	bot = FakeBot(chat_type="supergroup", admins=(1,))

	run(admin_module.promote_cmd(make_promote_update(), FakeContext(bot)))

	call = bot.calls[0]
	assert call["can_pin_messages"] is True
	assert call["can_restrict_members"] is False
	assert "can_post_messages" not in call
	assert "can_manage_topics" not in call


def test_promote_skips_when_everyone_is_admin(monkeypatch) -> None:
	"""名册里的人全是管理员：什么都不做，只回一句提示。"""
	seen = patch(monkeypatch)
	seed(seen, 42)
	bot = FakeBot(admins=(1, 42))
	update = make_promote_update(user_id=42)

	run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert bot.calls == []
	assert update.effective_message.replies == [admin_module.NO_TARGETS]
	assert seen["receipts"] == []


def test_promote_aborts_when_admin_list_unavailable(monkeypatch) -> None:
	"""管理员列表查不到时必须中止：否则会拿 can_promote_members=False 去改现有管理员。"""
	seen = patch(monkeypatch)
	seed(seen, 42)
	bot = FakeBot(admin_error=RuntimeError("Bad Request: not enough rights"))
	update = make_promote_update(user_id=42)

	run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert bot.calls == []
	assert update.effective_message.replies == [admin_module.ADMIN_QUERY_FAILED]
	assert seen["receipts"] == []



def test_promote_counts_failures(monkeypatch) -> None:
	"""Telegram 报错（Bot 权限不够）：逐人记失败，汇总里体现出来。"""
	seen = patch(monkeypatch)
	seed(seen, 42, 43)
	bot = FakeBot(error=RuntimeError("Bad Request: not enough rights"))
	update = make_promote_update(user_id=43)

	run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert seen["cache"] == []
	assert update.effective_message.replies[-1] == (
		admin_module.PROMOTE_SUMMARY.format(
			total=3, ok=0, fail=2, skipped=1, notified=0))
	assert seen["receipts"][-1][0].endswith("成功 0 人，失败 2 人")
	assert bot.messages == []


def test_admin_can_trigger_batch(monkeypatch) -> None:
	"""管理员也能触发；自己不在授权目标里（管理员列表里现查现排）。"""
	seen = patch(monkeypatch)
	seed(seen, 42, 43)
	bot = FakeBot(status="administrator", admins=(1, 42))
	update = make_promote_update(user_id=42)

	run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert [call["user_id"] for call in bot.calls] == [43]
	assert bot.messages == [{
		"chat_id": 43,
		"text": "✅ 你已获得中转频道管理权限（由 新 管理 通过 /promote 授予）",
	}]
	assert update.effective_message.replies[-1] == (
		admin_module.PROMOTE_SUMMARY.format(
			total=3, ok=1, fail=0, skipped=2, notified=1))


def test_promote_dm_failure_does_not_break_batch(monkeypatch) -> None:
	"""有人没启动过 Bot / 拉黑了 Bot：私聊失败只影响通知计数，不影响授权。"""
	seen = patch(monkeypatch)
	seed(seen, 42, 43)
	bot = FakeBot(admins=(1,), dm_error=RuntimeError("Forbidden: bot was blocked"))
	update = make_promote_update(user_id=44)

	run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert [call["user_id"] for call in bot.calls] == [44, 42, 43]
	assert seen["cache"] == ["44", "42", "43"]
	assert update.effective_message.replies[-1] == (
		admin_module.PROMOTE_SUMMARY.format(
			total=4, ok=3, fail=0, skipped=1, notified=0))


def test_promote_requires_private_chat(monkeypatch) -> None:
	"""群组 / 频道里发 /promote 没有「发起人」，直接拒绝。"""
	seen = patch(monkeypatch)
	bot = FakeBot()
	update = make_promote_update(chat_type="supergroup")

	run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert bot.member_queries == []
	assert bot.calls == []
	assert update.effective_message.replies == [admin_module.PRIVATE_ONLY]
	assert seen["receipts"] == []


def test_promote_without_transit_channel(monkeypatch) -> None:
	patch(monkeypatch, channel="")
	bot = FakeBot()
	update = make_promote_update()

	run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert bot.member_queries == []
	assert update.effective_message.replies == [admin_module.NO_TRANSIT]


def test_promote_rejects_non_member(monkeypatch) -> None:
	"""不在频道里（left）：不发授权，也不去拉管理员列表。"""
	seen = patch(monkeypatch)
	bot = FakeBot(status="left")
	update = make_promote_update()

	run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert bot.admin_queries == []
	assert bot.calls == []
	assert update.effective_message.replies == [admin_module.NOT_IN_TRANSIT]
	assert seen["receipts"] == []


def test_promote_rejects_restricted_non_member(monkeypatch) -> None:
	"""`restricted` + `is_member=False`：人不在群里，不给权限。"""
	patch(monkeypatch)
	bot = FakeBot(status="restricted", is_member=False)
	update = make_promote_update()

	run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert bot.calls == []
	assert update.effective_message.replies == [admin_module.NOT_IN_TRANSIT]


def test_promote_member_status_query_failure(monkeypatch) -> None:
	"""查不到成员状态（频道 ID 错 / Bot 被踢）：只提示，不授权。"""
	patch(monkeypatch)

	class BrokenBot(FakeBot):
		async def get_chat_member(self, chat_id, user_id):
			raise RuntimeError("Bad Request: chat not found")

	update = make_promote_update()

	run(admin_module.promote_cmd(update, FakeContext(BrokenBot())))

	assert update.effective_message.replies == [admin_module.NOT_MEMBER]


def test_promote_without_message_or_user_does_nothing() -> None:
	"""没有消息 / 没有用户（频道里的匿名命令等）：静默返回。"""
	bot = FakeBot()

	for update in (
			make_promote_update(with_message=False),
			make_promote_update(with_user=False)):
		run(admin_module.promote_cmd(update, FakeContext(bot)))

	assert bot.calls == []



def test_promote_target_by_uid(monkeypatch) -> None:
	"""`/promote 42`：只给指定用户授权，名册里其他人不动。"""
	seen = patch(monkeypatch)
	seed(seen, 42, 43)
	bot = FakeBot(admins=(1,))
	update = make_promote_update(user_id=99)

	run(admin_module.promote_cmd(update, FakeContext(bot, ["42"])))

	assert bot.admin_queries == []  # 单人授权不需要拉管理员列表
	assert [call["user_id"] for call in bot.calls] == [42]
	assert seen["cache"] == ["42"]
	assert update.effective_message.replies == [
		admin_module.TARGET_DONE.format(name="42")]
	assert seen["receipts"] == [(
		"#中转频道手动授权\n"
		'发起人：<a href="tg://user?id=99">新 管理</a>\n'
		"对象：42\n"
		"✅ 已授予管理权限",
		ParseMode.HTML,
	)]
	assert bot.messages == [{
		"chat_id": 42,
		"text": "✅ 你已获得中转频道管理权限（由 新 管理 通过 /promote 授予）",
	}]


def test_promote_target_by_username(monkeypatch) -> None:
	"""`/promote @Foo`：用户名从名册反查，大小写 / @ 都不敏感。"""
	seen = patch(monkeypatch)
	seed(seen, 42)
	seen["store"].usernames["42"] = "foo"
	bot = FakeBot(admins=(1,))
	update = make_promote_update(user_id=99)

	run(admin_module.promote_cmd(update, FakeContext(bot, ["@Foo"])))

	assert [call["user_id"] for call in bot.calls] == [42]
	assert update.effective_message.replies[-1] == (
		admin_module.TARGET_DONE.format(name="42"))


def test_promote_target_username_not_found(monkeypatch) -> None:
	seen = patch(monkeypatch)
	bot = FakeBot(admins=(1,))
	update = make_promote_update(user_id=99)

	run(admin_module.promote_cmd(update, FakeContext(bot, ["@ghost"])))

	assert bot.calls == []
	assert update.effective_message.replies == [admin_module.TARGET_NOT_FOUND]
	assert seen["receipts"] == []


def test_promote_target_rejects_already_admin(monkeypatch) -> None:
	seen = patch(monkeypatch)
	bot = FakeBot(status="administrator", admins=(1,))
	update = make_promote_update(user_id=99)

	run(admin_module.promote_cmd(update, FakeContext(bot, ["42"])))

	assert bot.calls == []
	assert update.effective_message.replies == [
		admin_module.TARGET_ALREADY.format(name="42")]
	assert seen["receipts"] == []


def test_promote_target_rejects_non_member(monkeypatch) -> None:
	seen = patch(monkeypatch)
	bot = FakeBot(statuses={42: "left"})  # 发起人仍是 member，只有目标不在频道
	update = make_promote_update(user_id=99)

	run(admin_module.promote_cmd(update, FakeContext(bot, ["42"])))

	assert bot.calls == []
	assert update.effective_message.replies == [admin_module.TARGET_NOT_MEMBER]
	assert seen["receipts"] == []


def test_promote_target_failure_sends_receipt(monkeypatch) -> None:
	seen = patch(monkeypatch)
	bot = FakeBot(error=RuntimeError("Bad Request: not enough rights"), admins=(1,))
	update = make_promote_update(user_id=99)

	run(admin_module.promote_cmd(update, FakeContext(bot, ["42"])))

	assert update.effective_message.replies == [
		admin_module.TARGET_FAILED.format(name="42")]
	assert seen["receipts"][0][0].endswith("❌ 授权失败")
	assert bot.messages == []


def test_promote_target_skips_dm_for_self(monkeypatch) -> None:
	"""指定自己（发起人 == 目标）：不发重复私聊。"""
	seen = patch(monkeypatch)
	seed(seen, 42)
	bot = FakeBot(admins=(1,))
	update = make_promote_update(user_id=42)

	run(admin_module.promote_cmd(update, FakeContext(bot, ["42"])))

	assert [call["user_id"] for call in bot.calls] == [42]
	assert bot.messages == []
	assert update.effective_message.replies[-1] == (
		admin_module.TARGET_DONE.format(name="42"))


def test_promote_rejects_bad_argument(monkeypatch) -> None:
	"""`/promote @` 这种空用户名直接回用法。"""
	seen = patch(monkeypatch)
	bot = FakeBot()
	update = make_promote_update()

	run(admin_module.promote_cmd(update, FakeContext(bot, ["@"])))

	assert bot.calls == []
	assert update.effective_message.replies == [admin_module.PROMOTE_USAGE]
	assert seen["receipts"] == []


def test_promote_is_mutexed(monkeypatch) -> None:
	"""同一时间只允许一个 /promote：锁被占用时直接回 busy。"""
	seen = patch(monkeypatch)
	bot = FakeBot(admins=(1,))
	update = make_promote_update()

	run(admin_module._promote_lock.acquire())
	try:
		run(admin_module.promote_cmd(update, FakeContext(bot)))
	finally:
		admin_module._promote_lock.release()

	assert bot.calls == []
	assert update.effective_message.replies == [admin_module.PROMOTE_BUSY]
	assert seen["receipts"] == []



def test_notify_promoted_forbidden_is_quiet(caplog) -> None:
	"""对方没启动过 Bot：Forbidden 是预期情况，只记一行 INFO，不打 traceback。"""
	class BlockedBot:
		async def send_message(self, **kwargs):
			raise Forbidden("bot can't initiate conversation with a user")

	with caplog.at_level(logging.INFO, logger="handlers.admin"):
		ok = run(admin_module.notify_promoted(
			BlockedBot(), 42, SimpleNamespace(id=1, first_name="发起人")))

	assert ok is False
	record = caplog.records[-1]
	assert record.levelno == logging.INFO
	assert record.exc_info is None
	assert "42" in record.getMessage()
	assert "未启动 Bot" in record.getMessage()


def test_notify_promoted_unexpected_error_keeps_traceback(caplog) -> None:
	"""真正的异常（网络 / 代码问题）仍按 WARNING 记 traceback。"""
	class BrokenBot:
		async def send_message(self, **kwargs):
			raise RuntimeError("boom")

	with caplog.at_level(logging.WARNING, logger="handlers.admin"):
		ok = run(admin_module.notify_promoted(
			BrokenBot(), 42, SimpleNamespace(id=1, first_name="发起人")))

	assert ok is False
	record = caplog.records[-1]
	assert record.levelno == logging.WARNING
	assert record.exc_info is not None



def test_promote_deeplink_targets_caller_only(monkeypatch) -> None:
	"""入群提示深链：只给点链接的人授权，不触发批量。"""
	seen = patch(monkeypatch)
	bot = FakeBot(admins=(1,))
	update = make_promote_update(user_id=42)

	run(admin_module.promote_from_deeplink(update, FakeContext(bot)))

	assert bot.admin_queries == []  # 不拉管理员列表 = 没有走批量
	assert [call["user_id"] for call in bot.calls] == [42]
	assert seen["cache"] == ["42"]
	assert update.effective_message.replies[-1] == (
		admin_module.TARGET_DONE.format(name="42"))


def test_promote_deeplink_requires_private_chat(monkeypatch) -> None:
	"""深链只在私聊里有效。"""
	seen = patch(monkeypatch)
	bot = FakeBot()
	update = make_promote_update(chat_type="supergroup")

	run(admin_module.promote_from_deeplink(update, FakeContext(bot)))

	assert bot.calls == []
	assert update.effective_message.replies == [admin_module.PRIVATE_ONLY]
	assert seen["receipts"] == []


def test_start_routes_promote_deeplink(monkeypatch) -> None:
	"""/start promote 交给深链入口，而不是回欢迎语。"""
	start_module = importlib.import_module("handlers.start")
	called: list = []

	async def fake(update, context):
		called.append(update)

	monkeypatch.setattr(start_module, "promote_from_deeplink", fake)

	run(start_module.start(SimpleNamespace(), FakeContext(FakeBot(), ["promote"])))

	assert len(called) == 1

