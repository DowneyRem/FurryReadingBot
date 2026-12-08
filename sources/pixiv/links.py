"""Linpx 链接 → Pixiv 原站链接"""

from __future__ import annotations

from sources.linpx.config import AUTHOR, NOVEL, SERIES
from sources.pixiv.urls import url_author, url_novel, url_series
from sources.utils import get_id


def normalize_link(link: str) -> str:
	"""Linpx 链接换成等价 Pixiv 原站链接"""
	if item_id := get_id(link, SERIES.pattern):
		return url_series(item_id)
	if item_id := get_id(link, NOVEL.pattern):
		return url_novel(item_id)
	if item_id := get_id(link, AUTHOR.pattern):
		return url_author(item_id)
	return link
