from __future__ import annotations

from sources.base import Author, Novel, NovelSource, Series
from sources.pixiv.backend import make_backend
from sources.pixiv.errors import PixivParseError
from sources.pixiv.links import normalize_link
from sources.pixiv.urls import AUTHOR, NOVEL, SERIES
from sources.utils import IdRule, get_id


class PixivSource(NovelSource):
	"""Pixiv 小说、系列、作者。Linpx 链接先换成原站链接。

	数据走 App API 还是 Web API，由 PIXIV_API 决定，不靠链接区分。
	"""

	name = "Pixiv"
	parse_error = PixivParseError

	def __init__(self, backend=None) -> None:
		self._backend = backend

	def _api(self):
		if self._backend is None:
			self._backend = make_backend()
		return self._backend

	def is_novel_link(self, link: str) -> bool:
		return get_id(normalize_link(link), NOVEL.pattern) is not None

	def is_series_link(self, link: str) -> bool:
		return get_id(normalize_link(link), SERIES.pattern) is not None

	def is_author_link(self, link: str) -> bool:
		return get_id(normalize_link(link), AUTHOR.pattern) is not None

	def require_id(self, link: str, rule: IdRule) -> str:
		return super().require_id(normalize_link(link), rule)

	def can_handle(self, link: str) -> bool:
		return self.is_novel_link(link) or self.is_series_link(link) or self.is_author_link(link)

	async def fetch_novel(self, link: str) -> Novel:
		return await self._api().fetch_novel(self.require_id(link, NOVEL))

	async def fetch_series(self, link: str) -> Series:
		return await self._api().fetch_series(self.require_id(link, SERIES))

	async def fetch_author(self, link: str) -> Author:
		return await self._api().fetch_author(self.require_id(link, AUTHOR))

	async def fetch_author_latest(self, link: str) -> Author | None:
		"""作者资料 + 最新作品标签。申请自动核验在系列标签不足时用。

		``works/latest`` 只有 Web API。App 后端没有这个方法时返回 None。
		"""
		author_id = self.require_id(link, AUTHOR)
		backend = self._api()
		fetch = getattr(backend, "fetch_author_latest", None)
		if fetch is None:
			fetch = getattr(getattr(backend, "secondary", None), "fetch_author_latest", None)
		if fetch is None:
			return None
		return await fetch(author_id)
