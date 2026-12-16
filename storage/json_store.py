"""JSON 文件存储基类：原子写、mtime 热加载、跨进程锁、备份回退、prune 钩子。

各业务 Store（authors / furry_request / black_request / file_cache / share_records）
只需要声明数据键、实现 ``_normalize``（必要时 ``_prune``），
其余读写与并发细节全部复用这里。

写保护：

  - ``self._lock`` 是可重入的跨进程锁（见 ``storage/file_lock.py``），“重载 → 改内存
    → 整份重写”整个临界区都在锁内：Bot 与独立脚本（如 ``script/sync_linpx.py``）
    同时写同一个 JSON 时不会互相覆盖；
  - 每次写主文件前先把当前内容留一份 ``<name>.bak``；主文件解析失败时改名留证
    （``<name>.corrupt-<时间戳>``）再从 ``.bak`` 恢复；连备份都不可用就按空结构继续，
    不让一个坏文件把整个进程打死。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import time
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

	def _backup_path(self) -> Path:
		"""上一版已知可解析内容的备份路径（与主文件同目录）。"""
		return self.path.with_name(self.path.name + ".bak")

	def _write_payload(self, payload: JsonDict) -> None:
		"""原子写：先把当前文件备份成 ``.bak``，再同目录临时文件 + os.replace。"""
		text = json.dumps(payload, ensure_ascii=False, indent=4)
		with self._lock:
			self._backup_current()
			self._atomic_write_text(text)

	def _backup_current(self) -> None:
		"""把当前主文件复制成 ``.bak``；主文件不存在（首次写入）时跳过。

		拷贝也走临时文件 + replace，避免半份备份；备份失败只记日志，不拦住正常写入。
		"""
		if not self.path.exists():
			return
		backup = self._backup_path()
		try:
			fd, tmp_name = tempfile.mkstemp(
				prefix=f".{backup.name}.", suffix=".tmp", dir=backup.parent)
			os.close(fd)
			try:
				shutil.copyfile(self.path, tmp_name)
				os.replace(tmp_name, backup)
			except Exception:
				try:
					os.unlink(tmp_name)
				except OSError:
					pass
				raise
		except OSError:
			logger.warning(
				"写入 JSON 前备份失败，继续写主文件：%s", self.path, exc_info=True)

	def _atomic_write_text(self, text: str) -> None:
		"""同目录临时文件 + fsync + os.replace，读方永远看到完整文件。"""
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
	def _parse_text(self, text: str, path: Path) -> JsonDict:
		"""解析 JSON 文本并要求顶层是对象；语法/编码/类型不对算「损坏」，抛 ``ValueError``。"""
		data = JsonDict.from_obj(json.loads(text))
		if not isinstance(data, dict):
			raise ValueError(f"JSON 存储顶层不是对象：{path}")
		return data

	def _parse_file(self, path: Path) -> JsonDict:
		try:
			text = path.read_text(encoding="utf-8")
		except OSError:
			logger.exception("读取 JSON 存储失败：%s", path)
			raise
		return self._parse_text(text, path)

	def _current_mtime(self) -> float:
		try:
			return self.path.stat().st_mtime
		except OSError:
			return 0.0

	def _quarantine(self, path: Path) -> Path:
		"""把坏文件改名留证（同目录 + 时间戳）；改名失败时返回原路径。"""
		stamp = time.strftime("%Y%m%d-%H%M%S")
		target = path.with_name(f"{path.name}.corrupt-{stamp}")
		index = 1
		while target.exists():
			target = path.with_name(f"{path.name}.corrupt-{stamp}-{index}")
			index += 1
		try:
			os.replace(path, target)
		except OSError:
			logger.exception("转存损坏文件失败：%s", path)
			return path
		return target

	def _read_payload(self) -> JsonDict:
		"""解析主文件；损坏时改名留证 → 从 ``.bak`` 回退 → 都不行就按空结构继续。"""
		try:
			return self._parse_file(self.path)
		except ValueError as error:
			corrupt = self._quarantine(self.path)
			logger.error(
				"读取 JSON 存储失败：%s（已转存为 %s）：%s",
				self.path, corrupt, error, exc_info=True)

		backup = self._backup_path()
		if backup.exists():
			try:
				text = backup.read_text(encoding="utf-8")
				data = self._parse_text(text, backup)
			except ValueError as error:
				bak_corrupt = self._quarantine(backup)
				logger.error(
					"备份也无法解析：%s（已转存为 %s）：%s",
					backup, bak_corrupt, error)
			except OSError as error:
				logger.warning("读取备份失败：%s（%s）", backup, error)
			else:
				try:
					self._atomic_write_text(text)
				except OSError as error:
					# 修不回主文件也先用备份数据继续，下一次写会重新落盘
					logger.warning(
						"用备份修复主文件失败：%s（%s）", self.path, error)
				logger.warning(
					"已从备份恢复 JSON 存储：%s（备份 %s）", self.path, backup)
				return data

		logger.error("没有可用备份，按空结构继续：%s", self.path)
		return JsonDict()

	def reload(self, force: bool = False) -> bool:
		"""文件有变更时重新加载。返回是否真的读了磁盘。"""
		with self._lock:
			if not self.path.exists():
				self._write_empty()
				return True
			mtime = self.path.stat().st_mtime
			if not force and mtime == self._mtime:
				return False
			data = self._read_payload()

			raw = data.get(self._data_key) or {}
			items = JsonDict()
			if isinstance(raw, dict):
				for key, info in raw.items():
					normalized = self._normalize(info)
					if normalized is not None:
						items[str(key)] = normalized
			self._items = items
			# 恢复 / 留证会改主文件（甚至让它暂时不存在），以当前磁盘状态为准
			self._mtime = self._current_mtime()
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
