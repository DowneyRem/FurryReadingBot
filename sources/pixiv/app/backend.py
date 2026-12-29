"""App API 后端：刷新令牌，同步 pixivpy3，外面用线程。"""

from __future__ import annotations

from sources.base import Author, Novel, Series
from sources.pixiv.app.client import PixivClient
from sources.pixiv.app.parse import author_from_responses, novel_from_response, novel_text, series_from_response


class AppBackend:
	def __init__(self, client: PixivClient | None = None) -> None:
		self.client = client or PixivClient()

	async def fetch_novel(self, novel_id: str) -> Novel:
		detail, text = await self.client.get_novel(novel_id)
		return novel_from_response(detail, novel_text(text))

	async def fetch_series(self, series_id: str) -> Series:
		detail, entries = await self.client.get_series(series_id)
		return series_from_response(detail, entries)

	async def fetch_author(self, author_id: str) -> Author:
		profile, entries = await self.client.get_author(author_id)
		return author_from_responses(profile, entries)
