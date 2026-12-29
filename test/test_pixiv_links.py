"""Linpx / FurryNovel 链接归一成 Pixiv 原站链接。"""

from sources.pixiv import PixivSource
from sources.pixiv.links import normalize_link
from sources.pixiv.urls import AUTHOR, NOVEL, SERIES


NOVEL_ID = "18012577"
SERIES_ID = "16181401"
AUTHOR_ID = "130586197"
NOVEL_LINK = f"https://www.pixiv.net/novel/show.php?id={NOVEL_ID}"
SERIES_LINK = f"https://www.pixiv.net/novel/series/{SERIES_ID}"
AUTHOR_LINK = f"https://www.pixiv.net/users/{AUTHOR_ID}"


def test_normalize_linpx_links() -> None:
	assert normalize_link(f"https://linpx.ink/pixiv/novel/{NOVEL_ID}") == NOVEL_LINK
	assert normalize_link(f"https://linpx.ink/pn/{NOVEL_ID}") == NOVEL_LINK
	assert normalize_link(f"https://api.linpx.ink/pixiv/novel/{NOVEL_ID}/cache") == NOVEL_LINK
	assert normalize_link(f"https://furrynovel.ink/pixiv/novel/{NOVEL_ID}") == NOVEL_LINK
	assert normalize_link(f"https://linpx.ink/pixiv/series/{SERIES_ID}") == SERIES_LINK
	assert normalize_link(f"https://api.linpx.ink/pixiv/series/{SERIES_ID}") == SERIES_LINK
	assert normalize_link(f"https://linpx.ink/pixiv/user/{AUTHOR_ID}/cache") == AUTHOR_LINK
	assert normalize_link(f"https://linpx.ink/pu/{AUTHOR_ID}") == AUTHOR_LINK
	assert normalize_link(f"https://furrynovel.xyz/pixiv/user/{AUTHOR_ID}") == AUTHOR_LINK
	assert normalize_link(NOVEL_LINK) == NOVEL_LINK
	assert normalize_link("https://example.com/novel/1") == "https://example.com/novel/1"


def test_source_treats_linpx_as_pixiv() -> None:
	source = PixivSource()
	novel = f"https://www.linpx.ink/pn/{NOVEL_ID}"
	series = f"https://linpx.ink/pixiv/series/{SERIES_ID}"
	author = f"https://api.furrynovel.ink/pixiv/user/{AUTHOR_ID}/cache"

	assert source.can_handle(novel) is True
	assert source.is_novel_link(novel) is True
	assert source.is_series_link(novel) is False
	assert source.is_author_link(author) is True
	assert source.is_series_link(series) is True
	assert source.require_id(novel, NOVEL) == NOVEL_ID
	assert source.require_id(series, SERIES) == SERIES_ID
	assert source.require_id(author, AUTHOR) == AUTHOR_ID
	assert source.can_handle(NOVEL_ID) is False
	assert source.require_id(NOVEL_ID, NOVEL) == NOVEL_ID
