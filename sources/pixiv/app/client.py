"""Pixiv App API 同步客户端，外面包一层 asyncio.to_thread。"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

from sources.pixiv.app.parse import novel_entries
from sources.pixiv.app.tokens import TokenRoundRobin
from sources.pixiv.errors import PixivAuthError, PixivNetworkError


logger = logging.getLogger(__name__)


_SERIES_QUERY = {"series_id", "last_order", "filter"}
_AUTHOR_QUERY = {"user_id", "restrict", "offset"}


def parse_next_url(next_url: str | None, allowed: set[str] | None = None) -> dict[str, str] | None:
	if not next_url:
		return None
	query = parse_qs(urlparse(str(next_url)).query)
	parsed = {key: values[0] for key, values in query.items() if values}
	if allowed is not None:
		parsed = {key: value for key, value in parsed.items() if key in allowed}
	return parsed or None


class PixivClient:
	def __init__(self, tokens: list[str] | None = None, pool: TokenRoundRobin | None = None) -> None:
		if tokens is None and pool is None:
			from config import PIXIV_TOKENS
			tokens = PIXIV_TOKENS
		self._pool = pool or TokenRoundRobin(tokens)
		self._io = threading.Lock()

	def _call(self, method_name: str, *args: Any, **kwargs: Any) -> Any:
		try:
			with self._io:
				api = self._pool.get_api()
				return getattr(api, method_name)(*args, **kwargs)
		except PixivAuthError:
			raise
		except Exception as exc:
			raise PixivNetworkError("Pixiv 请求失败，请稍后重试") from exc

	def _pages(
		self,
		first: Callable[[], Any],
		again: Callable[[dict[str, str]], Any],
		*,
		allowed: set[str],
	) -> list[Any]:
		response = first()
		entries = novel_entries(response)
		seen = {id(response)}
		nxt = parse_next_url(self._next_url(response), allowed)
		while nxt:
			response = again(nxt)
			if response is None or id(response) in seen:
				break
			seen.add(id(response))
			entries.extend(novel_entries(response))
			nxt = parse_next_url(self._next_url(response), allowed)
		return entries

	@staticmethod
	def _next_url(response: Any) -> str | None:
		if isinstance(response, dict):
			return response.get("next_url")
		return getattr(response, "next_url", None)

	def novel_detail(self, novel_id: str | int) -> Any:
		return self._call("novel_detail", novel_id)

	def novel_text(self, novel_id: str | int) -> Any:
		return self._call("novel_text", novel_id)

	def series_entries(self, series_id: str | int) -> tuple[Any, list[Any]]:
		first = self._call("novel_series", series_id)
		entries = self._pages(
			lambda: first,
			lambda qs: self._call("novel_series", **qs),
			allowed=_SERIES_QUERY,
		)
		return first, entries

	def author_profile(self, author_id: str | int) -> Any:
		return self._call("user_detail", author_id)

	def author_novels(self, author_id: str | int) -> list[Any]:
		return self._pages(
			lambda: self._call("user_novels", author_id),
			lambda qs: self._call("user_novels", **qs),
			allowed=_AUTHOR_QUERY,
		)

	async def get_novel(self, novel_id: str | int) -> tuple[Any, Any]:
		detail = await asyncio.to_thread(self.novel_detail, novel_id)
		text = await asyncio.to_thread(self.novel_text, novel_id)
		return detail, text

	async def get_series(self, series_id: str | int) -> tuple[Any, list[Any]]:
		return await asyncio.to_thread(self.series_entries, series_id)

	async def get_author(self, author_id: str | int) -> tuple[Any, list[Any]]:
		profile = await asyncio.to_thread(self.author_profile, author_id)
		novels = await asyncio.to_thread(self.author_novels, author_id)
		return profile, novels
