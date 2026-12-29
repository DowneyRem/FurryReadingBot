"""选择 App API 还是 Web API。链接路由不参与这个选择。"""

from __future__ import annotations

import logging

import config
from sources.base import Author, Novel, Series
from sources.pixiv.app.backend import AppBackend
from sources.pixiv.errors import PixivAuthError
from sources.pixiv.web.backend import WebBackend


logger = logging.getLogger(__name__)

API_MODES = ("app", "web", "auto")


class FallbackBackend:
	"""先走 App。刷新令牌不可用时再走 Web。作品不存在不会改道。"""

	def __init__(self, primary: AppBackend, secondary: WebBackend) -> None:
		self.primary = primary
		self.secondary = secondary

	async def fetch_novel(self, novel_id: str) -> Novel:
		return await self._call("fetch_novel", novel_id)

	async def fetch_series(self, series_id: str) -> Series:
		return await self._call("fetch_series", series_id)

	async def fetch_author(self, author_id: str) -> Author:
		return await self._call("fetch_author", author_id)

	async def _call(self, name: str, item_id: str):
		try:
			return await getattr(self.primary, name)(item_id)
		except PixivAuthError:
			logger.warning("App API 登录失败，改走 Web API：%s %s", name, item_id)
			return await getattr(self.secondary, name)(item_id)


def normalize_api_mode(mode: str | None) -> str:
	text = (mode if mode is not None else config.PIXIV_API).strip().lower() or "app"
	if text not in API_MODES:
		raise PixivAuthError("PIXIV_API 只能是 app、web 或 auto")
	return text


def make_backend(mode: str | None = None, *, app: AppBackend | None = None, web: WebBackend | None = None):
	selected = normalize_api_mode(mode)
	if selected == "web":
		return web or WebBackend()
	primary = app or AppBackend()
	if selected == "app":
		return primary
	return FallbackBackend(primary, web or WebBackend())
