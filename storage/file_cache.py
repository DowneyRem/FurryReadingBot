"""Telegram file_id 缓存：按业务 key 存储，支持 TTL，热加载。"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from pathlib import Path
from typing import Any

from storage.json_store import JsonStore, config_default
from utils.json import JsonDict
from utils.time import is_expired, utc_now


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
			# WebDAV 临时区路径（root/待确认/年/月/文件名）：确认分享后 MOVE 到长期区
			remote_path=str(info.get("remote_path") or ""),
			uploaded_at=str(info.get("uploaded_at") or ""),
			expires_at=str(info.get("expires_at") or ""),
		)

	def _prune(self) -> None:
		"""丢弃已过期的缓存条目，避免文件无限增长。

		``expires_at`` 解析不出来（升级前写入的旧条目）时**保留**：老缓存还能用，
		下次上传会补上新的到期时间；缓存条目本身也可以随时重建，不像业务数据那样必须删。
		"""
		now = utc_now()
		expired = [
			key for key, info in self._items.items()
			if is_expired(str(info.expires_at or ""), now=now)
		]
		for key in expired:
			del self._items[key]

	@staticmethod
	def make_key(kind: str, item_id: str, file_type: str) -> str:
		return f"{kind}:{item_id}:{file_type}"

	def get_valid(self, key: str) -> JsonDict | None:
		self._maybe_reload()
		with self._lock:
			info = self._items.get(str(key))
			if not info or not info.file_id:
				return None
			if is_expired(str(info.expires_at or "")):
				del self._items[str(key)]
				self._persist()
				return None
			return info

	def set(
		self,
		key: str,
		file_id: str,
		*,
		file_name: str = "",
		caption: str = "",
		link: str = "",
		author_id: str | int = "",
		author_name: str = "",
		score: float | None = None,
		tags: Iterable[str] | None = None,
		remote_path: str = "",
	) -> None:
		if not file_id:
			return
		now = utc_now()
		expires = now + timedelta(days=self.default_ttl_days)
		with self._lock:
			self._maybe_reload()
			self._items[str(key)] = JsonDict(
				file_id=file_id,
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
				remote_path=remote_path or "",
				uploaded_at=now.strftime("%Y-%m-%dT%H:%M:%S%z"),
				expires_at=expires.strftime("%Y-%m-%dT%H:%M:%S%z"),
			)
			self._persist()

	def clear_remote_path(self, key: str) -> None:
		"""把临时区路径清空：文件已转正 / 已拒绝 / 已过期，避免下次重复 MOVE。"""
		with self._lock:
			self._maybe_reload()
			info = self._items.get(str(key))
			if info is None or not info.get("remote_path"):
				return
			info["remote_path"] = ""
			self._persist()


_default_cache: FileCacheStore | None = None


def get_file_cache() -> FileCacheStore:
	"""进程内共享的 file_id 缓存；TTL 走 config.FILE_CACHE_TTL_DAYS。"""
	global _default_cache
	if _default_cache is None:
		_default_cache = FileCacheStore()
	return _default_cache
