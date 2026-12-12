"""handlers.callbacks.apply：callback_data 解析、申请文案、af / afy 分支。

运行（在项目根目录）:
	python -m pytest test/test_apply.py -q

说明：不依赖 pytest-asyncio，异步用例统一用 asyncio.run 驱动。
"""

from __future__ import annotations

import asyncio

import pytest

from handlers.callbacks import apply as apply_handler
from handlers.callbacks.apply import (
	_blocked_text,
	_link_from_data,
	apply_notice,
	cooldown_text,
)
from services.apply_service import (
	ApplyInspection,
	ApplyInvalidLinkError,
	ApplySubmission,
)
from services.review_service import ReviewResult
from utils.json import JsonDict


AUTHOR_LINK = "https://linpx.ink/pixiv/user/42"


def run(coro):
	return asyncio.run(coro)


def test_link_from_data() -> None:
	assert _link_from_data(f"af;{AUTHOR_LINK}") == AUTHOR_LINK
	assert _link_from_data(f"afy;{AUTHOR_LINK}") == AUTHOR_LINK


def test_link_from_data_incomplete() -> None:
	with pytest.raises(ApplyInvalidLinkError):
		_link_from_data("af")
	with pytest.raises(ApplyInvalidLinkError):
		_link_from_data("afy;")


def test_link_from_data_keeps_url_colons_and_query() -> None:
	link = "https://linpx.ink/pn/18012577?id=1"
	assert _link_from_data(f"af;{link}") == link


def test_apply_notice() -> None:
	text = apply_notice("某作者", "123")
	assert "某作者" in text
	assert "123" in text
	# 必须明确告知后果：可能被分享、可投诉下架、需人工核验
	assert "分享" in text
	assert "下架" in text
	assert "核验" in text
	assert "确认发起申请吗" in text


def test_blocked_text() -> None:
	black = _blocked_text("blacklisted", "某作者")
	furry = _blocked_text("already_furry", "某作者")
	assert "禁止" in black
	assert "无需申请" in furry
	assert _blocked_text("needs_confirm", "某作者") == ""


class FakeUser:
	id = 42
	first_name = "Alice"
	last_name = "Wang"


class NoLastNameUser:
	"""Telegram 允许用户不设姓：last_name 为 None，不能拼出「Alice None」。"""

	id = 42
	first_name = "Alice"
	last_name = None


class FakeUpdate:
	def __init__(self) -> None:
		self.effective_user = FakeUser()


class FakeBot:
	id = 123
	first_name = "Furry Reading Bot"
	username = "furry_reading_bot"


class FakeContext:
	bot = FakeBot()


class FakeService:
	def __init__(self, *, inspection=None, submission=None) -> None:
		self.inspection = inspection
		self.submission = submission
		self.inspected: str | None = None
		self.submitted: dict | None = None

	async def inspect(self, link: str):
		self.inspected = link
		return self.inspection

	async def submit(
			self, link: str, *, user_id, user_name, send_transit=None,
			auto_reviewer_id=None, auto_reviewer_name=""):
		self.submitted = {
			"link": link,
			"user_id": user_id,
			"user_name": user_name,
			"send_transit": send_transit,
			"auto_reviewer_id": auto_reviewer_id,
			"auto_reviewer_name": auto_reviewer_name,
		}
		return self.submission


def patch_handler(monkeypatch, *, inspection=None, submission=None):
	service = FakeService(
		inspection=inspection,
		submission=submission or ApplySubmission(
			status="submitted",
			author_id="42",
			author_name="作者",
			link=AUTHOR_LINK,
			transit_sent=True,
		),
	)
	monkeypatch.setattr(apply_handler, "ApplyService", lambda: service)
	captured: list[dict] = []

	async def fake_edit(update, context, text, *, reply_markup=None):
		captured.append({"text": text, "markup": reply_markup})

	monkeypatch.setattr(apply_handler, "edit_or_reply", fake_edit)
	return service, captured


def test_apply_furry_shows_notice(monkeypatch) -> None:
	service, captured = patch_handler(
		monkeypatch,
		inspection=ApplyInspection(
			"needs_confirm", "42", "作者", AUTHOR_LINK),
	)

	run(apply_handler.apply_furry(
		FakeUpdate(), FakeContext(), data=f"af;{AUTHOR_LINK}"))

	assert service.inspected == AUTHOR_LINK
	assert captured[0]["text"] == apply_notice("作者", "42")
	assert captured[0]["markup"] is not None


def test_apply_furry_pending(monkeypatch) -> None:
	_, captured = patch_handler(
		monkeypatch,
		inspection=ApplyInspection("pending", "42", "已有", AUTHOR_LINK),
	)

	run(apply_handler.apply_furry(
		FakeUpdate(), FakeContext(), data=f"af;{AUTHOR_LINK}"))

	assert "已在审核中" in captured[0]["text"]
	assert captured[0]["markup"] is None


def test_apply_furry_blacklisted(monkeypatch) -> None:
	_, captured = patch_handler(
		monkeypatch,
		inspection=ApplyInspection("blacklisted", "42", "黑名单作者", AUTHOR_LINK),
	)

	run(apply_handler.apply_furry(
		FakeUpdate(), FakeContext(), data=f"af;{AUTHOR_LINK}"))

	assert "禁止" in captured[0]["text"]
	assert captured[0]["markup"] is None


def test_apply_furry_confirm_submits(monkeypatch) -> None:
	service, captured = patch_handler(monkeypatch)

	run(apply_handler.apply_furry_confirm(
		FakeUpdate(), FakeContext(), data=f"afy;{AUTHOR_LINK}"))

	assert captured[0]["text"] == "正在提交申请，请稍候……"
	assert "已提交" in captured[-1]["text"]
	assert "作者" in captured[-1]["text"]
	assert service.submitted is not None
	assert service.submitted["user_id"] == 42
	assert service.submitted["user_name"] == "Alice Wang"


def test_apply_furry_confirm_without_last_name(monkeypatch) -> None:
	"""没设姓的用户：申请记录里不能出现「Alice None」。"""
	service, _ = patch_handler(monkeypatch)
	update = FakeUpdate()
	update.effective_user = NoLastNameUser()

	run(apply_handler.apply_furry_confirm(
		update, FakeContext(), data=f"afy;{AUTHOR_LINK}"))

	assert service.submitted is not None
	assert service.submitted["user_name"] == "Alice"


def test_transit_sender_auto_approved_uses_bot_receipt(monkeypatch) -> None:
	"""自动通过：中转频道发审核回执，审核人是 Bot，同样用 #u 前缀。"""
	record = JsonDict(
		author_id="42", author_name="作者",
		user_id="1", user_name="Alice", status="approved")
	review = ReviewResult("approved", "42", "作者", "pending", record)
	messages: list[str] = []

	async def fake_receipt(context, text, *, reply_markup=None, parse_mode=None):
		messages.append(text)
		return True

	async def fail_card(*args, **kwargs):
		raise AssertionError("自动通过不应再发人工核验卡片")

	monkeypatch.setattr(apply_handler, "send_transit_message", fake_receipt)
	monkeypatch.setattr(apply_handler, "send_to_transit", fail_card)

	sent = run(apply_handler._transit_sender(object(), FakeContext())(record, review))

	assert sent is True
	assert len(messages) == 1
	assert "🐺 #兽人作者申请已通过" in messages[0]
	assert "👤 审核：Furry Reading Bot（#u123）" in messages[0]
	assert "🈸 申请：Alice（#u1）" in messages[0]


def test_transit_sender_without_review_uses_manual_card(monkeypatch) -> None:
	"""未命中兽人标签：仍走原有卡片，交给管理员 rfy / rfn。"""
	record = JsonDict(author_id="42", author_name="作者")
	cards: list[object] = []

	async def fake_card(update, context, item):
		cards.append(item)
		return True

	async def fail_receipt(*args, **kwargs):
		raise AssertionError("未命中标签不应发自动审核回执")

	monkeypatch.setattr(apply_handler, "send_to_transit", fake_card)
	monkeypatch.setattr(apply_handler, "send_transit_message", fail_receipt)

	sent = run(apply_handler._transit_sender(object(), FakeContext())(record, None))

	assert sent is True
	assert cards == [record]


def test_apply_furry_confirm_auto_approved(monkeypatch) -> None:
	"""系列标签命中兽人：提交后直接告知已自动通过，不再让用户等管理员。"""
	_, captured = patch_handler(
		monkeypatch,
		submission=ApplySubmission(
			status="auto_approved",
			author_id="42",
			author_name="作者",
			link=AUTHOR_LINK,
			transit_sent=True,
		),
	)

	run(apply_handler.apply_furry_confirm(
		FakeUpdate(), FakeContext(), data=f"afy;{AUTHOR_LINK}"))

	assert "已自动通过兽人作者申请" in captured[-1]["text"]
	assert "#a42" in captured[-1]["text"]
	assert "现在可以下载、分享该作者的小说了" in captured[-1]["text"]
	assert "管理员核验后" not in captured[-1]["text"]


def test_apply_furry_confirm_auto_approved_reports_transit_failure(monkeypatch) -> None:
	_, captured = patch_handler(
		monkeypatch,
		submission=ApplySubmission(
			status="auto_approved",
			author_id="42",
			author_name="作者",
			link=AUTHOR_LINK,
			transit_sent=False,
		),
	)

	run(apply_handler.apply_furry_confirm(
		FakeUpdate(), FakeContext(), data=f"afy;{AUTHOR_LINK}"))

	assert "中转频道通知发送失败" in captured[-1]["text"]


def test_apply_furry_confirm_pending(monkeypatch) -> None:
	service, captured = patch_handler(
		monkeypatch,
		submission=ApplySubmission(
			status="pending",
			author_id="42",
			author_name="作者",
			link=AUTHOR_LINK,
		),
	)

	run(apply_handler.apply_furry_confirm(
		FakeUpdate(), FakeContext(), data=f"afy;{AUTHOR_LINK}"))

	assert service.submitted is not None
	assert "请勿重复提交" in captured[-1]["text"]


def test_apply_furry_confirm_invalid_data(monkeypatch) -> None:
	service, captured = patch_handler(monkeypatch)

	run(apply_handler.apply_furry_confirm(
		FakeUpdate(), FakeContext(), data="afy;"))

	assert "无法从链接中解析作者 ID" in captured[0]["text"]
	assert service.submitted is None


def test_apply_furry_cooldown(monkeypatch) -> None:
	"""1 天内已经申请过：af 直接告知还要等多久，不给确认按钮。"""
	_, captured = patch_handler(
		monkeypatch,
		inspection=ApplyInspection(
			"cooldown", "42", "作者", AUTHOR_LINK, None, 3600.0),
	)

	run(apply_handler.apply_furry(
		FakeUpdate(), FakeContext(), data=f"af;{AUTHOR_LINK}"))

	assert "1 天内只能申请一次" in captured[0]["text"]
	assert "1 小时后可再次申请" in captured[0]["text"]
	assert captured[0]["markup"] is None


def test_apply_furry_confirm_cooldown(monkeypatch) -> None:
	"""(确认时撞上冷却：不显示「已提交」)"""
	_, captured = patch_handler(
		monkeypatch,
		submission=ApplySubmission(
			status="cooldown",
			author_id="42",
			author_name="作者",
			link=AUTHOR_LINK,
			remaining_seconds=1800.0,
		),
	)

	run(apply_handler.apply_furry_confirm(
		FakeUpdate(), FakeContext(), data=f"afy;{AUTHOR_LINK}"))

	assert "1 天内只能申请一次" in captured[-1]["text"]
	assert "已提交" not in captured[-1]["text"]


def test_cooldown_text_without_name() -> None:
	"""作者名抓不到时退化成作者 ID，文案仍然完整。"""
	text = cooldown_text("", "42", 60)
	assert "#a42" in text
	assert "1 分钟后可再次申请" in text


if __name__ == "__main__":
	print("请使用 pytest 运行：python -m pytest test/test_apply.py -q")
