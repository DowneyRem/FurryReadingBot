"""handlers.notice + handlers.callbacks.notice：`/notice` 公告确认与群发。

产品语义：

	非中转频道管理员 → 拒绝，不读取用户名单、不发消息
	管理员无正文     → 回用法
	管理员有正文     → 先回确认卡片（✅ 发送 / ❌ 取消），不立即群发
	点击确认         → 再次校验管理员与发起人，逐个私聊发送并汇总
	点击取消 / 过期  → 丢弃待发送内容，不发送
	单个用户失败     → 继续发其他人；`RetryAfter` 等一轮后只重试一次

运行（在项目根目录）:
	python -m pytest test/test_notice.py -q
"""

from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, Forbidden, RetryAfter

from policy.admin import AdminDecision


# handlers/__init__ 导出的 notice 是函数，patch 模块属性时要显式取模块
notice_module = importlib.import_module("handlers.notice")
notice_callback = importlib.import_module("handlers.callbacks.notice")


def run(coro):
	return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _reset_pending_notices():
	notice_module.clear_pending_notices()
	yield
	notice_module.clear_pending_notices()


class FakeUser:
	def __init__(
			self, *, user_id: int = 42, is_bot: bool = False,
			first_name: str = "管理", last_name: str = "员",
			username: str = "Admin") -> None:
		self.id = user_id
		self.is_bot = is_bot
		self.first_name = first_name
		self.last_name = last_name
		self.username = username


class FakeChat:
	def __init__(self, chat_type: str = "private") -> None:
		self.type = chat_type


class FakeNotice:
	"""`/notice` 先回「⏳ 正在发送」，随后把同一条消息编辑成结果。"""

	def __init__(self) -> None:
		self.edits: list[tuple[str, dict]] = []
		self.fail = False

	async def edit_text(self, text: str, **kwargs) -> None:
		if self.fail:
			raise RuntimeError("message can't be edited")
		self.edits.append((text, kwargs))


class FakeMessage:
	def __init__(self, text: str = "") -> None:
		self.text = text
		self.replies: list[tuple[str, dict]] = []
		self.notice = FakeNotice()
		self.fail_reply = False

	async def reply_text(self, text: str, **kwargs):
		if self.fail_reply:
			raise RuntimeError("send failed")
		self.replies.append((text, kwargs))
		return self.notice if len(self.replies) == 1 else None


class FakeUpdate:
	def __init__(
			self, text: str = "/notice 测试公告", *,
			user: FakeUser | None = None,
			chat_type: str = "private") -> None:
		self.effective_user = user if user is not None else FakeUser()
		self.effective_message = FakeMessage(text)
		self.effective_chat = FakeChat(chat_type)


class FakeCallbackQuery:
	def __init__(self, data: str, *, chat_id: int = 1000) -> None:
		self.data = data
		self.answers: list[tuple] = []
		self.edits: list[tuple[str, dict]] = []
		self.markup_clears = 0
		self.message = SimpleNamespace(chat_id=chat_id)
		self.edit_fail = False

	async def answer(self, text=None, show_alert: bool = False) -> None:
		self.answers.append((text, show_alert))

	async def edit_message_text(self, text: str, **kwargs) -> None:
		if self.edit_fail:
			raise RuntimeError("message can't be edited")
		self.edits.append((text, kwargs))

	async def edit_message_reply_markup(self, **kwargs) -> None:
		self.markup_clears += 1


class FakeCallbackUpdate:
	def __init__(self, data: str, *, user: FakeUser | None = None) -> None:
		self.callback_query = FakeCallbackQuery(data)
		self.effective_user = user if user is not None else FakeUser()


class FakeBot:
	"""记录发出去的消息；`errors` 每次抛，`retry_once` 只抛第一次。"""

	def __init__(
			self,
			errors: dict[int, Exception] | None = None,
			retry_once: dict[int, Exception] | None = None) -> None:
		self.attempts: list[tuple[int, str, dict]] = []
		self.errors = dict(errors or {})
		self.retry_once = dict(retry_once or {})

	async def send_message(self, chat_id: int, text: str, **kwargs):
		self.attempts.append((chat_id, text, kwargs))
		if chat_id in self.retry_once:
			raise self.retry_once.pop(chat_id)
		exc = self.errors.get(chat_id)
		if exc is not None:
			raise exc
		return object()


class FakeContext:
	def __init__(self, bot=None) -> None:
		self.bot = bot or FakeBot()


class FakeAdminPolicy:
	def __init__(self, allowed: bool, status: str | None) -> None:
		self.allowed = allowed
		self.status = status

	async def check(self, user_id):
		return AdminDecision(str(user_id), self.allowed, self.status)


class FakeStore:
	def __init__(self, user_ids: tuple[str, ...]) -> None:
		self.ids = list(user_ids)
		self.accesses = 0
		self.requested_types: list[str | None] = []

	def user_ids(self, user_type: str | None = None) -> list[str]:
		self.accesses += 1
		self.requested_types.append(user_type)
		return list(self.ids)


def patch(
		monkeypatch, *, admin: bool = True,
		user_ids: tuple[str, ...] = ("42", "43"),
		bot: FakeBot | None = None) -> tuple[FakeStore, FakeContext]:
	"""替换管理员判定、用户名单与发送间隔；返回假名单与假 context。"""
	store = FakeStore(user_ids)

	def policy(_bot):
		return FakeAdminPolicy(admin, "administrator" if admin else "member")

	monkeypatch.setattr(notice_module, "transit_admin_policy", policy)
	monkeypatch.setattr(notice_callback, "transit_admin_policy", policy)
	monkeypatch.setattr(notice_module, "get_bot_users", lambda: store)
	monkeypatch.setattr(notice_module, "NOTICE_INTERVAL_SECONDS", 0)
	return store, FakeContext(bot or FakeBot())


def make_token(
		*, admin_id: int = 42, text: str = "公告",
		user_ids: tuple[str, ...] = ("42", "43")) -> str:
	return notice_module.create_pending_notice(admin_id, text, user_ids)


def token_from_confirmation(update: FakeUpdate) -> str:
	"""取出确认卡片上的 token，并校验两个按钮使用同一个 token。"""
	_, kwargs = update.effective_message.replies[-1]
	buttons = [
		button
		for row in kwargs["reply_markup"].inline_keyboard
		for button in row
	]
	assert buttons[0].callback_data.startswith("ncy;")
	assert buttons[1].callback_data.startswith("ncn;")
	token = buttons[0].callback_data.partition(";")[2]
	assert buttons[1].callback_data == f"ncn;{token}"
	return token


def confirm_cb(update: FakeCallbackUpdate, context: FakeContext):
	"""按 router 的调用方式传 data 给确认回调。"""
	return notice_callback.notice_confirm(
		update, context, data=update.callback_query.data)


def cancel_cb(update: FakeCallbackUpdate, context: FakeContext):
	"""按 router 的调用方式传 data 给取消回调。"""
	return notice_callback.notice_cancel(
		update, context, data=update.callback_query.data)


def test_non_admin_is_denied(monkeypatch) -> None:
	store, context = patch(monkeypatch, admin=False)
	update = FakeUpdate()

	run(notice_module.notice(update, context))

	assert update.effective_message.replies[0][0] == notice_module.DENIED
	assert context.bot.attempts == []
	assert store.accesses == 0


def test_usage_when_content_is_empty(monkeypatch) -> None:
	_, context = patch(monkeypatch)
	update = FakeUpdate("/notice")

	run(notice_module.notice(update, context))

	assert update.effective_message.replies[0][0] == notice_module.USAGE
	assert context.bot.attempts == []


def test_too_long_content_is_rejected(monkeypatch) -> None:
	store, context = patch(monkeypatch)
	update = FakeUpdate("/notice " + "字" * (notice_module.MAX_NOTICE_CHARS + 1))

	run(notice_module.notice(update, context))

	assert update.effective_message.replies[0][0] == notice_module.TOO_LONG.format(
		limit=notice_module.MAX_NOTICE_CHARS)
	assert context.bot.attempts == []
	assert store.accesses == 0


def test_no_users(monkeypatch) -> None:
	_, context = patch(monkeypatch, user_ids=())
	update = FakeUpdate("/notice 公告")

	run(notice_module.notice(update, context))

	assert update.effective_message.replies == [(notice_module.NO_USERS, {})]
	assert context.bot.attempts == []


def test_notice_shows_confirmation_buttons_without_sending(monkeypatch) -> None:
	store, context = patch(monkeypatch, user_ids=("42", "43"))
	update = FakeUpdate("/notice 维护公告\n今晚停服维护")

	run(notice_module.notice(update, context))

	assert context.bot.attempts == []
	assert store.accesses == 1
	assert store.requested_types == ["private"]
	text, kwargs = update.effective_message.replies[-1]
	assert text == "📢 确认发送公告？\n收件人：2 位私聊用户"
	assert "维护公告" not in text
	labels = [
		button.text
		for row in kwargs["reply_markup"].inline_keyboard
		for button in row
	]
	assert labels == ["✅ 发送", "❌ 取消"]
	token = token_from_confirmation(update)
	entry = notice_module.get_pending_notice(token)
	assert entry is not None
	assert entry.admin_id == 42
	assert entry.text == "维护公告\n今晚停服维护"
	assert entry.user_ids == ("42", "43")


def test_long_content_confirmation_keeps_full_text(monkeypatch) -> None:
	_, context = patch(monkeypatch, user_ids=("42",))
	body = "字" * notice_module.MAX_NOTICE_CHARS
	update = FakeUpdate("/notice " + body)

	run(notice_module.notice(update, context))

	text, _ = update.effective_message.replies[-1]
	assert text == notice_module.confirmation_text(1)
	assert len(text) <= notice_module.MAX_NOTICE_CHARS
	token = token_from_confirmation(update)
	entry = notice_module.get_pending_notice(token)
	assert entry is not None
	assert entry.text == body
	assert context.bot.attempts == []


def test_confirm_callback_broadcasts_and_edits_report(monkeypatch) -> None:
	_, context = patch(monkeypatch)
	token = make_token(text="维护公告\n今晚停服维护", user_ids=("42", "43"))
	update = FakeCallbackUpdate(f"ncy;{token}")

	run(confirm_cb(update, context))

	query = update.callback_query
	assert [chat_id for chat_id, _, _ in context.bot.attempts] == [42, 43]
	for _, text, kwargs in context.bot.attempts:
		assert text == "维护公告\n今晚停服维护"
		assert kwargs["disable_web_page_preview"] is True
	assert query.answers == [(None, False)]
	assert [text for text, _ in query.edits] == [
		notice_module.SENDING.format(total=2),
		notice_module.SENT.format(ok=2, failed=0, total=2),
	]
	assert query.markup_clears >= 1
	assert notice_module.get_pending_notice(token) is None


def test_broadcast_continues_after_expected_failures(monkeypatch) -> None:
	bot = FakeBot(errors={
		43: Forbidden("bot was blocked by the user"),
		44: BadRequest("chat not found"),
		45: RuntimeError("unexpected"),
	})
	_, context = patch(
		monkeypatch, user_ids=("42", "43", "44", "45"), bot=bot)
	token = make_token(user_ids=("42", "43", "44", "45"))
	update = FakeCallbackUpdate(f"ncy;{token}")

	run(confirm_cb(update, context))

	assert [chat_id for chat_id, _, _ in bot.attempts] == [42, 43, 44, 45]
	report, _ = update.callback_query.edits[-1]
	assert report == notice_module.SENT.format(ok=1, failed=3, total=4)


def test_retry_after_retries_once_then_succeeds(monkeypatch) -> None:
	bot = FakeBot(retry_once={42: RetryAfter(0)})
	_, context = patch(monkeypatch, user_ids=("42",), bot=bot)
	token = make_token(user_ids=("42",))
	update = FakeCallbackUpdate(f"ncy;{token}")

	run(confirm_cb(update, context))

	assert [chat_id for chat_id, _, _ in bot.attempts] == [42, 42]
	report, _ = update.callback_query.edits[-1]
	assert report == notice_module.SENT.format(ok=1, failed=0, total=1)


def test_retry_after_twice_gives_up(monkeypatch) -> None:
	bot = FakeBot(errors={42: RetryAfter(0)})
	_, context = patch(monkeypatch, user_ids=("42",), bot=bot)
	token = make_token(user_ids=("42",))
	update = FakeCallbackUpdate(f"ncy;{token}")

	run(confirm_cb(update, context))

	assert [chat_id for chat_id, _, _ in bot.attempts] == [42, 42]
	report, _ = update.callback_query.edits[-1]
	assert report == notice_module.SENT.format(ok=0, failed=1, total=1)


def test_edit_failure_falls_back_to_message(monkeypatch) -> None:
	_, context = patch(monkeypatch, user_ids=("42",))
	token = make_token(user_ids=("42",))
	update = FakeCallbackUpdate(f"ncy;{token}")
	update.callback_query.edit_fail = True

	run(confirm_cb(update, context))

	assert context.bot.attempts[0][0] == 42
	assert context.bot.attempts[-1][0] == 1000
	assert context.bot.attempts[-1][1] == notice_module.SENT.format(
		ok=1, failed=0, total=1)


def test_cancel_callback_discards_pending_notice(monkeypatch) -> None:
	_, context = patch(monkeypatch)
	token = make_token()
	update = FakeCallbackUpdate(f"ncn;{token}")

	run(cancel_cb(update, context))

	query = update.callback_query
	assert query.answers == [("已取消", False)]
	assert query.edits[-1][0] == notice_callback.CANCELLED
	assert query.markup_clears >= 1
	assert notice_module.get_pending_notice(token) is None
	assert context.bot.attempts == []

	# 取消后再点确认：提示已过期 / 已处理，不发送
	again = FakeCallbackUpdate(f"ncy;{token}")
	run(confirm_cb(again, context))
	assert again.callback_query.answers == [
		(notice_callback.EXPIRED_ALERT, True)
	]
	assert again.callback_query.edits[-1][0] == notice_callback.EXPIRED_TEXT
	assert context.bot.attempts == []


def test_other_user_cannot_confirm_or_cancel(monkeypatch) -> None:
	_, context = patch(monkeypatch)
	token_confirm = make_token(admin_id=42)
	other = FakeCallbackUpdate(
		f"ncy;{token_confirm}", user=FakeUser(user_id=99))
	run(confirm_cb(other, context))
	assert other.callback_query.answers == [
		(notice_callback.NOT_OWNER_ALERT, True)
	]
	assert notice_module.get_pending_notice(token_confirm) is not None
	assert other.callback_query.edits == []

	token_cancel = make_token(admin_id=42)
	other_cancel = FakeCallbackUpdate(
		f"ncn;{token_cancel}", user=FakeUser(user_id=99))
	run(cancel_cb(other_cancel, context))
	assert other_cancel.callback_query.answers == [
		(notice_callback.NOT_OWNER_ALERT, True)
	]
	assert notice_module.get_pending_notice(token_cancel) is not None
	assert context.bot.attempts == []


def test_confirm_rechecks_admin_permission(monkeypatch) -> None:
	_, context = patch(monkeypatch, admin=False)
	token = make_token(admin_id=42)
	update = FakeCallbackUpdate(f"ncy;{token}")

	run(confirm_cb(update, context))

	assert update.callback_query.answers == [(notice_module.DENIED, True)]
	assert notice_module.get_pending_notice(token) is not None
	assert context.bot.attempts == []


def test_expired_and_unknown_token_show_expired(monkeypatch) -> None:
	_, context = patch(monkeypatch)
	unknown = FakeCallbackUpdate("ncy;missing")
	run(confirm_cb(unknown, context))
	assert unknown.callback_query.answers == [
		(notice_callback.EXPIRED_ALERT, True)
	]
	assert unknown.callback_query.edits[-1][0] == notice_callback.EXPIRED_TEXT

	monkeypatch.setattr(notice_module, "CONFIRM_TTL_SECONDS", -1)
	token = make_token(admin_id=42)
	expired = FakeCallbackUpdate(f"ncy;{token}")
	run(confirm_cb(expired, context))
	assert expired.callback_query.answers == [
		(notice_callback.EXPIRED_ALERT, True)
	]
	assert notice_module.get_pending_notice(token) is None
	assert context.bot.attempts == []


def test_confirmation_reply_failure_discards_pending(monkeypatch) -> None:
	_, context = patch(monkeypatch)
	update = FakeUpdate("/notice 公告")
	update.effective_message.fail_reply = True

	with pytest.raises(RuntimeError):
		run(notice_module.notice(update, context))

	assert notice_module._pending_notices == {}


@pytest.mark.parametrize(
	("text", "expected"),
	[
		("/notice 第一行\n第二行", "第一行\n第二行"),
		("/notice@AnyBot 带机器人后缀", "带机器人后缀"),
		("/notice", ""),
		("/notice   ", ""),
		("普通文本", ""),
		("", ""),
	],
)
def test_parse_notice_text(text: str, expected: str) -> None:
	assert notice_module.parse_notice_text(
		SimpleNamespace(text=text)) == expected


@pytest.mark.parametrize(
	("chat_type", "expected"),
	[
		("private", "private"),
		("group", "group"),
		("supergroup", "group"),
	],
)
def test_track_user_remembers_with_chat_type(
		monkeypatch, chat_type: str, expected: str) -> None:
	calls: list[tuple] = []

	class Store:
		def remember(self, user_id, name="", username="", user_type="private"):
			calls.append((user_id, name, username, user_type))
			return True

	monkeypatch.setattr(notice_module, "get_bot_users", lambda: Store())
	update = FakeUpdate(
		"你好",
		user=FakeUser(user_id=7, first_name="张", last_name="三", username="Zhang"),
		chat_type=chat_type)

	run(notice_module.track_user(update, FakeContext()))

	assert calls == [("7", "张 三", "Zhang", expected)]


def test_track_user_ignores_channel_bot_and_missing_user(monkeypatch) -> None:
	calls: list[tuple] = []

	class Store:
		def remember(self, *args):
			calls.append(args)
			return True

	monkeypatch.setattr(notice_module, "get_bot_users", lambda: Store())

	run(notice_module.track_user(
		FakeUpdate("hi", chat_type="channel"), FakeContext()))
	run(notice_module.track_user(
		FakeUpdate("hi", user=FakeUser(is_bot=True)), FakeContext()))
	run(notice_module.track_user(
		SimpleNamespace(effective_user=None, effective_chat=FakeChat()),
		FakeContext()))

	assert calls == []


def test_remember_user_passes_type(monkeypatch) -> None:
	calls: list[tuple] = []

	class Store:
		def remember(self, *args):
			calls.append(args)
			return True

	monkeypatch.setattr(notice_module, "get_bot_users", lambda: Store())

	assert notice_module.remember_user(FakeUser(user_id=7), "group") is True
	assert calls == [("7", "管理 员", "Admin", "group")]


def test_remember_user_swallows_store_errors(monkeypatch) -> None:
	def boom():
		raise RuntimeError("storage broken")

	monkeypatch.setattr(notice_module, "get_bot_users", boom)

	assert notice_module.remember_user(FakeUser(user_id=7)) is False

