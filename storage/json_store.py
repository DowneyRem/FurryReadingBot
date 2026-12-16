"""JSON 文件存储基类：原子写、mtime 热加载、跨进程锁、prune 钩子。

各业务 Store（authors / furry_request / black_request / file_cache / share_records）
只需要声明数据键、实现 ``_normalize``（必要时 ``_prune``），
其余读写与并发细节全部复用这里。

写保护：``self._lock`` 是可重入的跨进程锁（见 ``storage/file_lock.py``），
“重载 → 改内存 → 整份重写”整个临界区都在锁内：Bot 与独立脚本
（如 ``script/sync_linpx.py``）同时写同一个 JSON 时不会互相覆盖。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, TypeVar

from storage.file_lock import for_path as _lock_for_path
from utils.json import JsonDict
from utils.time import utc_now_iso

logger = logging.getLogger(__name__)

T = TypeVar("T")


def config_default(value: T | None, name: str) -> T:
	"""显式传值优先；只有 ``None`` 才现读 ``config.<name>``。

	TTL / 冷却这类参数只在 ``config`` 里定义一份，各 Store 构造时用它取默认值，
	不再各写一遍 ``if x is None: from config import X``。
	``0`` 是合法值（不冷却 / 立即过期），所以判的是 ``is None`` 而不是 ``or``。
	"""
	if value is not None:
		return value
	import config

	return getattr(config, name)



class JsonStore:
	"""单个 JSON 文件的最小存储骨架。"""

	# 业务数据在 JSON 顶层的键名，例如 "authors" / "furry_request"
	DATA_KEY = "items"

	def __init__(self, path: str | Path, *, data_key: str | None = None) -> None:
		self.path = Path(path)
		self._data_key = data_key or self.DATA_KEY
		# 可重入的跨进程锁：各 Store 里所有 `with self._lock:` 自动带上进程间互斥
		self._lock = _lock_for_path(self.path)
		self._mtime: float = 0.0
		self._items: JsonDict = JsonDict()
		self.path.parent.mkdir(parents=True, exist_ok=True)
		with self._lock:
			if not self.path.exists():
				self._write_empty()
			self.reload(force=True)

	# ----- 子类必须/可选覆写 -----
	def _normalize(self, info: Any) -> JsonDict | None:
		"""把一条记录转换成统一结构；返回 None 表示丢弃。"""
		if isinstance(info, dict):
			return JsonDict.from_obj(info)
		return None

	def _prune(self) -> None:
		"""丢弃过期记录；子类按需覆写。"""
		return None

	# ----- 内部工具 -----
	def _snapshot(self) -> JsonDict:
		return JsonDict({k: self._items[k] for k in sorted(self._items.keys())})

	def _payload(self) -> JsonDict:
		return JsonDict(
			updated_at=utc_now_iso(),
			**{self._data_key: self._snapshot()},
		)

	def _write_payload(self, payload: JsonDict) -> None:
		"""原子写：同目录临时文件 + os.replace，避免半个 JSON。"""
		text = json.dumps(payload, ensure_ascii=False, indent=4)
		with self._lock:
			self.path.parent.mkdir(parents=True, exist_ok=True)
			fd, tmp_name = tempfile.mkstemp(
				prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent)
			try:
				with os.fdopen(fd, "w", encoding="utf-8") as f:
					f.write(text)
					f.flush()
					os.fsync(f.fileno())
				os.replace(tmp_name, self.path)
			except Exception:
				try:
					os.unlink(tmp_name)
				except OSError:
					pass
				raise
			self._mtime = self.path.stat().st_mtime

	def _write_empty(self) -> None:
		self._write_payload(self._payload())

	# ----- 读写 -----
	def reload(self, force: bool = False) -> bool:
		"""文件有变更时重新加载。返回是否真的读了磁盘。"""
		with self._lock:
			if not self.path.exists():
				self._write_empty()
				return True
			mtime = self.path.stat().st_mtime
			if not force and mtime == self._mtime:
				return False
			try:
				data = JsonDict.from_obj(
					json.loads(self.path.read_text(encoding="utf-8")))
			except Exception:
				logger.exception("读取 JSON 存储失败：%s", self.path)
				raise
			if not isinstance(data, dict):
				raise ValueError(f"JSON 存储顶层不是对象：{self.path}")

			raw = data.get(self._data_key) or {}
			items = JsonDict()
			if isinstance(raw, dict):
				for key, info in raw.items():
					normalized = self._normalize(info)
					if normalized is not None:
						items[str(key)] = normalized
			self._items = items
			self._mtime = mtime
			self._prune()
			return True

	def _maybe_reload(self) -> None:
		try:
			if self.path.exists() and self.path.stat().st_mtime != self._mtime:
				self.reload(force=True)
		except OSError:
			logger.debug("检查 JSON 存储变更失败：%s", self.path, exc_info=True)

	def _persist(self) -> None:
		with self._lock:
			self._prune()
			self._write_payload(self._payload())

	def remove(self, key: str | int) -> bool:
		"""按 key 删除一条记录；不存在返回 False，存在时只写一次盘。"""
		with self._lock:
			self._maybe_reload()
			name = str(key)
			if name not in self._items:
				return False
			del self._items[name]
			self._persist()
			return True
