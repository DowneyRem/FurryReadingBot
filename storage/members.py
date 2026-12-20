"""会员表：每个 TG 用户一行，鉴权只看 ``expires_at``，同时保留来源与变更历史。

激活码只管「一张码能换多少时长」，用户是否会员、叠加后到什么时候，
都以这张表为准（多码叠加只更新同一行，不会互相覆盖）。

``plan_months`` 约定：

	 0   非会员（没有记录 / 已过期 / 被扣完；展示时 plan_months 归 0）
	>0   当前生效的定时会员档位（最近一次激活 / 赠送的月数，仅作展示）

数据结构（``DATA_KEY = "members"``，键 = TG 用户数字 ID）：

	"42": {
		"plan_months": 3,
		"expires_at": "2027-03-21T08:00:00+0000",
		"created_at": "2026-12-20T08:00:00+0000",
		"updated_at": "2027-01-05T08:00:00+0000",
		"source": "code",              # 最近一次变更来源：code / grant / 空（旧数据）
		"last_code": "K7M2-9PWH-...",  # 最近一次激活使用的码（人工加 / 扣不覆盖）
		"operator": "",                # 最近一次人工操作的管理员 TG ID（source=grant 时）
		"history": [                   # 变更历史，按时间追加，只保留最近 HISTORY_LIMIT 条
			{"at": "...", "action": "activate", "months": 3, "days": 91,
			 "expires_at": "...", "code": "K7M2-..."},
			{"at": "...", "action": "grant", "months": 1, "days": 30,
			 "expires_at": "...", "by": "123456"},
			{"at": "...", "action": "reduce", "months": -1, "days": -30,
			 "expires_at": "...", "by": "123456"}
		]
	}

过期记录不删：留作历史与排查依据；过期判定由调用方按当前时间比较。
旧格式记录（缺 ``plan_months`` / ``created_at`` / ``source`` / ``history``）
加载时补齐默认值并回写一次（``created_at`` 取已有的 ``updated_at``）。
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from storage.activation_codes import PLAN_NONE
from storage.json_store import JsonStore
from utils.json import JsonDict, to_int
from utils.time import parse_iso, plan_days, to_iso, utc_now


logger = logging.getLogger(__name__)

# 会员变更动作与来源
ACTION_ACTIVATE = "activate"
ACTION_GRANT = "grant"
ACTION_REDUCE = "reduce"
ACTIONS = (ACTION_ACTIVATE, ACTION_GRANT, ACTION_REDUCE)
SOURCE_CODE = "code"
SOURCE_GRANT = "grant"
SOURCES = (SOURCE_CODE, SOURCE_GRANT)
# 每个用户只保留最近 N 条变更历史，避免记录无限膨胀
HISTORY_LIMIT = 20


def _normalize_history(raw: Any) -> list[JsonDict]:
	"""历史条目规范化：丢弃坏条目，只保留最近 ``HISTORY_LIMIT`` 条。"""
	if not isinstance(raw, list):
		return []
	items: list[JsonDict] = []
	for info in raw:
		if not isinstance(info, dict):
			continue
		action = str(info.get("action") or "").strip().lower()
		if action not in ACTIONS:
			continue
		entry = JsonDict(
			at=str(info.get("at") or ""),
			action=action,
			months=to_int(info.get("months")),
			days=to_int(info.get("days")),
			expires_at=str(info.get("expires_at") or ""),
		)
		code = str(info.get("code") or "")
		if code:
			entry["code"] = code
		by = str(info.get("by") or "")
		if by:
			entry["by"] = by
		items.append(entry)
	return items[-HISTORY_LIMIT:]


class MemberStore(JsonStore):
	"""会员到期时间 / 来源 / 变更历史：user_id → 一行记录。"""

	DATA_KEY = "members"

	def __init__(self, path: str | Path | None = None) -> None:
		if path is None:
			path = Path(__file__).parent.parent.resolve() / "data" / "members.json"
		self._needs_persist = False
		super().__init__(path)
		if self._needs_persist:
			try:
				with self._lock:
					self._persist()
			except Exception:
				logger.warning(
					"会员表旧记录补齐字段写盘失败：%s", path, exc_info=True)

	def _normalize(self, info: Any) -> JsonDict | None:
		if not isinstance(info, dict):
			return None
		plan = to_int(info.get("plan_months"))
		if plan < 0:
			return None
		expires = parse_iso(str(info.get("expires_at") or ""))
		if expires is None:
			return None
		updated = str(info.get("updated_at") or "")
		created = str(info.get("created_at") or "") or updated
		source = str(info.get("source") or "").strip().lower()
		if source not in SOURCES:
			source = ""
		if any(key not in info for key in (
				"plan_months", "created_at", "source", "history")):
			self._needs_persist = True
		return JsonDict(
			plan_months=max(0, plan),
			expires_at=to_iso(expires),
			created_at=created,
			updated_at=updated,
			source=source,
			last_code=str(info.get("last_code") or ""),
			operator=str(info.get("operator") or ""),
			history=_normalize_history(info.get("history")),
		)

	def _entry(self, user_id: str | int) -> JsonDict | None:
		"""(需持锁) 取一条原始记录。"""
		self._maybe_reload()
		entry = self._items.get(str(user_id))
		return JsonDict.from_obj(entry) if entry else None

	def expires_at(self, user_id: str | int) -> datetime | None:
		"""取用户的会员到期时间；没有记录 / 读不出来返回 None。"""
		with self._lock:
			entry = self._entry(user_id)
			if not entry:
				return None
			return parse_iso(str(entry.get("expires_at") or ""))

	def set_expires_at(
			self, user_id: str | int, expires_at: datetime, *,
			plan_months: int = PLAN_NONE,
			now: datetime | None = None,
			action: str = "",
			code: str = "",
			operator: str = "",
			months: int = 0) -> None:
		"""写入 / 覆盖用户到期时间、档位与来源，并按需追加一条变更历史。

		``action`` 为 ``activate`` / ``grant`` / ``reduce``；留空表示不记历史
		（内部 / 测试直写）。``months`` 是本次生效的带符号月数（加为正、扣为负）。
		"""
		plan = int(plan_months)
		if plan < 0:
			raise ValueError(f"plan_months 不能为负数：{plan_months!r}")
		event_action = str(action or "").strip().lower()
		if event_action and event_action not in ACTIONS:
			raise ValueError(f"未知的会员变更动作：{action!r}")
		code_text = str(code or "").strip()
		operator_text = str(operator or "").strip()
		when = now or utc_now()
		with self._lock:
			self._maybe_reload()
			key = str(user_id)
			old = self._items.get(key) or {}
			history = [
				JsonDict.from_obj(item)
				for item in (old.get("history") or [])
				if isinstance(item, dict)
			]
			created = str(old.get("created_at") or "") or str(
				old.get("updated_at") or "") or to_iso(when)
			source = str(old.get("source") or "")
			last_code = str(old.get("last_code") or "")
			operator_saved = str(old.get("operator") or "")
			if event_action == ACTION_ACTIVATE:
				source = SOURCE_CODE
				if code_text:
					last_code = code_text
				operator_saved = ""
			elif event_action in (ACTION_GRANT, ACTION_REDUCE):
				source = SOURCE_GRANT
				operator_saved = operator_text
			if event_action:
				event = JsonDict(
					at=to_iso(when),
					action=event_action,
					months=int(months),
					days=plan_days(int(months)),
					expires_at=to_iso(expires_at),
				)
				if code_text:
					event["code"] = code_text
				if operator_text:
					event["by"] = operator_text
				history.append(event)
				history = history[-HISTORY_LIMIT:]
			self._items[key] = JsonDict(
				plan_months=plan,
				expires_at=to_iso(expires_at),
				created_at=created,
				updated_at=to_iso(when),
				source=source,
				last_code=last_code,
				operator=operator_saved,
				history=history,
			)
			self._persist()

	def status(self, user_id: str | int, *, now: datetime | None = None) -> JsonDict:
		"""会员状态快照：是否有效、档位、到期时间、剩余秒数。

		``plan_months`` 对外统一约定：非会员 ``0``、生效中为档位月数。
		"""
		current = now or utc_now()
		with self._lock:
			entry = self._entry(user_id)
		if not entry:
			return JsonDict(
				tg_user_id=str(user_id),
				expires_at="",
				active=False,
				plan_months=PLAN_NONE,
				remaining_seconds=0,
			)
		plan = to_int(entry.get("plan_months"))
		expires = parse_iso(str(entry.get("expires_at") or ""))
		active = expires is not None and expires > current
		return JsonDict(
			tg_user_id=str(user_id),
			expires_at=to_iso(expires) if expires is not None else "",
			active=active,
			plan_months=plan if active else PLAN_NONE,
			remaining_seconds=int((expires - current).total_seconds()) if active else 0,
		)


	def is_active(self, user_id: str | int, *, now: datetime | None = None) -> bool:
		"""当前是否为有效会员（等价于 ``status().active``，供其他服务读时判断）。"""
		return bool(self.status(user_id, now=now).active)


_default_store: MemberStore | None = None


def get_members() -> MemberStore:
	"""进程内共享的会员存储。"""
	global _default_store
	if _default_store is None:
		_default_store = MemberStore()
	return _default_store
