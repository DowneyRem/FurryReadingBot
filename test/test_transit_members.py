"""storage.transit_members：中转频道成员名册。

Bot API 不能列出频道全体成员，`/promote` 只能遍历这里累积的名单；
所以「进群写入、退群删除、重复写入保留首次时间」是功能正确性的前提。

运行（在项目根目录）:
	python -m pytest test/test_transit_members.py -q
"""

from __future__ import annotations

from storage.transit_members import TransitMemberStore


def make_store(tmp_path) -> TransitMemberStore:
	return TransitMemberStore(tmp_path / "transit_members.json")


def test_remember_and_list(tmp_path) -> None:
	store = make_store(tmp_path)

	store.remember(42, "新 管理")
	store.remember("43", "另一位")

	assert store.user_ids() == ["42", "43"]


def test_remember_keeps_first_joined_at(tmp_path) -> None:
	"""重复记录（比如先入群、后来发 /promote）只刷新名字，不改首次时间。"""
	store = make_store(tmp_path)
	store.remember(42, "旧名字")
	first = store.member(42)["joined_at"]

	store.remember(42, "新名字")

	assert store.member(42)["name"] == "新名字"
	assert store.member(42)["joined_at"] == first


def test_remember_keeps_previous_name_when_blank(tmp_path) -> None:
	store = make_store(tmp_path)
	store.remember(42, "有名字")

	store.remember(42)

	assert store.member(42)["name"] == "有名字"


def test_remember_ignores_non_numeric_id(tmp_path) -> None:
	store = make_store(tmp_path)

	store.remember("@channel", "频道")

	assert store.user_ids() == []


def test_forget_removes_member(tmp_path) -> None:
	store = make_store(tmp_path)
	store.remember(42, "A")

	assert store.forget(42) is True
	assert store.user_ids() == []
	assert store.forget(42) is False


def test_remember_many_adds_missing_ids_once(tmp_path) -> None:
	"""批量记管理员：只补缺失的 ID，已有条目的名字不被覆盖。"""
	store = make_store(tmp_path)
	store.remember(42, "有名字")

	added = store.remember_many({42, 43})

	assert added == 1
	assert store.member(42)["name"] == "有名字"
	assert store.member(43)["name"] == ""
	assert store.user_ids() == ["42", "43"]


def test_remember_many_ignores_invalid_ids(tmp_path) -> None:
	store = make_store(tmp_path)

	assert store.remember_many({"@channel", ""}) == 0
	assert store.user_ids() == []


def test_member_returns_none_for_unknown(tmp_path) -> None:
	assert make_store(tmp_path).member(404) is None


def test_persists_across_instances(tmp_path) -> None:
	"""写盘走 JsonStore：换一个实例（等于重启进程）还能读到。"""
	path = tmp_path / "transit_members.json"
	TransitMemberStore(path).remember(42, "A")

	reloaded = TransitMemberStore(path)

	assert reloaded.user_ids() == ["42"]
	assert reloaded.member("42")["name"] == "A"
