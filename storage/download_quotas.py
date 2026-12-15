"""下载作者配额：每个 TG 用户每天下载作者次数 + 公开分享奖励，热加载。

数据结构（按 TG 用户 id 一层）：

	"42": {
		"date": "2026-12-15",
		"used": 1,
		"bonus": 2
	}

产品语义：
  - 每天基础 `AUTHOR_DOWNLOAD_DAILY_LIMIT` 次（默认 2），按 UTC+8 自然日重置；
  - 每次成功的公开分享给该用户当天 +`AUTHOR_DOWNLOAD_SHARE_BONUS`（默认 1）次；
  - 当天可用上限 = min(基础 + bonus * 分享奖励, `AUTHOR_DOWNLOAD_MAX_DAILY_LIMIT`)（默认最多 5）；
  - 只保留当天的用户记录，跨天读盘 / 读写时自动清掉旧记录；
  - 消费 / 退款都在进程内锁里完成，并发下载不会超出额度。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from storage.json_store import JsonStore, config_default
from utils.json import JsonDict, to_int
from utils.time import utc8_today


class DownloadQuotaStore(JsonStore):
	"""按 TG 用户记录当天「下载作者」配额；旧日期记录读写时自动淘汰。"""

	DATA_KEY = "quotas"

	def __init__(
		self,
		path: Path | None = None,
		*,
		daily_limit: int | None = None,
		share_bonus: int | None = None,
		max_limit: int | None = None,
		today: Callable[[], object] | None = None,
	) -> None:
		if path is None:
			path = Path(__file__).parent.parent.resolve() / "data" / "download_quotas.json"
		# 0 也是合法值（禁用 / 不奖励），所以用 config_default 而不是 or
		self.daily_limit = max(0, config_default(daily_limit, "AUTHOR_DOWNLOAD_DAILY_LIMIT"))
		self.share_bonus = max(0, config_default(share_bonus, "AUTHOR_DOWNLOAD_SHARE_BONUS"))
		self.max_limit = max(0, config_default(max_limit, "AUTHOR_DOWNLOAD_MAX_DAILY_LIMIT"))
		self._today = today or (lambda: utc8_today())
		super().__init__(path)

	def _today_key(self) -> str:
		value = self._today()
		if isinstance(value, datetime):
			return value.date().isoformat()
		if isinstance(value, date):
			return value.isoformat()
		return str(value or "")

	# ----- JsonStore 钩子 -----

	def _normalize(self, info: Any) -> JsonDict | None:
		if not isinstance(info, dict):
			return None
		try:
			day = date.fromisoformat(str(info.get("date") or "")).isoformat()
		except ValueError:
			return None
		return JsonDict(
			date=day,
			used=max(0, to_int(info.get("used"))),
			bonus=max(0, to_int(info.get("bonus"))),
		)

	def _prune(self) -> None:
		today = self._today_key()
		self._items = JsonDict({
			str(user_id): entry
			for user_id, entry in self._items.items()
			if str(user_id) and str(entry.date or "") == today
		})

	# ----- 读 -----

	def limit_for(self, bonus: int) -> int:
		"""当天可用上限：基础次数 + bonus * 分享奖励，封顶 max_limit。"""
		return min(self.max_limit, self.daily_limit + max(0, bonus) * self.share_bonus)

	def status(self, user_id: str | int) -> JsonDict:
		"""当日快照：date / used / bonus / limit / remaining。"""
		with self._lock:
			self._maybe_reload()
			self._prune()
			entry = self._items.get(str(user_id))
			used = max(0, to_int(entry.used)) if entry else 0
			bonus = max(0, to_int(entry.bonus)) if entry else 0
			limit = self.limit_for(bonus)
			return JsonDict(
				date=self._today_key(),
				used=used,
				bonus=bonus,
				limit=limit,
				remaining=max(0, limit - used),
			)

	def remaining(self, user_id: str | int) -> int:
		return int(self.status(user_id).remaining or 0)

	# ----- 写 -----

	def consume(self, user_id: str | int) -> bool:
		"""扣 1 次下载作者额度；额度不足返回 False（不写盘）。"""
		with self._lock:
			self._maybe_reload()
			self._prune()
			key = str(user_id)
			entry = self._items.get(key)
			used = max(0, to_int(entry.used)) if entry else 0
			bonus = max(0, to_int(entry.bonus)) if entry else 0
			limit = self.limit_for(bonus)
			if used >= limit:
				return False
			self._items[key] = JsonDict(
				date=self._today_key(),
				used=used + 1,
				bonus=bonus,
			)
			self._persist()
			return True

	def refund(self, user_id: str | int) -> None:
		"""下载失败时归还 1 次额度；无记录或已是 0 时不写盘。"""
		with self._lock:
			self._maybe_reload()
			self._prune()
			key = str(user_id)
			entry = self._items.get(key)
			if not entry:
				return
			used = max(0, to_int(entry.used))
			if used <= 0:
				return
			entry["used"] = used - 1
			self._persist()

	def add_share_bonus(self, user_id: str | int) -> int:
		"""公开分享成功：当天奖励 +1 次；已达上限时不写盘。返回更新后的当天上限。"""
		with self._lock:
			self._maybe_reload()
			self._prune()
			key = str(user_id)
			entry = self._items.get(key)
			used = max(0, to_int(entry.used)) if entry else 0
			bonus = max(0, to_int(entry.bonus)) if entry else 0
			limit = self.limit_for(bonus)
			if self.share_bonus <= 0 or limit >= self.max_limit:
				return limit
			next_bonus = bonus + 1
			next_limit = self.limit_for(next_bonus)
			if next_limit <= limit:
				return limit
			self._items[key] = JsonDict(
				date=self._today_key(),
				used=used,
				bonus=next_bonus,
			)
			self._persist()
			return next_limit


_default_store: DownloadQuotaStore | None = None


def get_download_quotas() -> DownloadQuotaStore:
	"""进程内共享的下载作者配额；基础 / 奖励 / 上限都走 config。"""
	global _default_store
	if _default_store is None:
		_default_store = DownloadQuotaStore()
	return _default_store
