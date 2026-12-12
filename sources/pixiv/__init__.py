from __future__ import annotations

from sources.base import Novel, Series, Author, NovelSource
from sources.utils import IdRule, get_id
from sources.pixiv.client import PixivClient
from sources.pixiv.errors import PixivParseError
from sources.pixiv.links import normalize_link
from sources.pixiv.parse import json_to_novel, json_to_series, json_to_author
from sources.pixiv.config import AUTHOR, NOVEL, SERIES


class PixivSource(NovelSource):
	"""Pixiv 原站直链；Linpx 代理链接会先归一成原站链接再按 Pixiv 解析。

	Cookie 可选，R18 正文需要登录态。
	"""
	name = "Pixiv"
	parse_error = PixivParseError

	def __init__(self, client: PixivClient | None = None) -> None:
		self.client = client or PixivClient()
	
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
		novel_id = self.require_id(link, NOVEL)
		data = await self.client.get_novel(novel_id)
		return json_to_novel(data)


	async def fetch_series(self, link: str) -> Series:
		series_id = self.require_id(link, SERIES)
		data = await self.client.get_series(series_id)
		series = json_to_series(data)

		# 系列详情不带章节列表：content_titles 一次拿全 ID + 标题，比逐页拉正文省请求。
		# available=false 的章节（未公开 / 当前账号看不到）要跳过，
		# 否则会在抓正文时失败，白白拖累整个系列。
		titles = await self.client.get_series_titles(series_id)
		available = [item for item in titles if item.available is not False]
		series.novel_ids = [str(item.id) for item in available]
		series.novel_titles = [str(item.title or "") for item in available]
		if not series.total or len(available) != len(titles):
			series.total = len(series.novel_ids)

		# 系列接口不带点赞 / 阅读量，用首篇补齐；系列为空（刚建 / 作者清空）时没有首篇可抓
		if series.novel_ids:
			novel = await self.fetch_novel(series.novel_ids[0])
			series.like_count = novel.like_count
			series.read_count = novel.read_count
			series.comment_count = novel.comment_count
			series.tags.extend(novel.tags)
			series.tags = list(set(series.tags))
		return series


	async def fetch_author(self, link: str) -> Author:
		author_id = self.require_id(link, AUTHOR)
		# 资料（名字 / 头像 / 简介）和全部作品 ID 是两个接口，合并交给解析层
		profile = await self.client.get_author(author_id)
		works = await self.client.get_author_works(author_id)
		return json_to_author(profile, works)


	async def fetch_author_latest(self, link: str) -> Author:
		"""作者资料 + 最新作品摘要（`works/latest`，按最新顺序返回作品 ID）。

		不属于 `NovelSource` 接口，供只需要「作者最新作品」的调用方使用。
		"""
		author_id = self.require_id(link, AUTHOR)
		profile = await self.client.get_author(author_id)
		works = await self.client.get_author_works_latest(author_id)
		return json_to_author(profile, works)

	