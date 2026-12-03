"""handlers.start.check_cmd：`/check` 逐个聊天报 Bot 权限。

产品语义：

	`.env` 里配置的所有频道 / 群组都查，不只看中转频道
	齐全只回「✅ 权限齐全」，缺权限只列缺的那几项
	查不到的聊天单独一行提示，不中断其它聊天
	不做管理员校验：谁发都能查

运行（在项目根目录）:
	python -m pytest test/test_check_command.py -q
"""

from __future__ import annotations

import asyncio
import importlib


# handlers/__init__ 导出的是函数，patch 模块属性时要显式取模块
start_module = importlib.import_module("handlers.start")

COMPLETE = [
	(True, "发送消息"), (True, "编辑消息"), (True, "删除消息"), (True, "添加管理员")]


def run(coro):
	return asyncio.run(coro)


class FakeMessage:
	def __init__(self) -> None:
		self.replies: list[str] = []

	async def reply_text(self, text: str, **kwargs) -> None:
		self.replies.append(text)


class FakeUpdate:
	def __init__(self, *, with_message: bool = True) -> None:
		self.effective_message = FakeMessage() if with_message else None


class FakeContext:
	def __init__(self) -> None:
		self.bot = object()


def patch_entries(monkeypatch, entries) -> None:
	async def fake_rights(bot):
		return entries

	monkeypatch.setattr(start_module, "all_chats_rights", fake_rights)


def test_check_reports_complete_chat(monkeypatch) -> None:
	"""权限齐全的聊天只回一行，不再逐项列举。"""
	patch_entries(monkeypatch, [("@chan", COMPLETE)])
	update = FakeUpdate()

	run(start_module.check_cmd(update, FakeContext()))

	assert update.effective_message.replies == ["@chan\n✅ 权限齐全"]


def test_check_lists_only_missing_rights(monkeypatch) -> None:
	patch_entries(monkeypatch, [("@chan", [
		(True, "发送消息"),
		(False, "删除消息"),
		(False, "添加管理员"),
	])])
	update = FakeUpdate()

	run(start_module.check_cmd(update, FakeContext()))

	assert update.effective_message.replies == [
		"@chan\n❌ 缺少删除消息、添加管理员权限"]


def test_check_reports_each_chat_in_order(monkeypatch) -> None:
	patch_entries(monkeypatch, [
		("@a", COMPLETE),
		("某频道", [(False, "删除消息")]),
	])
	update = FakeUpdate()

	run(start_module.check_cmd(update, FakeContext()))

	assert update.effective_message.replies == [
		"@a\n✅ 权限齐全\n某频道\n❌ 缺少删除消息权限"]


def test_check_reports_unreachable_chat(monkeypatch) -> None:
	patch_entries(monkeypatch, [("@gone", None)])
	update = FakeUpdate()

	run(start_module.check_cmd(update, FakeContext()))

	assert update.effective_message.replies == [
		"@gone\n⚠️ 查不到该聊天（Bot 未加入，或 ID 填错）"]


def test_check_without_any_chat(monkeypatch) -> None:
	patch_entries(monkeypatch, [])
	update = FakeUpdate()

	run(start_module.check_cmd(update, FakeContext()))

	assert update.effective_message.replies == [
		"⚠️ 没有可检测的聊天：.env 里没有配置任何频道 / 群组"]


def test_check_needs_no_admin_rights(monkeypatch) -> None:
	"""/check 不做管理员校验：查管理员身份就说明写错了。"""
	def boom(bot):
		raise AssertionError("/check 不应查询管理员身份")

	monkeypatch.setattr(start_module, "transit_admin_policy", boom)
	patch_entries(monkeypatch, [("@chan", COMPLETE)])
	update = FakeUpdate()

	run(start_module.check_cmd(update, FakeContext()))

	assert len(update.effective_message.replies) == 1


def test_check_without_message_does_nothing(monkeypatch) -> None:
	patch_entries(monkeypatch, [("@chan", COMPLETE)])
	update = FakeUpdate(with_message=False)

	run(start_module.check_cmd(update, FakeContext()))  # 不抛异常
