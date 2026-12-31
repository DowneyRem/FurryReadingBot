"""下载作者配额：每个 TG 用户每天下载作者次数 + 公开分享奖励，热加载。

数据结构（按 TG 用户 id 一层）：

	"42": {
		"date": "2026-12-15",
		"used": 1,
		"bonus": 2,
		"pending": 0
	}

产品语义：
  - 每天基础 `AUTHOR_DOWNLOAD_DAILY_LIMIT` 次，按 UTC+8 自然日重置；
  - 每次成功的公开分享给该用户当天 +`AUTHOR_DOWNLOAD_SHARE_BONUS` 次；
  - 非会员当天上限 = min(基础 + bonus * 分享奖励, `AUTHOR_DOWNLOAD_MAX_DAILY_LIMIT`)；
  - 会员当天上限 = min(基础 + `AUTHOR_DOWNLOAD_MEMBER_BONUS` + bonus * 分享奖励,
    `AUTHOR_DOWNLOAD_MEMBER_MAX_DAILY_LIMIT`)；
  - 会员状态是**读时输入**：上限每次按「当前是否会员 + 当天 bonus」现算，不写进记录，
    会员到期 / 被扣减当天上限立即回落；
  - 只保留当天的用户记录，跨天读盘 / 读写时自动清掉旧记录；
  - 消费先记一笔未完成（``pending``）。文件已经交给用户后 ``complete`` 清掉这笔标记，已扣次数留下；
    失败或取消走 ``refund``，次数和标记一起退回。启动时把当天仍未完成的扣次退回，不续跑打包；
  - 旧记录没有 ``pending`` 时按 0 读，不把升级前已经扣下的次数退回；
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
		member_bonus: int | None = None,
		member_max_limit: int | None = None,
		today: Callable[[], object] | None = None,
	) -> None:
		if path is None:
			path = Path(__file__).parent.parent.resolve() / "data" / "download_quotas.json"
		# 0 也是合法值（禁用 / 不奖励），所以用 config_default 而不是 or
		self.daily_limit = max(0, config_default(daily_limit, "AUTHOR_DOWNLOAD_DAILY_LIMIT"))
		self.share_bonus = max(0, config_default(share_bonus, "AUTHOR_DOWNLOAD_SHARE_BONUS"))
		self.max_limit = max(0, config_default(max_limit, "AUTHOR_DOWNLOAD_MAX_DAILY_LIMIT"))
		self.member_bonus = max(0, config_default(
			member_bonus, "AUTHOR_DOWNLOAD_MEMBER_BONUS"))
		self.member_max_limit = max(0, config_default(
			member_max_limit, "AUTHOR_DOWNLOAD_MEMBER_MAX_DAILY_LIMIT"))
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
			# 旧文件没有这个字段：按已经完成处理，避免升级后把当天已扣次数全部退回
			pending=max(0, to_int(info.get("pending"))),
		)

	def _prune(self) -> None:
		today = self._today_key()
		self._items = JsonDict({
			str(user_id): entry
			for user_id, entry in self._items.items()
			if str(user_id) and str(entry.date or "") == today
		})

	# ----- 读 -----

	def limit_for(self, bonus: int, *, is_member: bool = False) -> int:
		"""当天可用上限：基础 + 会员加成（若会员）+ bonus * 分享奖励，按对应封顶截断。

		``member_max_limit <= 0`` 视为关闭会员档位，按非会员规则算。
		"""
		share = max(0, bonus) * self.share_bonus
		if is_member and self.member_max_limit > 0:
			return min(
				self.member_max_limit,
				self.daily_limit + self.member_bonus + share)
		return min(self.max_limit, self.daily_limit + share)

	def status(
			self, user_id: str | int, *,
			is_member: bool = False) -> JsonDict:
		"""当日快照：date / used / bonus / limit / remaining（会员上限按当前状态现算）。"""
		with self._lock:
			self._maybe_reload()
			self._prune()
			entry = self._items.get(str(user_id))
			used = max(0, to_int(entry.used)) if entry else 0
			bonus = max(0, to_int(entry.bonus)) if entry else 0
			pending = max(0, to_int(entry.pending)) if entry else 0
			limit = self.limit_for(bonus, is_member=is_member)
			return JsonDict(
				date=self._today_key(),
				used=used,
				bonus=bonus,
				pending=pending,
				limit=limit,
				remaining=max(0, limit - used),
			)

	def remaining(self, user_id: str | int, *, is_member: bool = False) -> int:
		return int(self.status(user_id, is_member=is_member).remaining or 0)

	# ----- 写 -----

	def _record(self, *, used: int, bonus: int, pending: int) -> JsonDict:
		return JsonDict(
			date=self._today_key(),
			used=used,
			bonus=bonus,
			pending=max(0, pending),
		)

	def consume(self, user_id: str | int, *, is_member: bool = False) -> bool:
		"""扣一次下载作者额度，并记成未完成。额度不足返回 False（不写盘）。"""
		with self._lock:
			self._maybe_reload()
			self._prune()
			key = str(user_id)
			entry = self._items.get(key)
			used = max(0, to_int(entry.used)) if entry else 0
			bonus = max(0, to_int(entry.bonus)) if entry else 0
			pending = max(0, to_int(entry.pending)) if entry else 0
			limit = self.limit_for(bonus, is_member=is_member)
			if used >= limit:
				return False
			self._items[key] = self._record(
				used=used + 1, bonus=bonus, pending=pending + 1)
			self._persist()
			return True

	def complete(self, user_id: str | int) -> None:
		"""这一次打包已经交给用户：去掉未完成标记，已扣次数保留。"""
		with self._lock:
			self._maybe_reload()
			self._prune()
			key = str(user_id)
			entry = self._items.get(key)
			if not entry:
				return
			pending = max(0, to_int(entry.pending))
			if pending <= 0:
				return
			entry["pending"] = pending - 1
			self._persist()

	def refund(self, user_id: str | int) -> None:
		"""下载失败时归还一次额度；无记录或已是 0 时不写盘。

		对应的未完成标记一并清掉，避免启动时再退一次。
		"""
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
			pending = max(0, to_int(entry.pending))
			entry["used"] = used - 1
			if pending > 0:
				entry["pending"] = pending - 1
			self._persist()

	def refund_unfinished(self) -> int:
		"""把当天还没标完成的扣次退回。返回退回的次数。

		只处理今天的记录。没有 ``pending`` 的旧记录不退。不续跑打包。
		"""
		with self._lock:
			self._maybe_reload()
			self._prune()
			returned = 0
			changed = False
			for entry in self._items.values():
				pending = max(0, to_int(entry.pending))
				if pending <= 0:
					continue
				used = max(0, to_int(entry.used))
				give = min(pending, used)
				entry["used"] = used - give
				entry["pending"] = 0
				returned += give
				changed = True
			if changed:
				self._persist()
			return returned

	def add_share_bonus(self, user_id: str | int, *, is_member: bool = False) -> int:
		"""公开分享成功：当天奖励按 share_bonus 增加；已达上限时不写盘。返回更新后的当天上限。"""
		with self._lock:
			self._maybe_reload()
			self._prune()
			key = str(user_id)
			entry = self._items.get(key)
			used = max(0, to_int(entry.used)) if entry else 0
			bonus = max(0, to_int(entry.bonus)) if entry else 0
			pending = max(0, to_int(entry.pending)) if entry else 0
			cap = (
				self.member_max_limit
				if is_member and self.member_max_limit > 0
				else self.max_limit)
			limit = self.limit_for(bonus, is_member=is_member)
			if self.share_bonus <= 0 or limit >= cap:
				return limit
			next_bonus = bonus + 1
			next_limit = self.limit_for(next_bonus, is_member=is_member)
			if next_limit <= limit:
				return limit
			self._items[key] = self._record(
				used=used, bonus=next_bonus, pending=pending)
			self._persist()
			return next_limit


_default_store: DownloadQuotaStore | None = None


def get_download_quotas() -> DownloadQuotaStore:
	"""进程内共享的下载作者配额；基础 / 奖励 / 上限都走 config。"""
	global _default_store
	if _default_store is None:
		_default_store = DownloadQuotaStore()
	return _default_store
