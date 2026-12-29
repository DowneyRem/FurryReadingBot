"""PIXIV_API 选择 App、Web，或在登录失败时改走 Web。"""

from __future__ import annotations

import asyncio

from sources.base import Novel
from sources.pixiv.backend import FallbackBackend, make_backend
from sources.pixiv.errors import PixivAuthError, PixivNotFoundError


def run(coro):
	return asyncio.run(coro)


def _novel(title: str) -> Novel:
	return Novel(
		novel_id="9",
		novel_url="https://www.pixiv.net/novel/show.php?id=9",
		novel_title=title,
		series_id=None,
		series_url=None,
		series_title=None,
		author_id="7",
		author_url="https://www.pixiv.net/users/7",
		author_name="作者",
		caption="",
		content="正文",
		tags=[],
		like_count=0,
		read_count=0,
		comment_count=0,
		create_date="",
	)


class FakeBackend:
	def __init__(self, novel: Novel | None = None, error: Exception | None = None) -> None:
		self.novel = novel
		self.error = error
		self.calls = 0

	async def fetch_novel(self, novel_id: str) -> Novel:
		self.calls += 1
		if self.error is not None:
			raise self.error
		assert self.novel is not None
		return self.novel

	async def fetch_series(self, series_id: str):
		raise AssertionError("series")

	async def fetch_author(self, author_id: str):
		raise AssertionError("author")


def test_make_backend_keeps_app_or_web() -> None:
	app = FakeBackend()
	web = FakeBackend()

	assert make_backend("app", app=app, web=web) is app
	assert make_backend("web", app=app, web=web) is web


def test_auto_falls_back_only_on_auth_error() -> None:
	app = FakeBackend(error=PixivAuthError("令牌失效"))
	web = FakeBackend(novel=_novel("网页"))
	backend = FallbackBackend(app, web)

	novel = run(backend.fetch_novel("9"))

	assert novel.novel_title == "网页"
	assert app.calls == 1
	assert web.calls == 1

	missing = FakeBackend(error=PixivNotFoundError("没有"))
	web.calls = 0
	try:
		run(FallbackBackend(missing, web).fetch_novel("9"))
	except PixivNotFoundError:
		assert web.calls == 0
		return
	raise AssertionError("作品不存在不应该改走 Web")
