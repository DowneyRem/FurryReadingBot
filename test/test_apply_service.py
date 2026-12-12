"""ApplyService：申请检查、重复待审、写入记录与送审编排。

运行（在项目根目录）:
	python -m pytest test/test_apply_service.py -q

说明：不依赖 pytest-asyncio，异步用例统一用 asyncio.run 驱动。
"""

from __future__ import annotations

import asyncio

import pytest

from services.apply_service import (
	ApplyService,
	ApplyInvalidLinkError,
)
from services.review_service import ReviewResult
from sources.tags import canonicalize_tags
from storage.furry_request import FurryRequestStore
from utils.json import JsonDict


AUTHOR_LINK = "https://linpx.ink/pixiv/user/42"


def run(coro):
	return asyncio.run(coro)


class FakeList:
	def __init__(self, names: dict[str, str] | None = None) -> None:
		self.names = names or {}

	def get_name(self, author_id: str) -> str:
		return self.names.get(str(author_id), "")


class FakeListManager:
	def __init__(self, *, black=(), furry=()) -> None:
		self.black = {str(x) for x in black}
		self.furry = {str(x) for x in furry}
		self.blacklist = FakeList({x: f"黑名单{x}" for x in self.black})
		self.furrylist = FakeList({x: f"兽人{x}" for x in self.furry})
		self.calls: list[tuple[str, str, str, str]] = []

	def is_blacklisted(self, author_id: str) -> bool:
		return str(author_id) in self.black

	def is_furryauthor(self, author_id: str) -> bool:
		return str(author_id) in self.furry

	def add_furrylist(self, author_id, name: str = "", note: str = "") -> None:
		self.calls.append(("furry", str(author_id), name, note))
		self.furry.add(str(author_id))


class FailingFurryListManager(FakeListManager):
	def add_furrylist(self, author_id, name: str = "", note: str = "") -> None:
		raise RuntimeError("list write failed")


class FakeAuthor:
	def __init__(self, author_name: str = "作者", tags=()) -> None:
		self.author_name = author_name
		# 和真实 Author 一样：入口即规范化，后续判定只认规范名
		self.tags = canonicalize_tags(tags)


class FakeReviewService:
	"""返回预设审核结果，用来覆盖「并发提交时另一个请求已通过」的分支。"""

	def __init__(self, result: ReviewResult) -> None:
		self.result = result

	def review(self, author_id, decision, *, reviewer_id=None, reviewer_name=""):
		return self.result


def make_service(
	tmp_path,
	*,
	black=(),
	furry=(),
	fetch_name: str = "作者",
	fetch_tags=(),
	fetch_calls: list[str] | None = None,
	latest_tags=(),
	latest_calls: list[str] | None = None,
	latest_fetch_fn=None,
	cooldown_hours: float | None = None,
	manager=None,
	review_service=None,
):
	store = FurryRequestStore(
		path=tmp_path / "furry_request.json",
		apply_cooldown_hours=cooldown_hours,
	)

	async def fake_fetch(link: str) -> FakeAuthor:
		if fetch_calls is not None:
			fetch_calls.append(link)
		return FakeAuthor(fetch_name, fetch_tags)

	async def fake_latest(link: str) -> FakeAuthor:
		if latest_calls is not None:
			latest_calls.append(link)
		return FakeAuthor(fetch_name, latest_tags)

	service = ApplyService(
		furry_requests=store,
		list_manager=manager or FakeListManager(black=black, furry=furry),
		review_service=review_service,
		fetch_fn=fake_fetch,
		latest_fetch_fn=latest_fetch_fn or fake_latest,
	)
	return service, store


def test_inspect_needs_confirm(tmp_path) -> None:
	fetch_calls: list[str] = []
	service, _ = make_service(tmp_path, fetch_calls=fetch_calls)

	result = run(service.inspect(AUTHOR_LINK))

	assert result.status == "needs_confirm"
	assert result.author_id == "42"
	assert result.author_name == "作者"
	assert result.link == AUTHOR_LINK
	assert result.record is None
	assert fetch_calls == [AUTHOR_LINK]


def test_inspect_blacklisted_skips_fetch(tmp_path) -> None:
	fetch_calls: list[str] = []
	service, _ = make_service(
		tmp_path, black={"42"}, fetch_calls=fetch_calls)

	result = run(service.inspect(AUTHOR_LINK))

	assert result.status == "blacklisted"
	assert result.author_name == "黑名单42"
	assert fetch_calls == []


def test_inspect_already_furry_skips_fetch(tmp_path) -> None:
	fetch_calls: list[str] = []
	service, _ = make_service(
		tmp_path, furry={"42"}, fetch_calls=fetch_calls)

	result = run(service.inspect(AUTHOR_LINK))

	assert result.status == "already_furry"
	assert result.author_name == "兽人42"
	assert fetch_calls == []


def test_inspect_pending_skips_fetch(tmp_path) -> None:
	service, store = make_service(tmp_path)
	store.submit(
		"42", author_name="已有", link=AUTHOR_LINK,
		user_id=1, user_name="Alice")

	fetch_calls: list[str] = []
	service, _ = make_service(
		tmp_path, fetch_calls=fetch_calls)
	result = run(service.inspect(AUTHOR_LINK))

	assert result.status == "pending"
	assert result.author_name == "已有"
	assert result.record is not None
	assert fetch_calls == []


def test_submit_creates_record_and_sends_transit(tmp_path) -> None:
	service, store = make_service(tmp_path)
	sent = []

	async def send_transit(record, review=None) -> bool:
		sent.append(record)
		return True

	result = run(service.submit(
		AUTHOR_LINK, user_id=42, user_name="Alice",
		send_transit=send_transit))

	assert result.status == "submitted"
	assert result.author_id == "42"
	assert result.author_name == "作者"
	assert result.transit_sent is True
	assert result.record is not None
	assert result.record.count == 1
	assert len(sent) == 1

	record = store.get("42")
	assert record is not None
	assert record.status == FurryRequestStore.STATUS_PENDING
	assert record.user_id == "42"
	assert record.user_name == "Alice"


def test_submit_pending_does_not_duplicate(tmp_path) -> None:
	service, store = make_service(tmp_path)
	sent = []

	async def send_transit(record, review=None) -> bool:
		sent.append(record)
		return True

	first = run(service.submit(
		AUTHOR_LINK, user_id=1, user_name="A",
		send_transit=send_transit))
	second = run(service.submit(
		AUTHOR_LINK, user_id=2, user_name="B",
		send_transit=send_transit))

	assert first.status == "submitted"
	assert second.status == "pending"
	assert second.record is not None
	assert second.record.count == 1
	assert len(sent) == 1
	assert store.get("42").count == 1


def test_submit_blacklisted_does_not_write(tmp_path) -> None:
	service, store = make_service(tmp_path, black={"42"})
	sent = []

	async def send_transit(record, review=None) -> bool:
		sent.append(record)
		return True

	result = run(service.submit(
		AUTHOR_LINK, user_id=1, user_name="A",
		send_transit=send_transit))

	assert result.status == "blacklisted"
	assert store.get("42") is None
	assert sent == []


def test_submit_transit_failure_keeps_record(tmp_path) -> None:
	service, store = make_service(tmp_path)

	async def send_transit(record, review=None) -> bool:
		raise RuntimeError("boom")

	result = run(service.submit(
		AUTHOR_LINK, user_id=1, user_name="A",
		send_transit=send_transit))

	assert result.status == "submitted"
	assert result.transit_sent is False
	assert store.get("42") is not None


def test_submit_without_transit(tmp_path) -> None:
	service, store = make_service(tmp_path)

	result = run(service.submit(
		AUTHOR_LINK, user_id=1, user_name="A"))

	assert result.status == "submitted"
	assert result.transit_sent is False
	assert store.get("42") is not None


def test_invalid_link_raises(tmp_path) -> None:
	service, _ = make_service(tmp_path)

	with pytest.raises(ApplyInvalidLinkError):
		run(service.inspect("https://linpx.ink/no-id"))
	with pytest.raises(ApplyInvalidLinkError):
		run(service.submit(
			"https://linpx.ink/no-id", user_id=1, user_name="A"))


def test_pending_records(tmp_path) -> None:
	service, _ = make_service(tmp_path)

	run(service.submit(AUTHOR_LINK, user_id=1, user_name="A"))
	records = service.pending_records()

	assert len(records) == 1
	assert records[0].author_id == "42"
	assert records[0].status == FurryRequestStore.STATUS_PENDING


def test_inspect_after_reject_hits_cooldown(tmp_path) -> None:
	"""被拒后 1 天内不能再申请：同一作者 1 天只能申请一次。"""
	service, store = make_service(tmp_path)
	run(service.submit(AUTHOR_LINK, user_id=1, user_name="A"))
	store.set_status("42", FurryRequestStore.STATUS_REJECTED)

	fetch_calls: list[str] = []
	service, _ = make_service(tmp_path, fetch_calls=fetch_calls)
	result = run(service.inspect(AUTHOR_LINK))

	assert result.status == "cooldown"
	assert result.author_name == "作者"
	assert 0 < result.remaining_seconds <= 24 * 3600
	# 冷却直接拦下，不必再抓一次来源
	assert fetch_calls == []


def test_submit_after_reject_hits_cooldown(tmp_path) -> None:
	"""冷却期内提交：不写记录、不再送中转。"""
	service, store = make_service(tmp_path)
	sent = []

	async def send_transit(record, review=None) -> bool:
		sent.append(record)
		return True

	run(service.submit(
		AUTHOR_LINK, user_id=1, user_name="A", send_transit=send_transit))
	store.set_status("42", FurryRequestStore.STATUS_REJECTED)

	result = run(service.submit(
		AUTHOR_LINK, user_id=2, user_name="B", send_transit=send_transit))

	assert result.status == "cooldown"
	assert result.remaining_seconds > 0
	assert result.transit_sent is False
	assert len(sent) == 1
	assert store.get("42").count == 1


def test_zero_cooldown_allows_reapply(tmp_path) -> None:
	service, store = make_service(tmp_path, cooldown_hours=0)
	run(service.submit(AUTHOR_LINK, user_id=1, user_name="A"))
	store.set_status("42", FurryRequestStore.STATUS_REJECTED)

	result = run(service.submit(AUTHOR_LINK, user_id=2, user_name="B"))

	assert result.status == "submitted"
	assert store.get("42").count == 2


def test_submit_auto_approves_when_series_tags_contain_furry(tmp_path) -> None:
	"""系列标签命中兽人标签：自动通过、写名单，并送审核回执而不是核验卡片。"""
	service, store = make_service(tmp_path, fetch_tags=("原创", "兽人"))
	sent: list[tuple[object, object]] = []

	async def send_transit(record, review=None) -> bool:
		sent.append((record, review))
		return True

	result = run(service.submit(
		AUTHOR_LINK, user_id=42, user_name="Alice",
		send_transit=send_transit,
		auto_reviewer_id=123, auto_reviewer_name="Furry Reading Bot"))

	assert result.status == "auto_approved"
	assert result.review is not None
	assert result.review.status == "approved"
	assert result.review.record is not None
	assert result.review.record.status == FurryRequestStore.STATUS_APPROVED
	assert result.transit_sent is True
	assert store.get("42").status == FurryRequestStore.STATUS_APPROVED

	manager = service.list_manager
	assert "42" in manager.furry
	assert manager.calls == [
		("furry", "42", "作者", "兽人作者申请通过"),
	]
	# 自动通过时把 ReviewResult 交给 handler，用来渲染 Bot 审核回执
	assert len(sent) == 1
	assert sent[0][0] == result.record
	assert sent[0][1] is result.review


def test_submit_without_furry_tags_stays_pending(tmp_path) -> None:
	"""系列标签没有命中兽人：保持待审核，仍然送原有核验卡片。"""
	service, store = make_service(tmp_path, fetch_tags=("原创",))
	sent: list[tuple[object, object]] = []

	async def send_transit(record, review=None) -> bool:
		sent.append((record, review))
		return True

	result = run(service.submit(
		AUTHOR_LINK, user_id=42, user_name="Alice",
		send_transit=send_transit))

	assert result.status == "submitted"
	assert result.review is None
	assert result.transit_sent is True
	assert store.get("42").status == FurryRequestStore.STATUS_PENDING
	assert service.list_manager.furry == set()
	# review=None 表示走原有「🐺 #兽人作者申请」核验卡片
	assert len(sent) == 1
	assert sent[0][1] is None


def test_submit_auto_approves_from_latest_tags_when_series_miss(tmp_path) -> None:
	"""系列标签未命中：再取最新 3 篇作品标签，命中兽人同样自动通过。"""
	latest_calls: list[str] = []
	service, store = make_service(
		tmp_path, fetch_tags=("原创",), latest_tags=("兽人",),
		latest_calls=latest_calls)
	sent: list[tuple[object, object]] = []

	async def send_transit(record, review=None) -> bool:
		sent.append((record, review))
		return True

	result = run(service.submit(
		AUTHOR_LINK, user_id=42, user_name="Alice",
		send_transit=send_transit,
		auto_reviewer_id=123, auto_reviewer_name="Furry Reading Bot"))

	assert latest_calls == [AUTHOR_LINK]
	assert result.status == "auto_approved"
	assert result.review is not None
	assert result.review.status == "approved"
	assert store.get("42").status == FurryRequestStore.STATUS_APPROVED
	assert service.list_manager.furry == {"42"}
	assert len(sent) == 1
	assert sent[0][1] is result.review


def test_submit_skips_latest_when_series_already_furry(tmp_path) -> None:
	"""系列标签已经命中兽人：不再请求 works/latest。"""
	latest_calls: list[str] = []
	service, _ = make_service(
		tmp_path, fetch_tags=("兽人",), latest_calls=latest_calls)

	result = run(service.submit(
		AUTHOR_LINK, user_id=42, user_name="Alice",
		auto_reviewer_id=123, auto_reviewer_name="Furry Reading Bot"))

	assert latest_calls == []
	assert result.status == "auto_approved"


def test_submit_latest_without_furry_stays_pending(tmp_path) -> None:
	"""系列 + 最新作品标签都没有命中兽人：仍交给管理员人工核验。"""
	latest_calls: list[str] = []
	service, store = make_service(
		tmp_path, fetch_tags=(), latest_tags=("原创",),
		latest_calls=latest_calls)

	result = run(service.submit(AUTHOR_LINK, user_id=42, user_name="Alice"))

	assert latest_calls == [AUTHOR_LINK]
	assert result.status == "submitted"
	assert result.review is None
	assert store.get("42").status == FurryRequestStore.STATUS_PENDING


def test_submit_latest_fetch_failure_falls_back_to_manual(tmp_path) -> None:
	"""works/latest 请求失败：只记日志，申请转人工，不阻断提交。"""
	async def boom(link: str):
		raise RuntimeError("latest boom")

	service, store = make_service(tmp_path, latest_fetch_fn=boom)

	result = run(service.submit(AUTHOR_LINK, user_id=42, user_name="Alice"))

	assert result.status == "submitted"
	assert result.review is None
	assert store.get("42").status == FurryRequestStore.STATUS_PENDING


def test_auto_review_failure_rolls_back_and_falls_back_to_manual(tmp_path) -> None:
	"""名单写盘失败：自动核验回滚为 pending，仍发人工核验卡片。"""
	manager = FailingFurryListManager()
	service, store = make_service(
		tmp_path, fetch_tags=("兽人",), manager=manager)
	sent: list[tuple[object, object]] = []

	async def send_transit(record, review=None) -> bool:
		sent.append((record, review))
		return True

	result = run(service.submit(
		AUTHOR_LINK, user_id=42, user_name="Alice",
		send_transit=send_transit,
		auto_reviewer_id=123, auto_reviewer_name="Furry Reading Bot"))

	assert result.status == "submitted"
	assert result.review is None
	assert store.get("42").status == FurryRequestStore.STATUS_PENDING
	assert manager.furry == set()
	assert len(sent) == 1
	assert sent[0][1] is None


def test_submit_treats_concurrent_approval_as_auto_approved(tmp_path) -> None:
	"""并发提交时另一个请求已经通过：按「已自动通过」出回执，而不是误报拒绝。"""
	record = JsonDict(
		author_id="42", author_name="作者", user_id="1", user_name="Alice",
		status=FurryRequestStore.STATUS_APPROVED)
	review = ReviewResult(
		"already_processed", "42", "作者", "approved", record)
	service, _ = make_service(
		tmp_path, fetch_tags=("兽人",),
		review_service=FakeReviewService(review))
	sent: list[tuple[object, object]] = []

	async def send_transit(item, review_result=None) -> bool:
		sent.append((item, review_result))
		return True

	result = run(service.submit(
		AUTHOR_LINK, user_id=42, user_name="Alice",
		send_transit=send_transit,
		auto_reviewer_id=123, auto_reviewer_name="Furry Reading Bot"))

	assert result.status == "auto_approved"
	assert result.review is not None
	assert result.review.status == "approved"
	assert len(sent) == 1
	assert sent[0][1] is result.review
