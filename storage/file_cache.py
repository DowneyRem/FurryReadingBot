"""Telegram file_id 缓存：按业务 key 存储，支持 TTL，热加载。

过期清理缓存条目时，一并删除仍挂在条目上的本地源文件，
避免 file_id 已失效后本地 work 目录长期堆积。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import timedelta
from pathlib import Path
from typing import Any

from infra.files import remove_file_sync
from storage.json_store import JsonStore, config_default
from utils.json import JsonDict
from utils.time import is_expired, utc_now


logger = logging.getLogger(__name__)

# 与 services.packaging.WORK_ROOT 一致：产物在 files/work/dl-xxx/file
_WORK_ROOT = Path(__file__).parent.parent.resolve() / "files" / "work"


def _delete_local_file(local_path: str) -> None:
	"""删本地产物；若在打包工作目录内则连同工作目录一起删。"""
	if not local_path:
		return
	path = Path(local_path)
	try:
		if path.parent.parent.resolve() == _WORK_ROOT:
			remove_file_sync(path.parent)
		else:
			remove_file_sync(path)
	except Exception:
		logger.exception("过期清理时删除本地文件失败 %s", local_path)


class FileCacheStore(JsonStore):
	"""
	统一缓存 4 种下载产物，key 格式：
	  novel:{id}:txt
	  series:{id}:txt
	  series:{id}:zip
	  author:{id}:zip
	"""

	DATA_KEY = "files"

	def __init__(self, path: Path | None = None, default_ttl_days: float | None = None) -> None:
		if path is None:
			path = Path(__file__).parent.parent.resolve() / "data" / "files_cache.json"
		# 默认值只在 config 里定义；0 也是合法值（立即过期），不能用 or 兜底
		self.default_ttl_days = config_default(
			default_ttl_days, "FILE_CACHE_TTL_DAYS")
		super().__init__(path)

	def _normalize(self, info: Any) -> JsonDict | None:
		if not isinstance(info, dict):
			return None
		return JsonDict(
			file_id=str(info.get("file_id") or ""),
			file_name=str(info.get("file_name") or ""),
			caption=str(info.get("caption") or ""),
			link=str(info.get("link") or ""),
			author_id=str(info.get("author_id") or ""),
			author_name=str(info.get("author_name") or ""),
			# 规范标签：分享时按它判断作品是否为兽人小说
			tags=tuple(
				tag.strip() for tag in (info.get("tags") or [])
				if isinstance(tag, str) and tag.strip()
			),
			score=info.get("score"),
			# 本地产物路径：无 file_id 时分享 / WebDAV 兜底直接读源文件
			local_path=str(info.get("local_path") or ""),
			uploaded_at=str(info.get("uploaded_at") or ""),
			expires_at=str(info.get("expires_at") or ""),
		)

	def _prune(self) -> None:
		"""丢弃已过期的缓存条目，并删除其本地源文件。

		``expires_at`` 解析不出来（升级前写入的旧条目）时**保留**：老缓存还能用，
		下次上传会补上新的到期时间。
		"""
		now = utc_now()
		expired = [
			(key, info) for key, info in self._items.items()
			if is_expired(str(info.expires_at or ""), now=now)
		]
		locals_to_drop: list[str] = []
		for key, info in expired:
			local = str(getattr(info, "local_path", None) or info.get("local_path") or "")
			if local:
				locals_to_drop.append(local)
			del self._items[key]
		for local in locals_to_drop:
			_delete_local_file(local)

	@staticmethod
	def make_key(kind: str, item_id: str, file_type: str) -> str:
		return f"{kind}:{item_id}:{file_type}"

	def get_valid(self, key: str) -> JsonDict | None:
		"""有效缓存：有 file_id，或本地源文件仍在（首次下载尚未拿到 file_id）。"""
		self._maybe_reload()
		with self._lock:
			info = self._items.get(str(key))
			if not info:
				return None
			if is_expired(str(info.expires_at or "")):
				local = str(info.local_path or "")
				del self._items[str(key)]
				self._persist()
				if local:
					_delete_local_file(local)
				return None
			if info.file_id:
				return info
			local = str(info.local_path or "")
			if local and Path(local).is_file():
				return info
			return None

	def set(
		self,
		key: str,
		file_id: str = "",
		*,
		file_name: str = "",
		caption: str = "",
		link: str = "",
		author_id: str | int = "",
		author_name: str = "",
		score: float | None = None,
		tags: Iterable[str] | None = None,
		local_path: str = "",
		persistent: bool = False,
		ttl_days: float | None = None,
	) -> None:
		# 至少要有一边：Telegram file_id，或尚未删掉的本地产物
		if not file_id and not local_path:
			return
		now = utc_now()
		# persistent=True：expires_at 留空，is_expired 对空串按「不过期」处理；
		# ttl_days 显式覆盖默认 TTL（0 也是合法值，不能用 or 兜底）
		if persistent:
			expires_at = ""
		else:
			days = self.default_ttl_days if ttl_days is None else ttl_days
			expires_at = (
				now + timedelta(days=days)
			).strftime("%Y-%m-%dT%H:%M:%S%z")
		with self._lock:
			self._maybe_reload()
			self._items[str(key)] = JsonDict(
				file_id=file_id or "",
				file_name=file_name or "",
				caption=caption or "",
				link=link or "",
				author_id=str(author_id or ""),
				author_name=author_name or "",
				tags=[
					tag.strip() for tag in (tags or [])
					if isinstance(tag, str) and tag.strip()
				],
				score=score,
				local_path=local_path or "",
				uploaded_at=now.strftime("%Y-%m-%dT%H:%M:%S%z"),
				expires_at=expires_at,
			)
			self._persist()

	def clear_local_path(self, key: str) -> None:
		"""本地源文件已删或已不再需要：清空路径，避免分享读到死路径。"""
		with self._lock:
			self._maybe_reload()
			info = self._items.get(str(key))
			if info is None or not info.get("local_path"):
				return
			info["local_path"] = ""
			self._persist()

	def delete(self, key: str) -> bool:
		"""删除整条缓存；返回是否真的删了（file_id 失效时重建用）。"""
		with self._lock:
			self._maybe_reload()
			removed = self._items.pop(str(key), None) is not None
			if removed:
				self._persist()
			return removed

	def update_file_id(self, key: str, file_id: str) -> None:
		"""补写 / 刷新 Telegram file_id（例如首次只有本地路径、分享后才拿到）。"""
		if not file_id:
			return
		with self._lock:
			self._maybe_reload()
			info = self._items.get(str(key))
			if info is None:
				return
			info["file_id"] = file_id
			self._persist()


_default_cache: FileCacheStore | None = None


def get_file_cache() -> FileCacheStore:
	"""进程内共享的 file_id 缓存；TTL 走 config.FILE_CACHE_TTL_DAYS。"""
	global _default_cache
	if _default_cache is None:
		_default_cache = FileCacheStore()
	return _default_cache
