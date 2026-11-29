"""WebDAV 归档：分享成功后把单个文件上传到网盘。

只保留一条链路：**单网盘、按 ``root/小说/年/月/文件名`` 归档**。
列表 / 下载属于本地导出脚本（`script/webdav_export.py`），不经过这里；
删除、状态检查、多网盘、加密压缩都不在项目范围内。

本模块不 import telegram，便于单测；配置在构造时从 `config` 读。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable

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
	) -> None:
		self._config = config if config is not None else load_config()
		self._factory = client_factory
		self._now = now

	@property
	def enabled(self) -> bool:
		return self._config is not None

	def remote_path(self, name: str) -> str:
		"""归档路径：``root/小说/YYYY/MM/文件名``。"""
		if self._config is None:
			raise RuntimeError("未配置 WEBDAV_BASEURL")
		moment = self._now or datetime.now()
		filename = PurePosixPath(join_path(name)).name
		return self._config.remote(
			f"{moment.year:04d}", f"{moment.month:02d}", filename)

	async def upload(self, path: str | Path) -> WebDAVResult:
		"""上传一个文件；失败不抛，翻译成 ``ok=False`` 的结果。"""
		config = self._config
		if config is None:
			raise RuntimeError("未配置 WEBDAV_BASEURL")

		source = Path(path)
		if not source.is_file():
			raise FileNotFoundError(source)
		remote = self.remote_path(source.name)

		try:
			client = self._factory(config)
			try:
				await client.upload(source, remote)
			finally:
				await client.close()
		except Exception as error:
			logger.warning(
				"WebDAV 归档失败 %s：%s", source.name, error, exc_info=error)
			return WebDAVResult(False, remote, str(error))
		return WebDAVResult(True, remote)
