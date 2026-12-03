"""handlers.telegram.permissions：启动时自检 Bot 在中转频道的权限。

产品语义：

	频道查 4 项：发送消息 / 编辑消息 / 删除消息 / 添加管理员
	群组没有「发送消息 / 编辑消息」，只查 2 项
	缺权限才发清单（⚠️ 标题 + ✅ / ❌），全齐只记日志
	自检失败只记日志，不能拦住启动

运行（在项目根目录）:
	python -m pytest test/test_permissions.py -q
"""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace


permissions = importlib.import_module("handlers.telegram.permissions")
transit_module = importlib.import_module("handlers.telegram.transit")

TRANSIT = "-1001234567890"
ALL_RIGHTS = {
	"can_post_messages": True,
	"can_edit_messages": True,
	"can_delete_messages": True,
	"can_promote_members": True,
}


def run(coro):
	return asyncio.run(coro)


class FakeBot:
	def __init__(
			self, *, status: str = "administrator", chat_type: str = "channel",
			rights: dict | None = None, error: Exception | None = None) -> None:
		self.id = 7
		self.status = status
		self.chat_type = chat_type
		self.rights = dict(ALL_RIGHTS if rights is None else rights)
		self.error = error
		self.sent: list[dict] = []

	async def get_chat(self, chat_id):
		if self.error is not None:
			raise self.error
		return SimpleNamespace(id=chat_id, type=self.chat_type)

	async def get_chat_member(self, chat_id, user_id):
		if self.error is not None:
			raise self.error
		return SimpleNamespace(status=self.status, **self.rights)

	async def send_message(self, **kwargs) -> None:
		self.sent.append(kwargs)


def check(monkeypatch, bot, *, channel: str = TRANSIT) -> None:
	"""跑一次自检；`application` 只需要 `.bot`。

	`send_transit_text` 读的是 transit 模块里的 `TRANSIT_CHANNEL`，
	所以两处一起打补丁。
	"""
	monkeypatch.setattr(permissions, "TRANSIT_CHANNEL", channel)
	monkeypatch.setattr(transit_module, "TRANSIT_CHANNEL", channel)
	run(permissions.check_transit_rights(SimpleNamespace(bot=bot)))


def test_channel_checks_four_rights() -> None:
	assert [label for _, label in permissions.checked_rights("channel")] == [
		"发送消息", "编辑消息", "删除消息", "添加管理员"]


def test_group_checks_only_common_rights() -> None:
	"""群组没有「发送消息 / 编辑消息」两个开关。"""
	assert [label for _, label in permissions.checked_rights("supergroup")] == [
		"删除消息", "添加管理员"]


def test_report_text_marks_each_item() -> None:
	text = permissions.report_text([(True, "发送消息"), (False, "添加管理员")])

	assert text == (
		"⚠️ Bot 在中转频道权限不足（缺 1 项）\n"
		"\n"
		"✅ 发送消息\n"
		"❌ 添加管理员")


def test_report_text_all_ok_header() -> None:
	"""全齐时标题变成「权限齐全」，`/check` 用它直接回给用户。"""
	text = permissions.report_text([(True, "发送消息"), (True, "添加管理员")])

	assert text.startswith("✅ Bot 在中转频道权限齐全\n")
	assert "❌" not in text


def test_transit_rights_returns_none_without_channel(monkeypatch) -> None:
	monkeypatch.setattr(permissions, "TRANSIT_CHANNEL", "")

	assert run(permissions.transit_rights(FakeBot())) is None


def test_configured_chats_dedupes_and_keeps_order(monkeypatch) -> None:
	"""`/check` 遍历的频道：正式 → 中转 → 测试，重复只算一次。"""
	for name, value in (
			("FURRY_READING", "-1001"),
			("FURRY_NOVELS", "-1002"),
			("TRANSIT_CHANNEL", "-1003"),
			("TEST_CHANNEL", "-1003")):  # 中转回退到测试频道，值相同
		monkeypatch.setattr(permissions, name, value)

	assert permissions.configured_chats() == ["-1001", "-1002", "-1003"]


def test_configured_chats_includes_test_channel(monkeypatch) -> None:
	"""只有测试频道配置了也要查（群组暂不加入清单）。"""
	for name in ("FURRY_READING", "FURRY_NOVELS", "TRANSIT_CHANNEL"):
		monkeypatch.setattr(permissions, name, "")
	monkeypatch.setattr(permissions, "TEST_CHANNEL", "-1009")

	assert permissions.configured_chats() == ["-1009"]


def test_chats_report_text_lists_only_missing() -> None:
	"""齐全的聊天只写一行结论，缺权限的只列缺的项。"""
	entries = [
		("@a", [(True, "发送消息"), (True, "添加管理员")]),
		("@b", [(True, "发送消息"), (False, "删除消息")]),
	]

	assert permissions.chats_report_text(entries) == (
		"@a\n✅ 权限齐全\n"
		"@b\n❌ 缺少删除消息权限")


def test_chats_report_text_marks_unreachable_chat() -> None:
	text = permissions.chats_report_text([("@c", None)])

	assert text == "@c\n⚠️ 查不到该聊天（Bot 未加入，或 ID 填错）"


def test_all_chats_rights_keeps_going_after_failure(monkeypatch) -> None:
	"""/check 逐个查：某个聊天查不到，其它聊天照样出结果。"""
	monkeypatch.setattr(permissions, "configured_chats", lambda: ["@ok", "@bad"])

	class PartialBot(FakeBot):
		async def get_chat(self, chat_id):
			if chat_id == "@bad":
				raise RuntimeError("chat not found")
			return await super().get_chat(chat_id)

	entries = run(permissions.all_chats_rights(PartialBot()))

	assert [label for label, _ in entries] == ["@ok", "@bad"]
	assert entries[0][1] is not None
	assert entries[1][1] is None


def test_all_rights_present_sends_nothing(monkeypatch) -> None:
	bot = FakeBot()

	check(monkeypatch, bot)

	assert bot.sent == []


def test_missing_right_sends_checklist(monkeypatch) -> None:
	bot = FakeBot(rights={**ALL_RIGHTS, "can_promote_members": False})

	check(monkeypatch, bot)

	assert len(bot.sent) == 1
	assert bot.sent[0]["chat_id"] == TRANSIT
	assert bot.sent[0]["disable_web_page_preview"] is True
	text = bot.sent[0]["text"]
	assert "❌ 添加管理员" in text
	assert "✅ 发送消息" in text


def test_not_admin_marks_everything_missing(monkeypatch) -> None:
	bot = FakeBot(status="member")

	check(monkeypatch, bot)

	text = bot.sent[0]["text"]
	assert text.count("❌") == 4
	assert "✅" not in text


def test_creator_is_treated_as_full(monkeypatch) -> None:
	"""频道主天然全有权限，`ChatMemberOwner` 上没有 can_* 字段也不会误报。"""
	bot = FakeBot(status="creator", rights={})

	check(monkeypatch, bot)

	assert bot.sent == []


def test_group_with_two_rights_sends_nothing(monkeypatch) -> None:
	bot = FakeBot(chat_type="supergroup")

	check(monkeypatch, bot)

	assert bot.sent == []


def test_group_missing_right_reports_two_items(monkeypatch) -> None:
	bot = FakeBot(
		chat_type="supergroup",
		rights={**ALL_RIGHTS, "can_promote_members": False})

	check(monkeypatch, bot)

	text = bot.sent[0]["text"]
	assert "❌ 添加管理员" in text
	assert "发送消息" not in text
	assert "编辑消息" not in text


def test_lookup_failure_only_logs(monkeypatch) -> None:
	bot = FakeBot(error=RuntimeError("Forbidden"))

	check(monkeypatch, bot)  # 不抛异常

	assert bot.sent == []


def test_without_transit_channel_skips(monkeypatch) -> None:
	bot = FakeBot()

	check(monkeypatch, bot, channel="")

	assert bot.sent == []


if __name__ == "__main__":
	print(permissions.report_text(permissions.rights_report(
		SimpleNamespace(status="administrator", **ALL_RIGHTS), "channel")))
