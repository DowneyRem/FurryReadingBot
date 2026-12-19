"""storage.bot_users：`/notice` 群发的私聊用户名单。

Bot API 不能列出所有私聊过 Bot 的用户，只能靠中间件累积；存储要能：
忽略非数字 ID、重复记录保留首次时间、无变化不写盘、跨实例持久化。

运行（在项目根目录）:
	python -m pytest test/test_bot_users.py -q
"""

from __future__ import annotations

from storage.bot_users import BotUserStore


def make_store(tmp_path) -> BotUserStore:
	return BotUserStore(tmp_path / "users.json")


def test_remember_and_list_sorted(tmp_path) -> None:
	store = make_store(tmp_path)

	assert store.remember(43, "B") is True
	assert store.remember(42, "A") is True

	assert store.user_ids() == ["42", "43"]


def test_remember_keeps_first_seen_and_updates_fields(tmp_path) -> None:
	store = make_store(tmp_path)
	assert store.remember(42, "旧名字", "@OldName") is True
	first_seen = store.member(42)["first_seen"]

	assert store.remember(42, "新名字", "NewName") is True

	member = store.member(42)
	assert member["name"] == "新名字"
	assert member["username"] == "newname"
	assert member["first_seen"] == first_seen


def test_remember_keeps_previous_fields_when_blank(tmp_path) -> None:
	store = make_store(tmp_path)
	store.remember(42, "有名字", "old")

	assert store.remember(42) is False

	member = store.member(42)
	assert member["name"] == "有名字"
	assert member["username"] == "old"


def test_remember_unchanged_does_not_write(tmp_path) -> None:
	"""同一用户名字 / 用户名没变：返回 False，避免每条更新都写盘。"""
	store = make_store(tmp_path)
	store.remember(42, "A", "a")

	assert store.remember(42, "A", "A") is False


def test_remember_ignores_non_numeric_id(tmp_path) -> None:
	store = make_store(tmp_path)

	assert store.remember("@channel", "频道") is False
	assert store.user_ids() == []


def test_member_returns_none_for_unknown(tmp_path) -> None:
	assert make_store(tmp_path).member(404) is None


def test_persists_across_instances(tmp_path) -> None:
	path = tmp_path / "users.json"
	BotUserStore(path).remember(42, "A", "a")

	reloaded = BotUserStore(path)

	assert reloaded.user_ids() == ["42"]
	assert reloaded.member("42")["name"] == "A"
