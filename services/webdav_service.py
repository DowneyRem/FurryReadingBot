"""WebDAV 归档：仅在「确认进入正式频道」时上传长期区。

上传时机（业务约定）：
  1. 用户公开 / 匿名分享且发到正式频道；
  2. 中转频道管理员 cfy 放行。

不再使用「待确认」临时区，也不再 MOVE / 定时清理临时文件。
列表 / 下载属于本地导出脚本（`script/webdav_export.py`），不经过这里。

本模块不 import telegram，便于单测；配置在构造时从 `config` 读。
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import AsyncIterator, Callable

from infra.webdav import WebDAVClient, WebDAVConfig, join_path


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WebDAVResult:
	"""一次归档的结果。"""

	ok: bool
	remote_path: str = ""
	detail: str = ""


def load_config() -> WebDAVConfig | None:
	"""按当前 ``config`` 构造单网盘配置；未配置返回 ``None``。"""
	from config import (
		WEBDAV_BASEURL,
		WEBDAV_PASSWORD,
		WEBDAV_ROOT,
		WEBDAV_USERNAME,
	)

	if not WEBDAV_BASEURL:
		return None
	return WebDAVConfig(
		base_url=WEBDAV_BASEURL,
		username=WEBDAV_USERNAME,
		password=WEBDAV_PASSWORD,
		root=WEBDAV_ROOT,
	)


class WebDAVService:
	"""分享归档的统一入口；``client_factory`` 供测试注入替身。"""

	def __init__(
		self,
		config: WebDAVConfig | None = None,
		*,
		client_factory: Callable[[WebDAVConfig], WebDAVClient] = WebDAVClient,
		now: datetime | None = None,
		official_dir: str | None = None,
	) -> None:
		self._config = config if config is not None else load_config()
		self._factory = client_factory
		self._now = now
		from config import WEBDAV_OFFICIAL_DIR

		self._official_dir = (
			official_dir if official_dir is not None else WEBDAV_OFFICIAL_DIR)

	@property
	def enabled(self) -> bool:
		return self._config is not None

	def _require_config(self) -> WebDAVConfig:
		"""业务方法统一从这里拿配置：未配置时保持抛 ``RuntimeError`` 的既有契约。"""
		if self._config is None:
			raise RuntimeError("未配置 WEBDAV_BASEURL")
		return self._config

	@asynccontextmanager
	async def _client(self) -> AsyncIterator[WebDAVClient]:
		"""按需建客户端、退出时关闭。"""
		client = self._factory(self._require_config())
		try:
			yield client
		finally:
			await client.close()

	def _moment(self) -> datetime:
		return self._now or datetime.now()

	def remote_path(self, name: str) -> str:
		"""长期区路径：``root/小说/YYYY/MM/文件名``。"""
		filename = PurePosixPath(join_path(name)).name
		moment = self._moment()
		return self._require_config().remote(
			f"{moment.year:04d}", f"{moment.month:02d}", filename,
			category=self._official_dir)

	async def upload(self, path: str | Path) -> WebDAVResult:
		"""上传一个文件到长期区；失败不抛，翻译成 ``ok=False`` 的结果。"""
		source = Path(path)
		if not source.is_file():
			raise FileNotFoundError(source)
		remote = self.remote_path(source.name)
		self._require_config()

		try:
			async with self._client() as client:
				await client.upload(source, remote)
		except Exception as error:
			logger.warning(
				"WebDAV 上传失败 %s → %s：%s",
				source.name, remote, error, exc_info=error)
			return WebDAVResult(False, remote, str(error))
		return WebDAVResult(True, remote)
