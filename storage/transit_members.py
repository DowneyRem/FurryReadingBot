"""中转频道成员名册：Bot API 不能列出频道全体成员，只能自己累积。

Telegram 只提供 `getChatAdministrators`（管理员列表）与逐个 `getChatMember`，
**没有「列出所有成员」的接口**，所以 `/promote` 想覆盖「原本没有管理权限的
成员」，只能靠 `chat_member` 更新把进过频道的人记在这里。

结构（``DATA_KEY = "members"``）：

	"<user_id>": {"name": "名字 姓氏", "joined_at": "ISO 时间"}

- 新成员加入（`left` / `kicked` → `member` / `restricted`）写入；
- 离开 / 被踢时删除；
- 已是管理员的人也可能留在名册里：`/promote` 用一次
  `getChatAdministrators` 现查现排，不依赖这里的可能过期状态；
- 历史成员（Bot 上线前就已入群）不会自动出现，可以手工往
  ``data/transit_members.json`` 的 ``members`` 里补 ID，格式同上。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from storage.json_store import JsonStore
from utils.json import JsonDict
from utils.time import utc_now_iso


class TransitMemberStore(JsonStore):
	"""中转频道成员名册：user_id → 名字 + 首次记录时间。"""

	DATA_KEY = "members"

	def __init__(self, path: str | Path | None = None) -> None:
		if path is None:
			path = Path(__file__).parent.parent.resolve() / "data" / "transit_members.json"
		super().__init__(path)

	def _normalize(self, info: Any) -> JsonDict | None:
		if not isinstance(info, dict):
			return None
		return JsonDict(
			name=str(info.get("name") or ""),
			joined_at=str(info.get("joined_at") or ""),
		)

	def remember(self, user_id: str | int, name: str = "") -> None:
		"""记下一位成员；重复记录只刷新名字，保留首次记录时间。

		非数字 ID（异常数据）直接忽略，避免把脏 key 写进名册。
		"""
		key = str(user_id)
		if not key.isdigit():
			return
		with self._lock:
			self._maybe_reload()
			old = self._items.get(key) or {}
			self._items[key] = JsonDict(
				name=str(name or "") or str(old.get("name") or ""),
				joined_at=str(old.get("joined_at") or "") or utc_now_iso(),
			)
			self._persist()

	def remember_many(self, user_ids: Iterable[str | int]) -> int:
		"""批量记 ID（名字留空，用于现查现得的管理员列表）；返回新增条数。

		已存在的条目不覆盖——名字 / 首次时间以入群时记下的为准。
		"""
		keys = [str(user_id) for user_id in user_ids if str(user_id).isdigit()]
		if not keys:
			return 0
		with self._lock:
			self._maybe_reload()
			added = 0
			for key in keys:
				if key in self._items:
					continue
				self._items[key] = JsonDict(name="", joined_at=utc_now_iso())
				added += 1
			if added:
				self._persist()
			return added

	def forget(self, user_id: str | int) -> bool:
		"""成员离开 / 被踢：从名册里删掉；不在名册里返回 False。"""
		return self.remove(user_id)

	def member(self, user_id: str | int) -> JsonDict | None:
		"""(只读) 取一位成员的记录；不存在返回 None。"""
		with self._lock:
			self._maybe_reload()
			item = self._items.get(str(user_id))
			return JsonDict.from_obj(item) if item else None

	def user_ids(self) -> list[str]:
		"""名册里的全部 user_id（字符串，排序后返回）。"""
		with self._lock:
			self._maybe_reload()
			return sorted(self._items.keys())


_default_store: TransitMemberStore | None = None


def get_transit_members() -> TransitMemberStore:
	"""进程内共享的中转频道成员名册。"""
	global _default_store
	if _default_store is None:
		_default_store = TransitMemberStore()
	return _default_store
