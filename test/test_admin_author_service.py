"""AdminAuthorService 单元测试：不依赖 Telegram 独立验证增删名单逻辑。"""

from __future__ import annotations

import asyncio

from services.admin_author_service import AdminAuthorService, BLACK_NOTE, FURRY_NOTE
from services.takedown_service import TakedownResult
from storage import ListManager


def run(coro):
	return asyncio.run(coro)


class FakeAuthor:
	def __init__(self, name: str) -> None:
		self.author_name = name


def test_add_furry_respects_blacklist_and_existing_note(tmp_path) -> None:
	lists = ListManager(tmp_path)
	lists.add_blacklist("1", name="黑名单作者", note="作者本人申请下架")
	lists.add_furrylist("2", name="已有作者", note="兽人阅读")

	async def fake_fetch(link: str):
		return FakeAuthor("新作者")

	service = AdminAuthorService(lists, fetch_fn=fake_fetch)
	batch = run(service.add_furry([
		"https://www.pixiv.net/users/1",
		"https://www.pixiv.net/users/2",
		"https://www.pixiv.net/users/3",
	]))

	assert batch.blacklisted == [("1", "黑名单作者")]
	assert batch.existing == [("2", "已有作者")]
	assert batch.added == [("3", "新作者")]
	assert lists.furrylist.get("2").note == "兽人阅读"
	assert lists.furrylist.get("3").note == FURRY_NOTE
	assert not lists.is_furryauthor("1")


def test_add_black_and_remove_black_with_takedown(tmp_path) -> None:
	lists = ListManager(tmp_path)
	lists.add_furrylist("10", name="作者十", note="兽人作者申请通过")

	async def fake_fetch(link: str):
		return FakeAuthor("作者十")

	async def ok_takedown(author_id: str) -> TakedownResult:
		return TakedownResult(author_id, deleted=2)

	async def failed_takedown(author_id: str) -> TakedownResult:
		return TakedownResult(author_id, failed=1, errors=("err",))

	service = AdminAuthorService(lists, fetch_fn=fake_fetch)
	added = run(service.add_black(
		["https://www.pixiv.net/users/10"],
		takedown=ok_takedown,
	))

	assert len(added.added) == 1
	assert added.added[0].takedown.deleted == 2
	assert not lists.is_furryauthor("10")
	assert lists.blacklist.get("10").note == BLACK_NOTE

	blocked = run(service.remove_black(
		["https://www.pixiv.net/users/10"],
		takedown=failed_takedown,
	))
	assert len(blocked.blocked) == 1
	assert lists.is_blacklisted("10")

	removed = run(service.remove_black(
		["https://www.pixiv.net/users/10"],
		takedown=ok_takedown,
	))
	assert len(removed.removed) == 1
	assert not lists.is_blacklisted("10")


def test_remove_furry_reports_still_blacklisted(tmp_path) -> None:
	lists = ListManager(tmp_path)
	lists.add_furrylist("20", name="双名单作者")
	lists.add_blacklist("20", name="双名单作者")

	service = AdminAuthorService(lists)
	result = service.remove_furry([
		"https://www.pixiv.net/users/20",
		"https://www.pixiv.net/users/21",
	])

	assert result.removed == (("20", "双名单作者"),)
	assert result.missing == (("21", "21"),)
	assert result.still_blacklisted == 1
	assert not lists.is_furryauthor("20")
	assert lists.is_blacklisted("20")
