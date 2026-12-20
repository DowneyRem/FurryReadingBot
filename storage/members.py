"""会员表：每个 TG 用户一行，鉴权只看 ``expires_at`` 与永久标记。

激活码只管「一张码能换多少时长」，用户是否会员、叠加后到什么时候，
都以这张表为准（多码叠加只更新同一行，不会互相覆盖）。

``plan_months`` 约定：

	-1   永久会员（``expires_at`` 为空串，永不判定过期）
	 0   非会员（没有记录 / 已过期 / 被扣完；展示时 plan_months 归 0）
	>0   当前生效的定时会员档位（最近一次激活 / 赠送的月数，仅作展示）

数据结构（``DATA_KEY = "members"``，键 = TG 用户数字 ID）：

	"42": {
		"plan_months": 3,
		"expires_at": "2027-01-20T08:00:00+0000",
		"updated_at": "2026-12-20T08:00:00+0000"
	}

过期记录不删：留作历史与排查依据；过期判定由调用方按当前时间比较。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from storage.activation_codes import PLAN_LIFETIME, PLAN_NONE
from storage.json_store import JsonStore
from utils.json import JsonDict, to_int
from utils.time import parse_iso, to_iso, utc_now


class MemberStore(JsonStore):
	"""会员到期时间 / 永久标记：user_id → plan_months / expires_at / updated_at。"""

	DATA_KEY = "members"

	def __init__(self, path: str | Path | None = None) -> None:
		if path is None:
			path = Path(__file__).parent.parent.resolve() / "data" / "members.json"
		super().__init__(path)

	def _normalize(self, info: Any) -> JsonDict | None:
		if not isinstance(info, dict):
			return None
		plan = to_int(info.get("plan_months"))
		if plan == PLAN_LIFETIME:
			return JsonDict(
				plan_months=PLAN_LIFETIME,
				expires_at="",
				updated_at=str(info.get("updated_at") or ""),
			)
		if plan < 0:
			return None
		expires = parse_iso(str(info.get("expires_at") or ""))
		if expires is None:
			return None
		return JsonDict(
			plan_months=max(0, plan),
			expires_at=to_iso(expires),
			updated_at=str(info.get("updated_at") or ""),
		)

	def _entry(self, user_id: str | int) -> JsonDict | None:
		"""(需持锁) 取一条原始记录。"""
		self._maybe_reload()
		entry = self._items.get(str(user_id))
		return JsonDict.from_obj(entry) if entry else None

	def expires_at(self, user_id: str | int) -> datetime | None:
		"""取用户的会员到期时间；没有记录 / 永久会员 / 读不出来返回 None。"""
		with self._lock:
			entry = self._entry(user_id)
			if not entry or to_int(entry.get("plan_months")) == PLAN_LIFETIME:
				return None
			return parse_iso(str(entry.get("expires_at") or ""))

	def is_lifetime(self, user_id: str | int) -> bool:
		"""是否永久会员。"""
		with self._lock:
			entry = self._entry(user_id)
			return bool(entry and to_int(entry.get("plan_months")) == PLAN_LIFETIME)

	def set_expires_at(
			self, user_id: str | int, expires_at: datetime, *,
			plan_months: int = PLAN_NONE,
			now: datetime | None = None) -> None:
		"""写入 / 覆盖用户到期时间与档位（``plan_months`` 只做展示，不参与计算）。"""
		plan = int(plan_months)
		if plan < 0:
			raise ValueError("永久会员请用 set_lifetime()，不要传负的 plan_months")
		with self._lock:
			self._maybe_reload()
			self._items[str(user_id)] = JsonDict(
				plan_months=plan,
				expires_at=to_iso(expires_at),
				updated_at=to_iso(now or utc_now()),
			)
			self._persist()

	def set_lifetime(self, user_id: str | int, *, now: datetime | None = None) -> None:
		"""写入永久会员：``plan_months=-1``，``expires_at`` 置空。"""
		with self._lock:
			self._maybe_reload()
			self._items[str(user_id)] = JsonDict(
				plan_months=PLAN_LIFETIME,
				expires_at="",
				updated_at=to_iso(now or utc_now()),
			)
			self._persist()

	def status(self, user_id: str | int, *, now: datetime | None = None) -> JsonDict:
		"""会员状态快照：是否有效、是否永久、档位、到期时间、剩余秒数。

		``plan_months`` 对外统一约定：永久 ``-1``、非会员 ``0``、定时生效中为档位月数。
		"""
		current = now or utc_now()
		with self._lock:
			entry = self._entry(user_id)
		if not entry:
			return JsonDict(
				tg_user_id=str(user_id),
				expires_at="",
				active=False,
				lifetime=False,
				plan_months=PLAN_NONE,
				remaining_seconds=0,
			)
		plan = to_int(entry.get("plan_months"))
		if plan == PLAN_LIFETIME:
			return JsonDict(
				tg_user_id=str(user_id),
				expires_at="",
				active=True,
				lifetime=True,
				plan_months=PLAN_LIFETIME,
				remaining_seconds=0,
			)
		expires = parse_iso(str(entry.get("expires_at") or ""))
		active = expires is not None and expires > current
		return JsonDict(
			tg_user_id=str(user_id),
			expires_at=to_iso(expires) if expires is not None else "",
			active=active,
			lifetime=False,
			plan_months=plan if active else PLAN_NONE,
			remaining_seconds=int((expires - current).total_seconds()) if active else 0,
		)


_default_store: MemberStore | None = None


def get_members() -> MemberStore:
	"""进程内共享的会员存储。"""
	global _default_store
	if _default_store is None:
		_default_store = MemberStore()
	return _default_store
