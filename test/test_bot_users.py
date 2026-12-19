"""storage.bot_users：`/notice` 群发的私聊用户名单。

Bot API 不能列出所有私聊过 Bot 的用户，只能靠中间件累积；存储要能：
忽略非数字 ID、重复记录保留首次时间、无变化不写盘、跨实例持久化。

运行（在项目根目录）:
	python -m pytest test/test_bot_users.py -q
"""

from __future__ import annotations

import json

from storage.bot_users import BotUserStore
from utils.json import JsonDict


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


def test_remember_defaults_to_private_type(tmp_path) -> None:
	store = make_store(tmp_path)

	store.remember(42, "A", "a")

	assert store.member(42)["type"] == "private"
	# JsonDict 支持属性读取：store.member(...).type
	assert store.member(42).type == "private"


def test_remember_group_type_merges_private_wins(tmp_path) -> None:
	"""私聊优先：只在群里出现记 group，私聊过就记 private，之后在群里出现也不降级。"""
	store = make_store(tmp_path)

	assert store.remember(42, "A", "a", "group") is True
	assert store.member(42).type == "group"

	assert store.remember(42, "A", "a", "private") is True
	assert store.member(42).type == "private"

	assert store.remember(42, "A", "a", "group") is False
	assert store.member(42).type == "private"


def test_remember_supergroup_and_unknown_type(tmp_path) -> None:
	store = make_store(tmp_path)

	store.remember(42, "A", "a", "supergroup")
	assert store.member(42).type == "group"

	store.remember(43, "B", "b", "channel")
	assert store.member(43).type == "private"


def test_member_type_supports_json_dict_attribute_access(tmp_path) -> None:
	"""users.<id>.type：JsonDict.from_obj 递归转换后可属性读取。"""
	store = make_store(tmp_path)
	store.remember(4312854, "jiandou", "", "group")

	member = store.member("4312854")
	assert member.type == "group"
	assert member["type"] == "group"
	raw = JsonDict.from_obj(json.loads(store.path.read_text(encoding="utf-8")))
	assert raw.users["4312854"].type == "group"


def test_legacy_records_without_type_read_as_private(tmp_path) -> None:
	"""旧数据缺 type：读取按 private；同名字 / 用户名不写盘、不改首次时间。"""
	path = tmp_path / "users.json"
	path.write_text(json.dumps({
		"updated_at": "2026-12-19T19:20:14+0000",
		"users": {
			"4312854": {
				"name": "jiandou",
				"username": "",
				"first_seen": "2026-12-15T23:48:11+0000",
			},
		},
	}, ensure_ascii=False), encoding="utf-8")
	store = BotUserStore(path)
	mtime_before = path.stat().st_mtime_ns

	member = store.member("4312854")
	assert member.type == "private"
	assert member.first_seen == "2026-12-15T23:48:11+0000"
	assert store.remember("4312854", "jiandou", "") is False
	assert path.stat().st_mtime_ns == mtime_before
	assert store.user_ids("private") == ["4312854"]
	assert store.user_ids("group") == []


def test_user_ids_filters_by_type(tmp_path) -> None:
	store = make_store(tmp_path)
	store.remember(1, "私", "", "private")
	store.remember(2, "群", "", "group")

	assert store.user_ids() == ["1", "2"]
	assert store.user_ids("private") == ["1"]
	assert store.user_ids("group") == ["2"]
	assert store.user_ids("unknown") == []


def test_persists_type_across_instances(tmp_path) -> None:
	path = tmp_path / "users.json"
	BotUserStore(path).remember(42, "A", "a", "group")

	reloaded = BotUserStore(path)

	assert reloaded.member("42").type == "group"
	assert reloaded.user_ids("group") == ["42"]
