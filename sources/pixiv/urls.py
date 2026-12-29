from __future__ import annotations

from sources.utils import IdRule


NOVEL_PATTERN = r"(?:https?://)?(?:www\.)?pixiv\.net/novel/show\.php\?id=(\d+)"
SERIES_PATTERN = r"(?:https?://)?(?:www\.)?pixiv\.net/novel/series/(\d+)"
AUTHOR_PATTERN = r"(?:https?://)?(?:www\.)?pixiv\.net/users?/(\d+)"

NOVEL = IdRule(NOVEL_PATTERN, "小说")
SERIES = IdRule(SERIES_PATTERN, "系列")
AUTHOR = IdRule(AUTHOR_PATTERN, "作者")


def url_novel(novel_id: str | int) -> str:
	return f"https://www.pixiv.net/novel/show.php?id={novel_id}"


def url_series(series_id: str | int) -> str:
	return f"https://www.pixiv.net/novel/series/{series_id}"


def url_author(author_id: str | int) -> str:
	return f"https://www.pixiv.net/users/{author_id}"
