"""Linpx / FurryNovel 链接换成等价的 Pixiv 原站链接。"""

from __future__ import annotations

from sources.pixiv.urls import url_author, url_novel, url_series
from sources.utils import get_id


# linpx.ink / furrynovel.ink / .xyz，含 www 与 api 子域
_HOST = r"(?:https?://)?(?:www\.|api\.)?(?:linpx|furrynovel)\.(?:ink|xyz)"
_NOVEL = rf"{_HOST}/(?:pn|pixiv/novel)/(\d+)"
_SERIES = rf"{_HOST}/pixiv/series/(\d+)"
_AUTHOR = rf"{_HOST}/(?:pu|pixiv/user)/(\d+)(?:/cache)?"


def normalize_link(link: str) -> str:
	"""认得出的 Linpx 链接换成 Pixiv 原站链接；其余原样返回。"""
	if item_id := get_id(link, _SERIES):
		return url_series(item_id)
	if item_id := get_id(link, _NOVEL):
		return url_novel(item_id)
	if item_id := get_id(link, _AUTHOR):
		return url_author(item_id)
	return link
