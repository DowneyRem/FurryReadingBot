"""会员表：每个 TG 用户一行，鉴权只看 ``expires_at``。

激活码只管「一张码能换多少时长」，用户是否会员、叠加后到什么时候，
都以这张表为准（多码叠加只更新同一行，不会互相覆盖）。

数据结构（``DATA_KEY = "members"``，键 = TG 用户数字 ID）：

	"42": {
		"expires_at": "2027-01-20T08:00:00+0000",
		"updated_at": "2026-12-20T08:00:00+0000"
	}

过期记录不删：留作历史与排查依据；过期判定由调用方按当前时间比较。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from storage.json_store import JsonStore
from utils.json import JsonDict
from utils.time import parse_iso, to_iso, utc_now


class MemberStore(JsonStore):
	"""会员到期时间：user_id → expires_at / updated_at。"""

	DATA_KEY = "members"

	def __init__(self, path: str | Path | None = None) -> None:
		if path is None:
			path = Path(__file__).parent.parent.resolve() / "data" / "members.json"
		super().__init__(path)

	def _normalize(self, info: Any) -> JsonDict | None:
		if not isinstance(info, dict):
			return None
		expires = parse_iso(str(info.get("expires_at") or ""))
		if expires is None:
			return None
		return JsonDict(
			expires_at=to_iso(expires),
			updated_at=str(info.get("updated_at") or ""),
		)

	def expires_at(self, user_id: str | int) -> datetime | None:
		"""取用户的会员到期时间；没有记录 / 读不出来返回 None。"""
		with self._lock:
			self._maybe_reload()
			entry = self._items.get(str(user_id))
			if not entry:
				return None
			return parse_iso(str(entry.get("expires_at") or ""))

	def set_expires_at(
			self, user_id: str | int, expires_at: datetime, *,
			now: datetime | None = None) -> None:
		"""写入 / 覆盖用户到期时间。"""
		with self._lock:
			self._maybe_reload()
			self._items[str(user_id)] = JsonDict(
				expires_at=to_iso(expires_at),
				updated_at=to_iso(now or utc_now()),
			)
			self._persist()

	def status(self, user_id: str | int, *, now: datetime | None = None) -> JsonDict:
		"""会员状态快照：是否有效、到期时间、剩余秒数。"""
		current = now or utc_now()
		expires = self.expires_at(user_id)
		active = expires is not None and expires > current
		return JsonDict(
			tg_user_id=str(user_id),
			expires_at=to_iso(expires) if expires is not None else "",
			active=active,
			remaining_seconds=int((expires - current).total_seconds()) if active else 0,
		)


_default_store: MemberStore | None = None


def get_members() -> MemberStore:
	"""进程内共享的会员存储。"""
	global _default_store
	if _default_store is None:
		_default_store = MemberStore()
	return _default_store
