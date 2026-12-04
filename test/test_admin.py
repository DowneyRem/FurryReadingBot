
"""handlers.admin + handlers.telegram.admin：中转频道新成员自动授权。

产品语义：

	left → member（新成员加入）            → 授予除「添加新管理员」外的全部权限
	member / administrator / restricted 互转 → 管理员的手动调整，不插手
	非中转频道 / 机器人成员 / 普通群组      → 跳过
	授权失败                               → 只记日志，不抛出

运行（在项目根目录）:
	python -m pytest test/test_admin.py -q
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
from types import SimpleNamespace

from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import RetryAfter

from handlers.telegram.admin import admin_rights, promote_to_transit_admin


# handlers/__init__ 导出的是函数，patch 模块属性时要显式取模块
admin_module = importlib.import_module("handlers.admin")

TRANSIT_ID = -1001234567890


def run(coro):
	return asyncio.run(coro)


class FakeBot:
	def __init__(self, *, error: Exception | None = None) -> None:
		self.calls: list[dict] = []
		self.error = error

	async def promote_chat_member(self, **kwargs) -> bool:
		if self.error is not None:
			raise self.error
		self.calls.append(kwargs)
		return True


class FakeContext:
	def __init__(self, bot: FakeBot) -> None:
		self.bot = bot


def patch(monkeypatch, *, channel: str = str(TRANSIT_ID)) -> dict:
	"""固定频道配置与旁路副作用（缓存清理、中转回执），返回调用记录。"""
	monkeypatch.setattr(admin_module, "TRANSIT_CHANNEL", channel)
	seen: dict[str, list] = {"cache": [], "receipts": []}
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
	"""构造一条 chat_member 更新（只用 handler 会碰到的字段）。"""
	user = SimpleNamespace(id=user_id, first_name="新", last_name="管理", is_bot=is_bot)
	change = SimpleNamespace(
		chat=SimpleNamespace(id=chat_id, type=chat_type, username=username),
		old_chat_member=SimpleNamespace(status=before, user=user),
		new_chat_member=SimpleNamespace(
			status=after, user=user, is_member=is_member),
	)
	return SimpleNamespace(chat_member=change)


def test_channel_admin_rights_exclude_only_new_admins() -> None:
	"""频道：除了「添加新管理员」和匿名，其余权限全开。"""
	rights = admin_rights("channel")

	assert {name for name, allowed in rights.items() if not allowed} == {
		"can_promote_members", "is_anonymous"}
	assert rights["can_manage_chat"] is True
	assert rights["can_delete_messages"] is True
	assert rights["can_restrict_members"] is True
	assert rights["can_invite_users"] is True
	assert rights["can_change_info"] is True


def test_admin_rights_follow_chat_type() -> None:
	"""频道专属 / 群组专属的参数不能混着传。"""
	channel = admin_rights("channel")
	group = admin_rights("supergroup")

	assert "can_post_messages" in channel
	assert "can_edit_messages" in channel
	assert "can_manage_direct_messages" in channel
	assert "can_pin_messages" not in channel
	assert "can_manage_topics" not in channel

	assert "can_pin_messages" in group
	assert "can_manage_topics" in group
	assert "can_manage_tags" in group
	assert "can_post_messages" not in group
	assert group["can_promote_members"] is False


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
	assert data["can_send_welcome_messages"] is True  # api_kwargs 透传
	assert "can_pin_messages" not in data


def test_admin_add_accepts_username_chat_id() -> None:
	"""`TRANSIT_CHANNEL` 写 `@channel` 时也能调用。"""
	bot = FakeBot()

	ok = run(promote_to_transit_admin(
		bot, "@transit", "42", chat_type="channel"))

	assert ok is True
	assert bot.calls[0]["chat_id"] == "@transit"
	assert bot.calls[0]["user_id"] == 42


def test_new_member_becomes_admin(monkeypatch) -> None:
	seen = patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(make_update(), FakeContext(bot)))

	assert len(bot.calls) == 1
	call = bot.calls[0]
	assert call["chat_id"] == TRANSIT_ID
	assert call["user_id"] == 42
	assert call["can_promote_members"] is False
	assert call["is_anonymous"] is False
	assert call["can_post_messages"] is True  # 频道专属权限
	assert "can_pin_messages" not in call  # 群组专属权限不传给频道
	assert call["api_kwargs"] == {"can_send_welcome_messages": True}
	assert seen["cache"] == [42]  # 立刻作废成员缓存，/review 不用等 60 秒
	assert seen["receipts"] == [(
		"#中转频道自动授权\n"
		'<a href="tg://user?id=42">新 管理</a> 已自动授权',
		ParseMode.HTML,
	)]


def test_admin_add_receipt_goes_to_transit_channel(monkeypatch) -> None:
	"""回执发中转频道（不是测试频道），并带 HTML 解析。"""
	transit_module = importlib.import_module("handlers.telegram.transit")
	monkeypatch.setattr(admin_module, "TRANSIT_CHANNEL", str(TRANSIT_ID))
	monkeypatch.setattr(transit_module, "TRANSIT_CHANNEL", str(TRANSIT_ID))
	monkeypatch.setattr(admin_module, "clear_membership_cache", lambda user_id=None: None)

	sent: list[dict] = []

	class RecordingBot:
		async def promote_chat_member(self, **kwargs) -> bool:
			return True

		async def send_message(self, **kwargs) -> None:
			sent.append(kwargs)

	run(admin_module.on_member_joined(make_update(), FakeContext(RecordingBot())))

	assert len(sent) == 1
	assert sent[0]["chat_id"] == str(TRANSIT_ID)
	assert sent[0]["parse_mode"] == ParseMode.HTML
	assert sent[0]["disable_web_page_preview"] is True
	assert sent[0]["text"].startswith("#中转频道自动授权\n")
	assert "已自动授权" in sent[0]["text"]


def test_admin_add_receipt_escapes_user_name() -> None:
	"""昵称里的 `&` / `<` / `>` 要转义，否则 HTML 解析会报错。"""
	user = SimpleNamespace(id=42, first_name="A&B", last_name="<C>")

	text = admin_module.joined_log_text(user)

	assert text == (
		"#中转频道自动授权\n"
		'<a href="tg://user?id=42">A&amp;B &lt;C&gt;</a> 已自动授权')


def test_admin_add_receipt_falls_back_to_user_id() -> None:
	"""没有名字时链接文字退回 ID，不出现空链接。"""
	text = admin_module.joined_log_text(SimpleNamespace(id=42, first_name="", last_name=""))

	assert '<a href="tg://user?id=42">42</a> 已自动授权' in text


def test_supergroup_member_gets_group_admin_rights(monkeypatch) -> None:
	patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(
		make_update(chat_type="supergroup"), FakeContext(bot)))

	call = bot.calls[0]
	assert call["can_pin_messages"] is True
	assert call["can_manage_topics"] is True
	assert "can_post_messages" not in call


def test_admin_add_matches_username_channel(monkeypatch) -> None:
	patch(monkeypatch, channel="@Transit")
	bot = FakeBot()

	run(admin_module.on_member_joined(make_update(username="transit"), FakeContext(bot)))

	assert len(bot.calls) == 1


def test_admin_add_ignores_other_chats(monkeypatch) -> None:
	patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(
		make_update(chat_id=-100999, username="other"), FakeContext(bot)))

	assert bot.calls == []


def test_manual_admin_add_is_ignored(monkeypatch) -> None:
	"""别人手动把成员设成管理员：不用再授予一次，也不写缓存 / 发回执。"""
	seen = patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(
		make_update(before="member", after="administrator"), FakeContext(bot)))

	assert bot.calls == []
	assert seen["cache"] == []
	assert seen["receipts"] == []


def test_admin_removal_is_not_undone(monkeypatch) -> None:
	"""撤销管理员是管理员的明确决定，不能被自动加回来。"""
	patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(
		make_update(before="administrator", after="member"), FakeContext(bot)))

	assert bot.calls == []


def test_unbanned_member_becomes_admin(monkeypatch) -> None:
	"""被踢后再拉回来（kicked → member）等同于重新加入，照常授权。"""
	patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(
		make_update(before="kicked", after="member"), FakeContext(bot)))

	assert len(bot.calls) == 1


def test_admin_add_skips_bots(monkeypatch) -> None:
	"""机器人成员不授权：那等于把频道权限转给另一个程序。"""
	patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(make_update(is_bot=True), FakeContext(bot)))

	assert bot.calls == []


def test_basic_group_member_is_not_made_admin(monkeypatch) -> None:
	"""普通群组不支持加管理员：适配层挡掉，只记日志。"""
	patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(
		make_update(chat_type="group"), FakeContext(bot)))

	assert bot.calls == []


def test_restricted_non_member_is_not_made_admin(monkeypatch) -> None:
	"""`restricted` + `is_member=False`：人被限制但还不在群里，不该授权。"""
	patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(
		make_update(after="restricted", is_member=False), FakeContext(bot)))

	assert bot.calls == []


def test_restricted_member_becomes_admin(monkeypatch) -> None:
	"""`restricted` + `is_member=True`：人在群里，照常授权。"""
	patch(monkeypatch)
	bot = FakeBot()

	run(admin_module.on_member_joined(
		make_update(after="restricted", is_member=True), FakeContext(bot)))

	assert len(bot.calls) == 1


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


def test_failed_admin_add_sends_receipt(monkeypatch) -> None:
	"""Telegram 报错（Bot 权限不够等）不能打断轮询：不清缓存，但要在频道里留 ❌ 回执。"""
	seen = patch(monkeypatch)
	bot = FakeBot(error=RuntimeError("Bad Request: not enough rights"))

	run(admin_module.on_member_joined(make_update(), FakeContext(bot)))

	assert bot.calls == []
	assert seen["cache"] == []
	assert seen["receipts"] == [(
		"#中转频道自动授权\n"
		'❌ <a href="tg://user?id=42">新 管理</a> 自动授权失败\n'
		"请检查 Bot 的频道权限（发 /check 查看）",
		ParseMode.HTML,
	)]


if __name__ == "__main__":
	print(admin_rights("channel"))
