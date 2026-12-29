"""Web API 后端：Cookie，www.pixiv.net/ajax。"""

from __future__ import annotations

from sources.base import Author, Novel, Series
from sources.pixiv.errors import PixivNotFoundError
from sources.pixiv.urls import url_novel
from sources.pixiv.web.client import PixivClient
from sources.pixiv.web.parse import json_to_author, json_to_novel, json_to_series


class WebBackend:
	def __init__(self, client: PixivClient | None = None) -> None:
		self.client = client or PixivClient()

	async def fetch_novel(self, novel_id: str) -> Novel:
		return json_to_novel(await self.client.get_novel(novel_id))

	async def fetch_series(self, series_id: str) -> Series:
		series = json_to_series(await self.client.get_series(series_id))
		titles = await self.client.get_series_titles(series_id)
		available = [item for item in titles if item.available is not False]
		if not available:
			raise PixivNotFoundError("这个系列里没有可以下载的章节")
		series.novel_ids = [str(item.id) for item in available if item.id]
		series.novel_titles = [str(item.title or "") for item in available]
		if series.novel_ids:
			series.novel_id = series.novel_ids[0]
			series.novel_url = url_novel(series.novel_id)
			series.novel_title = series.novel_titles[0]
		if not series.total or len(available) != len(titles):
			series.total = len(series.novel_ids)
		return series

	async def fetch_author(self, author_id: str) -> Author:
		profile = await self.client.get_author(author_id)
		works = await self.client.get_author_works(author_id)
		author = json_to_author(profile, works)
		if not author.novel_ids:
			raise PixivNotFoundError("该作者没有可以下载的小说")
		return author

	async def fetch_author_latest(self, author_id: str) -> Author:
		"""``works/latest``：系列标签不够时，用最近几篇作品的标签补申请核验。"""
		profile = await self.client.get_author(author_id)
		works = await self.client.get_author_works_latest(author_id)
		return json_to_author(profile, works)
