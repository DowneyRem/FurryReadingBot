"""Bot 私聊用户注册表：`/notice` 群发的收件人来源。

Telegram Bot API 没有「列出所有私聊过 Bot 的用户」的接口，只能自己累积：
`bot.py` 里注册的更新中间件（group=-1）在每次收到私聊更新时把发起人记进来。
名单只覆盖 Bot 上线后私聊过 Bot 的人，和频道名册一样属于累积数据。

结构（``DATA_KEY = "users"``）：

	"<user_id>": {"name": "名字 姓氏", "username": "小写用户名", "first_seen": "ISO 时间"}

- 非数字 ID（异常数据）直接忽略；
- 重复记录只更新名字 / 用户名，保留首次记录时间；没有变化不写盘；
- 机器人不会被记录（由中间件跳过）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from storage.json_store import JsonStore
from storage.transit_members import normalize_username
from utils.json import JsonDict
from utils.time import utc_now_iso


class BotUserStore(JsonStore):
	"""私聊用户名单：user_id → 名字 / 用户名 / 首次记录时间。"""

	DATA_KEY = "users"

	def __init__(self, path: str | Path | None = None) -> None:
		if path is None:
			path = Path(__file__).parent.parent.resolve() / "data" / "users.json"
		super().__init__(path)

	def _normalize(self, info: Any) -> JsonDict | None:
		if not isinstance(info, dict):
			return None
		return JsonDict(
			name=str(info.get("name") or ""),
			username=normalize_username(info.get("username")),
			first_seen=str(info.get("first_seen") or ""),
		)

	def remember(
			self, user_id: str | int, name: str = "", username: str = "") -> bool:
		"""记录一位私聊用户；返回是否有新增或字段变化。

		非数字 ID 直接忽略；重复记录只刷新名字 / 用户名，保留首次记录时间。
		没有变化时不写盘，避免每条私聊更新都落一次文件。
		"""
		key = str(user_id)
		if not key.isdigit():
			return False
		with self._lock:
			self._maybe_reload()
			old = self._items.get(key) or {}
			new_name = str(name or "") or str(old.get("name") or "")
			new_username = (
				normalize_username(username) or str(old.get("username") or ""))
			if old and (new_name, new_username) == (
					old.get("name"), old.get("username")):
				return False
			self._items[key] = JsonDict(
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

	def user_ids(self) -> list[str]:
		"""名单里的全部数字 user_id（字符串，排序后返回）。"""
		with self._lock:
			self._maybe_reload()
			return sorted(
				key for key in self._items.keys() if str(key).isdigit())


_default_store: BotUserStore | None = None


def get_bot_users() -> BotUserStore:
	"""进程内共享的私聊用户名单。"""
	global _default_store
	if _default_store is None:
		_default_store = BotUserStore()
	return _default_store
