"""bot.py 装配：并发有界 + `post_shutdown` 通过 builder 注册。

v20+ 的 `Application.post_shutdown` 是**构造属性**而不是 setter，
写成 `app.post_shutdown(cb)` 会静默失败（`None` 不可调用），这里守住这个坑。

另外守两件「静默失效」的装配：

	`allowed_updates` 不含 `chat_member` → 新成员加入事件根本收不到
	`ChatMemberHandler` 没注册    → 收到了也没人处理

运行（在项目根目录）:
	python -m pytest test/test_bot_wiring.py -q
"""

from __future__ import annotations

import asyncio

from telegram.ext import Application, ChatMemberHandler, CommandHandler, TypeHandler
from telegram.request import HTTPXRequest

import bot
from config import CONCURRENT_UPDATES
from handlers.telegram.request import RetryingHTTPXRequest


def build_test_app(monkeypatch) -> Application:
	"""和 `bot.main()` 走同一套 `build_app()`，只把 Token 换成假的（不联网）。"""
	monkeypatch.setattr(bot, "BOT_TOKEN", "123456:AAFakeTokenForWiringTest")
	return bot.build_app()


def test_outgoing_requests_retry_network_errors(monkeypatch) -> None:
	"""回复、上传走带重试的连接；拉更新仍用库自己的重试，不把长轮询放大。"""
	app = build_test_app(monkeypatch)

	assert isinstance(app.bot.request, RetryingHTTPXRequest)
	assert type(app.bot._request[0]) is HTTPXRequest


def test_concurrent_updates_is_bounded(monkeypatch) -> None:
	assert CONCURRENT_UPDATES >= 1
	assert (
		build_test_app(monkeypatch).update_processor.max_concurrent_updates
		== CONCURRENT_UPDATES)


def test_post_shutdown_is_registered(monkeypatch) -> None:
	app = build_test_app(monkeypatch)

	assert app.post_shutdown is not None
	# 没有活跃会话时应安全空跑（close_http 按事件循环取会话）
	asyncio.run(app.post_shutdown(app))


def test_chat_member_updates_are_subscribed() -> None:
	"""Telegram 默认不推送 `chat_member`，不显式订阅就不会触发新成员授权。"""
	assert "chat_member" in bot.ALLOWED_UPDATES


def test_transit_rights_check_is_registered(monkeypatch) -> None:
	"""启动菜单设置与权限自检都挂在 `post_init` 上（PTB 里同样只能通过 builder 传）。"""
	app = build_test_app(monkeypatch)

	assert app.post_init is bot.post_init


def test_post_init_sets_commands_and_checks_transit_rights(monkeypatch) -> None:
	"""运行 `post_init` 会设置命令菜单、自检权限、退回中断的作者打包次数、恢复自动私密分享。"""
	app = build_test_app(monkeypatch)
	called: list[tuple[str, object]] = []

	async def fake_setup(b) -> None:
		called.append(("setup", b))

	async def fake_check(a) -> None:
		called.append(("check", a))

	def fake_refund() -> int:
		called.append(("refund", None))
		return 0

	def fake_resume(a) -> int:
		called.append(("resume", a))
		return 0

	monkeypatch.setattr(bot, "setup_bot_commands", fake_setup)
	monkeypatch.setattr(bot, "check_transit_rights", fake_check)
	monkeypatch.setattr(bot, "refund_interrupted_author_packs", fake_refund)
	monkeypatch.setattr(bot, "resume_auto_shares", fake_resume)

	asyncio.run(app.post_init(app))

	assert called == [
		("setup", app.bot), ("check", app), ("refund", None), ("resume", app)]


def test_check_command_is_registered(monkeypatch) -> None:
	"""/check 要能收到（不校验管理员，但必须有 handler）。"""
	app = build_test_app(monkeypatch)
	callbacks = [
		handler.callback
		for group in app.handlers.values()
		for handler in group
		if isinstance(handler, CommandHandler) and "check" in handler.commands
	]

	assert callbacks == [bot.check_cmd]


def test_transit_join_handler_is_registered(monkeypatch) -> None:
	"""`build_app()` 要挂上中转频道新成员的处理函数（否则事件收到也没人管）。"""
	app = build_test_app(monkeypatch)
	callbacks = [
		handler.callback
		for group in app.handlers.values()
		for handler in group
		if isinstance(handler, ChatMemberHandler)
		and handler.chat_member_types == ChatMemberHandler.CHAT_MEMBER
	]

	assert bot.on_member_joined in callbacks


def test_promote_command_is_registered(monkeypatch) -> None:
	"""/promote 必须有 handler：新成员拿管理权限只能靠它。"""
	app = build_test_app(monkeypatch)
	callbacks = [
		handler.callback
		for group in app.handlers.values()
		for handler in group
		if isinstance(handler, CommandHandler) and "promote" in handler.commands
	]

	assert callbacks == [bot.promote_cmd]


def test_notice_command_is_registered(monkeypatch) -> None:
	"""/notice 必须有 handler：管理员群发公告只能靠它。"""
	app = build_test_app(monkeypatch)
	callbacks = [
		handler.callback
		for group in app.handlers.values()
		for handler in group
		if isinstance(handler, CommandHandler) and "notice" in handler.commands
	]

	assert callbacks == [bot.notice]


def test_private_user_tracking_handler_is_registered(monkeypatch) -> None:
	"""记录私聊用户的 TypeHandler 要在 group=-1 先于业务 handler 执行。"""
	app = build_test_app(monkeypatch)
	handlers = app.handlers.get(-1, [])

	assert any(
		isinstance(handler, TypeHandler) and handler.callback is bot.track_user
		for handler in handlers
	)


def test_redeem_command_is_registered(monkeypatch) -> None:
	"""/redeem 必须有 handler：用户激活会员只能靠它。"""
	app = build_test_app(monkeypatch)
	callbacks = [
		handler.callback
		for group in app.handlers.values()
		for handler in group
		if isinstance(handler, CommandHandler) and "redeem" in handler.commands
	]

	assert callbacks == [bot.redeem]


def test_activation_admin_commands_are_registered(monkeypatch) -> None:
	"""/codeadd、/coderemove、/grant 必须挂上 handler：管理员运维激活码只能靠它们。"""
	app = build_test_app(monkeypatch)
	for name, callback in (
		("codeadd", bot.gencode),
		("coderemove", bot.revokecode),
		("grant", bot.grant_cmd),
	):
		callbacks = [
			handler.callback
			for group in app.handlers.values()
			for handler in group
			if isinstance(handler, CommandHandler) and name in handler.commands
		]
		assert callbacks == [callback]
