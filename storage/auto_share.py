"""自动私密分享待办：下载后超时未做分享选择的队列，热加载。

结构（key = 缓存 key ``kind:item_id:file_type``，与 `FileCacheStore` 同格式）：

	"novel:1001:txt": {
		"kind": "novel", "item_id": "1001", "file_type": "txt",
		"user_id": "42", "user_name": "Alice",
		"created_at": "…", "deadline": "…"
	}

产品语义：
  - 下载成功写一条（同一作品重复下载就覆盖窗口）；用户点公开 / 私密 / 拒绝
    任一按钮就取消（``cancel``）；
  - 到点由后台任务 ``claim`` 取走再真正发送：一条待办只会被取走一次，
    和用户点击并发时也不会发两遍；
  - 超时窗口 ``AUTO_PRIVATE_SHARE_SECONDS``（默认 30 分钟）；
  - 到期后过了很久还没被执行（进程停了太久）：读盘时丢弃，不再补发旧作品。
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from storage.file_cache import FileCacheStore
from storage.json_store import JsonStore, config_default
from utils.json import JsonDict
from utils.time import parse_iso, remaining_seconds, to_iso, utc_now


# 到期后超过这个时长还没被执行（进程停太久）：读盘时丢弃，不再补发
STALE_SECONDS = 24 * 3600
# 只有 txt 会挂分享按钮（zip / 作者整包没有分享入口）；作者整包是 zip，不进待办
WORK_KINDS = ("novel", "series")
SHARE_FILE_TYPE = "txt"


class AutoShareStore(JsonStore):
	"""超时自动私密分享的待办队列。"""

	DATA_KEY = "auto_shares"

	def __init__(
		self,
		path: Path | None = None,
		timeout_seconds: float | None = None,
	) -> None:
		if path is None:
			path = Path(__file__).parent.parent.resolve() / "data" / "auto_shares.json"
		# 默认值只在 config 里定义；0 也是合法值（立即执行），不能用 or 兜底
		self.timeout_seconds = config_default(
			timeout_seconds, "AUTO_PRIVATE_SHARE_SECONDS")
		super().__init__(path)

	@staticmethod
	def make_key(kind: str, item_id: str | int, file_type: str = "txt") -> str:
		"""待办 key：与 `FileCacheStore` 同格式（自动分享要按它查缓存）。"""
		return FileCacheStore.make_key(kind, item_id, file_type)

	def _normalize(self, info: Any) -> JsonDict | None:
		if not isinstance(info, dict):
			return None
		kind = str(info.get("kind") or "")
		item_id = str(info.get("item_id") or "")
		file_type = str(info.get("file_type") or "")
		if kind not in WORK_KINDS or file_type != SHARE_FILE_TYPE or not item_id:
			return None
		deadline = str(info.get("deadline") or "")
		if parse_iso(deadline) is None:
			return None
		return JsonDict(
			kind=kind,
			item_id=item_id,
			file_type=file_type,
			user_id=str(info.get("user_id") or ""),
			user_name=str(info.get("user_name") or ""),
			created_at=str(info.get("created_at") or ""),
			deadline=deadline,
		)

	def _prune(self) -> None:
		"""丢掉到期很久（超过 `STALE_SECONDS`）还没执行的待办。"""
		now = utc_now()
		for key, info in list(self._items.items()):
			deadline = parse_iso(str(info.deadline or ""))
			if deadline is None or (now - deadline).total_seconds() > STALE_SECONDS:
				del self._items[key]

	def _delay(self, info: JsonDict) -> float:
		"""距离到点还剩多少秒；已到点返回 0。"""
		return remaining_seconds(
			parse_iso(str(info.deadline or "")), timedelta())

	def _with_meta(self, key: str, info: JsonDict) -> JsonDict:
		"""待办 + 读取时便利字段：缓存 key 与还剩多少秒。"""
		return JsonDict(
			**info, cache_key=key, delay_seconds=self._delay(info))

	# ----- 读 -----

	def pending(self) -> list[JsonDict]:
		"""全部待办（含已到点的，启动恢复用），按到点时间从早到晚。"""
		self._maybe_reload()
		with self._lock:
			self._prune()
			rows = [
				self._with_meta(key, info)
				for key, info in self._items.items()
			]
		return sorted(rows, key=lambda row: row.delay_seconds)

	# ----- 写 -----

	def schedule(
		self,
		kind: str,
		item_id: str | int,
		file_type: str = "txt",
		*,
		user_id: str | int | None = None,
		user_name: str = "",
		timeout_seconds: float | None = None,
	) -> JsonDict:
		"""登记（或刷新窗口）一条待办，返回带 ``cache_key`` / ``delay_seconds`` 的条目。"""
		if (
			kind not in WORK_KINDS or file_type != SHARE_FILE_TYPE
			or not item_id
		):
			return JsonDict()
		window = self.timeout_seconds if timeout_seconds is None else timeout_seconds
		now = utc_now()
		deadline = now + timedelta(seconds=max(0.0, window))
		key = self.make_key(kind, item_id, file_type)
		entry = JsonDict(
			kind=kind,
			item_id=str(item_id),
			file_type=file_type,
			user_id=str(user_id or ""),
			user_name=str(user_name or ""),
			created_at=to_iso(now),
			deadline=to_iso(deadline),
		)
		with self._lock:
			self._maybe_reload()
			self._items[key] = entry
			self._persist()
		return self._with_meta(key, entry)

	def cancel(self, kind: str, item_id: str | int, file_type: str = "txt") -> bool:
		"""用户已经做了分享选择：撤掉待办；没有待办返回 False（不写盘）。"""
		key = self.make_key(kind, item_id, file_type)
		with self._lock:
			self._maybe_reload()
			if key not in self._items:
				return False
			del self._items[key]
			self._persist()
			return True

	def claim(self, cache_key: str) -> JsonDict | None:
		"""取走到点的待办（取走即删）；不存在或还没到点返回 None。"""
		key = str(cache_key)
		with self._lock:
			self._maybe_reload()
			info = self._items.get(key)
			if info is None or self._delay(info) > 0:
				return None
			del self._items[key]
			self._persist()
			return self._with_meta(key, info)


_default_store: AutoShareStore | None = None


def get_auto_shares() -> AutoShareStore:
	"""进程内共享的自动私密分享待办；超时窗口走 config。"""
	global _default_store
	if _default_store is None:
		_default_store = AutoShareStore()
	return _default_store