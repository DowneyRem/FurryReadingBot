"""handlers.start.check_cmd：`/check` 把 Bot 的权限清单发出来。

产品语义：

	权限齐不齐都发（和启动自检相反）
	不做管理员校验：谁发都能查
	没配频道 / 查不到 → 回一句提示，不炸

运行（在项目根目录）:
	python -m pytest test/test_check_command.py -q
"""

from __future__ import annotations

import asyncio
import importlib


# handlers/__init__ 导出的是函数，patch 模块属性时要显式取模块
start_module = importlib.import_module("handlers.start")

COMPLETE = [(True, "发送消息"), (True, "编辑消息"), (True, "删除消息"), (True, "添加管理员")]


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


def patch_report(monkeypatch, report) -> None:
	async def fake_rights(bot):
		return report

	monkeypatch.setattr(start_module, "transit_rights", fake_rights)


def test_check_reports_complete_permissions(monkeypatch) -> None:
	patch_report(monkeypatch, COMPLETE)
	update = FakeUpdate()

	run(start_module.check_cmd(update, FakeContext()))

	assert len(update.effective_message.replies) == 1
	text = update.effective_message.replies[0]
	assert text.startswith("✅ Bot 在中转频道权限齐全")
	assert text.count("✅") == 5  # 标题 + 4 项
	assert "❌" not in text


def test_check_reports_missing_permissions(monkeypatch) -> None:
	patch_report(monkeypatch, [(True, "发送消息"), (False, "添加管理员")])
	update = FakeUpdate()

	run(start_module.check_cmd(update, FakeContext()))

	text = update.effective_message.replies[0]
	assert text.startswith("⚠️ Bot 在中转频道权限不足（缺 1 项）")
	assert "❌ 添加管理员" in text
	assert "✅ 发送消息" in text


def test_check_without_transit_channel(monkeypatch) -> None:
	patch_report(monkeypatch, None)
	update = FakeUpdate()

	run(start_module.check_cmd(update, FakeContext()))

	assert update.effective_message.replies == [
		"⚠️ 查不到中转频道权限：未配置频道，或 Bot 不在频道里"]


def test_check_needs_no_admin_rights(monkeypatch) -> None:
	"""/check 不做管理员校验：查管理员身份就说明写错了。"""
	def boom(bot):
		raise AssertionError("/check 不应查询管理员身份")

	monkeypatch.setattr(start_module, "transit_admin_policy", boom)
	patch_report(monkeypatch, COMPLETE)
	update = FakeUpdate()

	run(start_module.check_cmd(update, FakeContext()))

	assert len(update.effective_message.replies) == 1


def test_check_without_message_does_nothing(monkeypatch) -> None:
	patch_report(monkeypatch, COMPLETE)
	update = FakeUpdate(with_message=False)

	run(start_module.check_cmd(update, FakeContext()))  # 不抛异常
