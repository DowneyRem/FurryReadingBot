"""storage.transit_members：中转频道成员名册。

Bot API 不能列出频道全体成员，`/promote` 只能遍历这里累积的名单；
所以「进群写入、退群删除、重复写入保留首次时间」是功能正确性的前提。

运行（在项目根目录）:
	python -m pytest test/test_transit_members.py -q
"""

from __future__ import annotations

from types import SimpleNamespace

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


def test_remember_users_adds_names_and_usernames(tmp_path) -> None:
	"""管理员列表入册：名字 / 用户名一起记下来（`/promote @名字` 要用）。"""
	store = make_store(tmp_path)

	added = store.remember_users([
		SimpleNamespace(id=42, first_name="新", last_name="管理", username="Foo"),
		SimpleNamespace(id=43, first_name="", last_name="", username=""),
	])

	assert added == 2
	assert store.member(42)["name"] == "新 管理"
	assert store.member(42)["username"] == "foo"
	assert store.member(43)["name"] == ""


def test_remember_users_keeps_existing_fields(tmp_path) -> None:
	"""已有记录只补空字段，不覆盖已知名字 / 用户名。"""
	store = make_store(tmp_path)
	store.remember(42, "原名", "old")

	store.remember_users([SimpleNamespace(
		id=42, first_name="新名", last_name="", username="NEW")])

	assert store.member(42)["name"] == "原名"
	assert store.member(42)["username"] == "old"


def test_remember_users_ignores_invalid_ids(tmp_path) -> None:
	store = make_store(tmp_path)

	assert store.remember_users([SimpleNamespace(id="@channel")]) == 0
	assert store.user_ids() == []


def test_find_user_id_by_username(tmp_path) -> None:
	"""用户名反查：大小写 / 前导 @ 都不敏感；查不到返回 None。"""
	store = make_store(tmp_path)
	store.remember(42, "A", "@Foo")

	assert store.find_user_id("foo") == "42"
	assert store.find_user_id("@FOO") == "42"
	assert store.find_user_id("ghost") is None
	assert store.find_user_id("") is None


def test_member_returns_none_for_unknown(tmp_path) -> None:
	assert make_store(tmp_path).member(404) is None


def test_persists_across_instances(tmp_path) -> None:
	"""写盘走 JsonStore：换一个实例（等于重启进程）还能读到。"""
	path = tmp_path / "transit_members.json"
	TransitMemberStore(path).remember(42, "A")

	reloaded = TransitMemberStore(path)

	assert reloaded.user_ids() == ["42"]
	assert reloaded.member("42")["name"] == "A"
