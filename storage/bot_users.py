"""Bot 用户注册表：`/notice` 群发的收件人来源。

Telegram Bot API 没有「列出所有私聊过 Bot 的用户」的接口，只能自己累积：
`bot.py` 里注册的更新中间件（group=-1）在每次收到私聊 / 群聊更新时把发起人记进来。
名单只覆盖 Bot 上线后出现过的人，和频道名册一样属于累积数据。

结构（``DATA_KEY = "users"``）：

	"<user_id>": {
		"type": "private" | "group",
		"name": "名字 姓氏",
		"username": "小写用户名",
		"first_seen": "ISO 时间",
	}

- `type` 区分出现场景：私聊 `private`（可被 `/notice` 私聊送达）、群聊 / 超级群
  `group`；两者都出现过按 `private` 记（私聊优先）；旧数据缺 `type` 时按 `private` 读；
- 非数字 ID（异常数据）直接忽略；
- 重复记录只更新名字 / 用户名 / 类型，保留首次记录时间；没有变化不写盘；
- 机器人不会被记录（由中间件跳过）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from storage.json_store import JsonStore
from storage.transit_members import normalize_username
from utils.json import JsonDict
from utils.time import utc_now_iso

# 用户类型：私聊（可被 /notice 私聊送达）/ 群聊（含超级群，只留档）
TYPE_PRIVATE = "private"
TYPE_GROUP = "group"
USER_TYPES = (TYPE_PRIVATE, TYPE_GROUP)


def normalize_user_type(value: Any) -> str:
	"""规范化用户类型：private / group（含 supergroup 写法），其余返回空串。"""
	text = str(value or "").strip().lower()
	if text == "supergroup":
		text = TYPE_GROUP
	return text if text in USER_TYPES else ""


def merge_user_type(old: Any, incoming: Any) -> str:
	"""合并用户类型：私聊优先（私聊过就记 private），都不是则兜底 private。"""
	old_type = normalize_user_type(old)
	new_type = normalize_user_type(incoming)
	if TYPE_PRIVATE in (old_type, new_type):
		return TYPE_PRIVATE
	if TYPE_GROUP in (old_type, new_type):
		return TYPE_GROUP
	return TYPE_PRIVATE


class BotUserStore(JsonStore):
	"""用户名单：user_id → 类型 / 名字 / 用户名 / 首次记录时间。"""

	DATA_KEY = "users"

	def __init__(self, path: str | Path | None = None) -> None:
		if path is None:
			path = Path(__file__).parent.parent.resolve() / "data" / "users.json"
		super().__init__(path)

	def _normalize(self, info: Any) -> JsonDict | None:
		if not isinstance(info, dict):
			return None
		return JsonDict(
			type=normalize_user_type(info.get("type")) or TYPE_PRIVATE,
			name=str(info.get("name") or ""),
			username=normalize_username(info.get("username")),
			first_seen=str(info.get("first_seen") or ""),
		)

	def remember(
			self, user_id: str | int, name: str = "", username: str = "",
			user_type: str = TYPE_PRIVATE) -> bool:
		"""记录一位用户；返回是否有新增或字段变化。

		非数字 ID 直接忽略；重复记录只刷新名字 / 用户名 / 类型，保留首次记录时间。
		类型私聊优先：私聊过的用户始终记 `private`，只在群里出现过记 `group`。
		没有变化时不写盘，避免每条更新都落一次文件。
		"""
		key = str(user_id)
		if not key.isdigit():
			return False
		with self._lock:
			self._maybe_reload()
			old = self._items.get(key) or {}
			old_type = str(old.get("type") or "")
			new_name = str(name or "") or str(old.get("name") or "")
			new_username = (
				normalize_username(username) or str(old.get("username") or ""))
			new_type = merge_user_type(old_type, user_type)
			if old and (new_name, new_username, new_type) == (
					old.get("name"), old.get("username"), old_type):
				return False
			self._items[key] = JsonDict(
				type=new_type,
				name=new_name,
				username=new_username,
				first_seen=str(old.get("first_seen") or "") or utc_now_iso(),
			)
			self._persist()
			return True

	def member(self, user_id: str | int) -> JsonDict | None:
		"""(只读) 取一位用户的记录；不存在返回 None。"""
		with self._lock:
			self._maybe_reload()
			item = self._items.get(str(user_id))
			return JsonDict.from_obj(item) if item else None

	def user_ids(self, user_type: str | None = None) -> list[str]:
		"""名单里的数字 user_id（字符串，排序后返回）；给定类型时只返回该类型。"""
		wanted = ""
		if user_type is not None:
			wanted = normalize_user_type(user_type)
			if not wanted:
				return []
		with self._lock:
			self._maybe_reload()
			return sorted(
				key for key, info in self._items.items()
				if str(key).isdigit()
				and (not wanted
					or str(info.get("type") or TYPE_PRIVATE) == wanted))


_default_store: BotUserStore | None = None


def get_bot_users() -> BotUserStore:
	"""进程内共享的用户名单。"""
	global _default_store
	if _default_store is None:
		_default_store = BotUserStore()
	return _default_store
