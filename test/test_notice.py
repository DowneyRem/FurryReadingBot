"""handlers.notice：`/notice` 的管理员校验、正文解析与群发结果。

产品语义：

	非中转频道管理员 → 拒绝，不读取用户名单、不发消息
	管理员无正文     → 回用法
	管理员有正文     → 逐个私聊发送，结果合并成一条回执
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


def run(coro):
	return asyncio.run(coro)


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

	async def reply_text(self, text: str, **kwargs):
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

	def user_ids(self) -> list[str]:
		self.accesses += 1
		return list(self.ids)


def patch(
		monkeypatch, *, admin: bool = True,
		user_ids: tuple[str, ...] = ("42", "43"),
		bot: FakeBot | None = None) -> tuple[FakeStore, FakeContext]:
	"""替换管理员判定、用户名单与发送间隔；返回假名单与假 context。"""
	store = FakeStore(user_ids)
	monkeypatch.setattr(
		notice_module, "transit_admin_policy",
		lambda _bot: FakeAdminPolicy(admin, "administrator" if admin else "member"))
	monkeypatch.setattr(notice_module, "get_bot_users", lambda: store)
	monkeypatch.setattr(notice_module, "NOTICE_INTERVAL_SECONDS", 0)
	return store, FakeContext(bot or FakeBot())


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


def test_broadcast_to_all_users_and_edit_report(monkeypatch) -> None:
	_, context = patch(monkeypatch, user_ids=("42", "43"))
	update = FakeUpdate("/notice 维护公告\n今晚停服维护")

	run(notice_module.notice(update, context))

	assert [chat_id for chat_id, _, _ in context.bot.attempts] == [42, 43]
	for _, text, kwargs in context.bot.attempts:
		assert text == "维护公告\n今晚停服维护"
		assert kwargs["disable_web_page_preview"] is True
	assert update.effective_message.replies[0][0] == notice_module.SENDING.format(
		total=2)
	report, _ = update.effective_message.notice.edits[-1]
	assert report == notice_module.SENT.format(ok=2, failed=0, total=2)


def test_broadcast_continues_after_expected_failures(monkeypatch) -> None:
	bot = FakeBot(errors={
		43: Forbidden("bot was blocked by the user"),
		44: BadRequest("chat not found"),
		45: RuntimeError("unexpected"),
	})
	_, context = patch(
		monkeypatch, user_ids=("42", "43", "44", "45"), bot=bot)
	update = FakeUpdate("/notice 公告")

	run(notice_module.notice(update, context))

	assert [chat_id for chat_id, _, _ in bot.attempts] == [42, 43, 44, 45]
	report, _ = update.effective_message.notice.edits[-1]
	assert report == notice_module.SENT.format(ok=1, failed=3, total=4)


def test_retry_after_retries_once_then_succeeds(monkeypatch) -> None:
	bot = FakeBot(retry_once={42: RetryAfter(0)})
	_, context = patch(monkeypatch, user_ids=("42",), bot=bot)
	update = FakeUpdate("/notice 公告")

	run(notice_module.notice(update, context))

	assert [chat_id for chat_id, _, _ in bot.attempts] == [42, 42]
	report, _ = update.effective_message.notice.edits[-1]
	assert report == notice_module.SENT.format(ok=1, failed=0, total=1)


def test_retry_after_twice_gives_up(monkeypatch) -> None:
	bot = FakeBot(errors={42: RetryAfter(0)})
	_, context = patch(monkeypatch, user_ids=("42",), bot=bot)
	update = FakeUpdate("/notice 公告")

	run(notice_module.notice(update, context))

	assert [chat_id for chat_id, _, _ in bot.attempts] == [42, 42]
	report, _ = update.effective_message.notice.edits[-1]
	assert report == notice_module.SENT.format(ok=0, failed=1, total=1)


def test_edit_failure_falls_back_to_new_reply(monkeypatch) -> None:
	_, context = patch(monkeypatch, user_ids=("42",))
	update = FakeUpdate("/notice 公告")
	update.effective_message.notice.fail = True

	run(notice_module.notice(update, context))

	assert update.effective_message.replies[-1][0] == notice_module.SENT.format(
		ok=1, failed=0, total=1)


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


def test_track_user_remembers_private_user(monkeypatch) -> None:
	calls: list[tuple] = []

	class Store:
		def remember(self, user_id, name="", username=""):
			calls.append((user_id, name, username))
			return True

	monkeypatch.setattr(notice_module, "get_bot_users", lambda: Store())
	update = FakeUpdate(
		"你好",
		user=FakeUser(user_id=7, first_name="张", last_name="三", username="Zhang"))

	run(notice_module.track_user(update, FakeContext()))

	assert calls == [("7", "张 三", "Zhang")]


def test_track_user_ignores_group_bot_and_missing_user(monkeypatch) -> None:
	calls: list[tuple] = []

	class Store:
		def remember(self, *args):
			calls.append(args)
			return True

	monkeypatch.setattr(notice_module, "get_bot_users", lambda: Store())

	run(notice_module.track_user(
		FakeUpdate("hi", chat_type="supergroup"), FakeContext()))
	run(notice_module.track_user(
		FakeUpdate("hi", user=FakeUser(is_bot=True)), FakeContext()))
	run(notice_module.track_user(
		SimpleNamespace(effective_user=None, effective_chat=FakeChat()),
		FakeContext()))

	assert calls == []


def test_remember_user_swallows_store_errors(monkeypatch) -> None:
	def boom():
		raise RuntimeError("storage broken")

	monkeypatch.setattr(notice_module, "get_bot_users", boom)

	assert notice_module.remember_user(FakeUser(user_id=7)) is False

