"""handlers.callbacks.review：审核回执、申请人通知与 ReviewService 接线。

运行（在项目根目录）:
	python -m pytest test/test_review.py -q
"""

from __future__ import annotations

import asyncio

from handlers.callbacks import review as review_handler
from handlers.callbacks.review import (
	applicant_text,
	receipt_text,
	review_application,
)
from handlers.telegram.transit import transit_author_caption
from policy.admin import AdminDecision
from services.review_service import ReviewResult
from utils.json import JsonDict


RECORD = JsonDict(
	author_id="42",
	author_name="作者",
	user_id="1",
	user_name="Alice",
	status="pending",
)


def run(coro):
	return asyncio.run(coro)


class FakeUser:
	id = 9
	first_name = "Admin"
	last_name = "User"


class NoLastNameUser:
	"""Telegram 允许用户不设姓：last_name 为 None，不能拼出「Admin None」。"""

	id = 9
	first_name = "Admin"
	last_name = None


class FakeQuery:
	def __init__(self) -> None:
		self.answers: list[tuple[str | None, bool]] = []

	async def answer(self, text=None, show_alert=False):
		self.answers.append((text, show_alert))


class FakeUpdate:
	def __init__(self) -> None:
		self.effective_user = FakeUser()
		self.callback_query = FakeQuery()


class FakeContext:
	bot = object()


class FakeAdminPolicy:
	def __init__(self, allowed: bool) -> None:
		self.allowed = allowed

	async def check(self, user_id):
		status = "administrator" if self.allowed else "member"
		return AdminDecision(str(user_id), self.allowed, status)


class FakeService:
	def __init__(self, result: ReviewResult) -> None:
		self.result = result
		self.called: dict | None = None

	def review(self, author_id, decision, *, reviewer_id, reviewer_name):
		self.called = {
			"author_id": author_id,
			"decision": decision,
			"reviewer_id": reviewer_id,
			"reviewer_name": reviewer_name,
		}
		return self.result


def patch_review(
		monkeypatch, result: ReviewResult, *, admin: bool = True):
	service = FakeService(result)
	monkeypatch.setattr(review_handler, "ReviewService", lambda: service)
	monkeypatch.setattr(
		review_handler, "transit_admin_policy",
		lambda bot: FakeAdminPolicy(admin))
	closed: list[str] = []
	notified: list[tuple[JsonDict, str]] = []

	async def fake_close(update, context, text, *, reply_markup=None):
		closed.append(text)

	async def fake_notify(context, record, text):
		notified.append((record, text))

	monkeypatch.setattr(review_handler, "close_transit_message", fake_close)
	monkeypatch.setattr(review_handler, "notify_applicant", fake_notify)
	return service, closed, notified


def test_applicant_text_approve() -> None:
	text = applicant_text(RECORD, approve=True)
	assert "已通过" in text
	assert "作者" in text
	assert "重新发送链接" in text


def test_applicant_text_rejected() -> None:
	text = applicant_text(RECORD, approve=False)
	assert "未通过" in text
	assert "如有疑问" in text


def test_receipt_text_rejected() -> None:
	text = receipt_text(
		ReviewResult("rejected", "42", "作者", "pending", RECORD),
		FakeUser(),
	)
	assert "❌ 拒绝" in text


def test_receipt_text_approved() -> None:
	text = receipt_text(
		ReviewResult("approved", "42", "作者", "pending", RECORD),
		FakeUser(),
	)
	assert "🐺 #兽人作者申请已通过" in text
	assert "✅ 通过：作者（#a42）" in text
	assert "🈸 申请：Alice（#u1）" in text
	assert "👤 审核：Admin User" in text


def test_receipt_text_without_last_name() -> None:
	"""没设姓的用户：审核回执不能出现「Admin None」或多余空格。"""
	text = receipt_text(
		ReviewResult("approved", "42", "作者", "pending", RECORD),
		NoLastNameUser(),
	)
	assert "None" not in text
	assert "👤 审核：Admin（#u9）" in text


class FakeBot:
	"""自动核验的审核人：Telegram Bot 自己（没有 last_name）。"""

	id = 123
	first_name = "Furry Reading Bot"
	username = "furry_reading_bot"


def test_receipt_text_auto_approved_uses_bot_id_with_u_prefix() -> None:
	text = receipt_text(
		ReviewResult("approved", "42", "作者", "pending", RECORD),
		FakeBot(),
	)
	assert "🐺 #兽人作者申请已通过" in text
	assert "👤 审核：Furry Reading Bot（#u123）" in text
	assert "（#123）" not in text


def test_review_application_reviewer_name_without_last_name(monkeypatch) -> None:
	service, _, _ = patch_review(
		monkeypatch,
		ReviewResult("rejected", "42", "作者", "pending", RECORD),
	)
	update = FakeUpdate()
	update.effective_user = NoLastNameUser()

	run(review_application(
		update, FakeContext(), data="rfn;42", decision="reject"))

	assert service.called is not None
	assert service.called["reviewer_name"] == "Admin"


def test_transit_author_caption_uses_author_metadata() -> None:
	record = JsonDict(
		author_id="42", author_name="作者",
		link="https://linpx.ink/pixiv/user/42",
		user_id="1", user_name="Alice", count=2)

	text = transit_author_caption(record)
	assert "🐺 #兽人作者申请" in text
	assert "👤 作者名称：作者（#a42）" in text
	assert "🏡 主页链接：https://linpx.ink/pixiv/user/42" in text
	assert "🈸 申请用户：Alice（#u1）" in text
	assert "🔢 申请次数：2" in text


def test_review_application_approved(monkeypatch) -> None:
	service, closed, notified = patch_review(
		monkeypatch,
		ReviewResult("approved", "42", "作者", "pending", RECORD),
	)

	run(review_application(
		FakeUpdate(), FakeContext(), data="rfy;42", decision="approve"))

	assert service.called is not None
	assert service.called["author_id"] == "42"
	assert service.called["decision"] == "approve"
	assert service.called["reviewer_id"] == 9
	assert "✅ 通过" in closed[0]
	assert len(notified) == 1
	assert "已通过" in notified[0][1]


def test_review_application_passes_decision_through(monkeypatch) -> None:
	"""回归：管理员判定结果不能覆盖 handler 传入的审核决定。"""
	for decision in ("approve", "reject"):
		service, closed, _ = patch_review(
			monkeypatch,
			ReviewResult("rejected", "42", "作者", "pending", RECORD),
		)

		run(review_application(
			FakeUpdate(), FakeContext(), data="rfn;42", decision=decision))

		assert service.called is not None
		assert service.called["decision"] == decision
		assert closed


def test_review_application_missing(monkeypatch) -> None:
	_, closed, notified = patch_review(
		monkeypatch, ReviewResult("missing", "404"))

	run(review_application(
		FakeUpdate(), FakeContext(), data="rfy;404", decision="approve"))

	assert "申请记录不存在" in closed[0]
	assert notified == []


def test_review_application_already_processed(monkeypatch) -> None:
	_, closed, notified = patch_review(
		monkeypatch,
		ReviewResult(
			"already_processed", "42", "作者", "approved", RECORD),
	)

	run(review_application(
		FakeUpdate(), FakeContext(), data="rfy;42", decision="approve"))

	assert "该申请已处理" in closed[0]
	assert notified == []


def test_review_application_requires_admin(monkeypatch) -> None:
	"""非管理员点核验按钮：只弹窗提示，卡片必须留着给真正的管理员处理。"""
	service, closed, notified = patch_review(
		monkeypatch,
		ReviewResult("approved", "42", "作者", "pending", RECORD),
		admin=False,
	)
	update = FakeUpdate()

	run(review_application(
		update, FakeContext(), data="rfy;42", decision="approve"))

	assert service.called is None
	assert closed == []
	assert notified == []
	text, show_alert = update.callback_query.answers[0]
	assert show_alert and "仅中转频道管理员" in text


def test_review_application_invalid_data(monkeypatch) -> None:
	_, closed, _ = patch_review(
		monkeypatch, ReviewResult("missing", ""))

	run(review_application(
		FakeUpdate(), FakeContext(), data="rfy", decision="approve"))

	assert "申请参数不完整" in closed[0]


def test_review_keyboard_has_no_blacklist_button() -> None:
	"""核验卡片只裁决申请是否通过，不裁决作者：拉黑不能出现在这里。"""
	from keyboards import review_furry_keyboard

	buttons = [
		button.callback_data
		for row in review_furry_keyboard("42").inline_keyboard
		for button in row
	]
	assert "rfy;42" in buttons
	assert "rfn;42" in buttons
	assert "afb;42" not in buttons
