"""Pixiv 源：链接识别 / ID 解析 / fetch_* 组装与解析（不打真实网络）。

运行（在项目根目录）:
	.venv\\Scripts\\python.exe -m pytest test/test_pixiv.py -q

需要真实网络时先设环境变量（live 用例只取公开作品，不依赖 PIXIV_COOKIE）:
	$env:PIXIV_LIVE = "1"
"""

from __future__ import annotations

import asyncio
import os

import pytest

from sources import fetch, resolve_source
from sources.pixiv import PixivSource
from sources.pixiv.errors import PixivNotFoundError, PixivParseError
from sources.pixiv.links import normalize_link
from sources.pixiv.parse import json_to_author, json_to_novel, json_to_series
from utils.json import JsonDict


NOVEL_ID = "12345678"
SERIES_ID = "87654321"
AUTHOR_ID = "13572468"

NOVEL_LINK = f"https://www.pixiv.net/novel/show.php?id={NOVEL_ID}"
SERIES_LINK = f"https://www.pixiv.net/novel/series/{SERIES_ID}"
AUTHOR_LINK = f"https://www.pixiv.net/users/{AUTHOR_ID}"

LIVE = os.getenv("PIXIV_LIVE") == "1"
live = pytest.mark.skipif(not LIVE, reason="需要真实 Pixiv API：PIXIV_LIVE=1")
# 正文清洗已临时关闭：sources/pixiv/parse.py 里 format_pixiv_content() 被注释，
# content 原样返回。恢复清洗后删掉这个标记和 3 个 @skip_cleaning。
skip_cleaning = pytest.mark.skip(reason="正文清洗已临时关闭（parse.py 保留原始 content）")


def run(coro):
	return asyncio.run(coro)


def _envelope(body):
	return {"error": False, "message": "", "body": body}


def _novel_body(**overrides):
	body = {
		"id": NOVEL_ID,
		"title": "夜阑龙吟",
		"userId": AUTHOR_ID,
		"userName": "嘿，小兄弟",
		"description": "简介第一行<br />简介第二行",
		"content": "正文",
		# 小说详情里的 tags 是 `{authorId, isLocked, tags: [{tag, ...}], writable}` 外壳
		"tags": {
			"authorId": AUTHOR_ID,
			"isLocked": False,
			"tags": [{"tag": "原创", "locked": True}],
			"writable": False,
		},
		"bookmarkCount": 12,
		"viewCount": 345,
		"commentCount": 6,
		"seriesNavData": None,
		"coverUrl": "https://i.pximg.net/cover.jpg",
		"createDate": "2026-01-02T03:04:05+09:00",
		"language": "zh-cn",
	}
	body.update(overrides)
	return body


def _series_body(**overrides):
	body = {
		"id": SERIES_ID,
		"title": "系列名",
		"caption": "系列简介",
		"userId": AUTHOR_ID,
		"userName": "嘿，小兄弟",
		"firstNovelId": "1001",
		"publishedContentCount": 2,
		"tags": ["原创"],
	}
	body.update(overrides)
	return body


def _profile_body(**overrides):
	body = {
		"userId": AUTHOR_ID,
		"name": "嘿，小兄弟",
		"image": "https://i.pximg.net/user.jpg",
		"comment": "作者简介<br />第二行",
	}
	body.update(overrides)
	return body


def _works_body(**overrides):
	body = {
		"novels": {"1001": None, "1002": None},
		"novelSeries": [{"id": SERIES_ID, "title": "系列名"}],
	}
	body.update(overrides)
	return body


def _latest_works_body(**overrides):
	body = {
		"illusts": [],
		"novels": {
			"1002": {"id": "1002", "title": "第二章"},
			"1003": {"id": "1003", "title": "独立篇"},
		},
	}
	body.update(overrides)
	return body


class FakeClient:
	"""只实现 source 用到的 6 个方法，返回固定 envelope，并记录调用顺序。"""

	def __init__(self) -> None:
		self.calls: list[tuple[str, str]] = []
		self.novel = _envelope(_novel_body())
		self.series = _envelope(_series_body())
		self.titles = [{"id": "1001", "title": "第一章"}, {"id": "1002", "title": "第二章"}]
		self.profile = _envelope(_profile_body())
		self.works = _envelope(_works_body())
		self.latest_works = _envelope(_latest_works_body())

	async def get_novel(self, novel_id):
		self.calls.append(("novel", str(novel_id)))
		return JsonDict.from_obj(self.novel)

	async def get_series(self, series_id):
		self.calls.append(("series", str(series_id)))
		return JsonDict.from_obj(self.series)

	async def get_series_titles(self, series_id):
		self.calls.append(("titles", str(series_id)))
		return [JsonDict.from_obj(item) for item in self.titles]

	async def get_author(self, author_id):
		self.calls.append(("author", str(author_id)))
		return JsonDict.from_obj(self.profile)

	async def get_author_works(self, author_id):
		self.calls.append(("works", str(author_id)))
		return JsonDict.from_obj(self.works)

	async def get_author_works_latest(self, author_id):
		self.calls.append(("works_latest", str(author_id)))
		return JsonDict.from_obj(self.latest_works)


def _source() -> tuple[PixivSource, FakeClient]:
	client = FakeClient()
	return PixivSource(client=client), client


def test_can_handle() -> None:
	src, _ = _source()
	assert src.can_handle(NOVEL_LINK) is True
	assert src.can_handle(SERIES_LINK) is True
	assert src.can_handle(AUTHOR_LINK) is True
	assert src.can_handle(NOVEL_ID) is False  # 纯数字 ID 不是链接，先归一化再进来
	assert src.can_handle("不是链接") is False


def test_registered_in_sources() -> None:
	"""接入 bot：`resolve_source` 用注册表里的实例认出 Pixiv 三类链接。"""
	for link in (NOVEL_LINK, SERIES_LINK, AUTHOR_LINK):
		assert isinstance(resolve_source(link), PixivSource)
	# Linpx 链接先归一成 Pixiv 原站链接，仍由 PixivSource 解析
	linpx = f"https://linpx.ink/pixiv/novel/{NOVEL_ID}"
	assert isinstance(resolve_source(linpx), PixivSource)


def test_normalize_linpx_links() -> None:
	"""Linpx 小说 / 系列 / 作者链接都换成等价的 Pixiv 原站链接。"""
	assert normalize_link(f"https://linpx.ink/pixiv/novel/{NOVEL_ID}") == NOVEL_LINK
	assert normalize_link(f"https://linpx.ink/pn/{NOVEL_ID}") == NOVEL_LINK
	assert normalize_link(f"https://api.linpx.ink/pixiv/novel/{NOVEL_ID}/cache") == NOVEL_LINK
	assert normalize_link(f"https://furrynovel.ink/pixiv/novel/{NOVEL_ID}") == NOVEL_LINK
	assert normalize_link(f"https://linpx.ink/pixiv/series/{SERIES_ID}") == SERIES_LINK
	assert normalize_link(f"https://api.linpx.ink/pixiv/series/{SERIES_ID}") == SERIES_LINK
	assert normalize_link(f"https://linpx.ink/pixiv/user/{AUTHOR_ID}/cache") == AUTHOR_LINK
	assert normalize_link(f"https://furrynovel.xyz/pixiv/user/{AUTHOR_ID}") == AUTHOR_LINK
	# 原站链接与不认识的链接原样返回
	assert normalize_link(NOVEL_LINK) == NOVEL_LINK
	assert normalize_link("https://example.com/novel/1") == "https://example.com/novel/1"


def test_fetch_novel_accepts_link_and_id() -> None:
	src, client = _source()

	novel = run(src.fetch_novel(NOVEL_LINK))

	assert novel.id == NOVEL_ID
	assert novel.title == "夜阑龙吟"
	assert novel.author_url == f"https://www.pixiv.net/users/{AUTHOR_ID}"
	assert novel.series_id is None  # 单篇没有 seriesNavData，不能因此崩掉
	assert novel.caption == "简介第一行\n简介第二行"
	assert novel.tags == ["原创"]
	assert novel.like_count == 12
	assert client.calls == [("novel", NOVEL_ID)]

	# 打包系列 / 作者时是按纯数字 ID 拉章节的
	assert run(src.fetch_novel(NOVEL_ID)).id == NOVEL_ID


def test_fetch_accepts_linpx_links() -> None:
	"""Linpx 小说 / 系列 / 作者链接归一后走同一套 Pixiv client。"""
	src, client = _source()

	novel = run(src.fetch_novel(f"https://linpx.ink/pixiv/novel/{NOVEL_ID}"))
	series = run(src.fetch_series(f"https://linpx.ink/pixiv/series/{SERIES_ID}"))
	author = run(src.fetch_author(f"https://linpx.ink/pixiv/user/{AUTHOR_ID}"))

	assert novel.id == NOVEL_ID
	assert series.id == SERIES_ID
	assert author.id == AUTHOR_ID
	assert client.calls == [
		("novel", NOVEL_ID),
		("series", SERIES_ID),
		("titles", SERIES_ID),
		("novel", "1001"),
		("author", AUTHOR_ID),
		("works", AUTHOR_ID),
	]


def test_fetch_novel_rejects_text_without_link() -> None:
	src, client = _source()
	with pytest.raises(PixivParseError):
		run(src.fetch_novel("随便一段话"))
	assert client.calls == []


def test_fetch_series_fills_chapters_and_counts() -> None:
	src, client = _source()

	series = run(src.fetch_series(SERIES_LINK))

	assert series.id == SERIES_ID
	assert series.title == "系列名"
	assert series.novel_ids == ["1001", "1002"]
	assert series.novel_titles == ["第一章", "第二章"]
	assert series.total == 2
	# 系列接口不带点赞 / 阅读量，用首篇补齐
	assert series.like_count == 12
	assert series.read_count == 345
	assert client.calls == [
		("series", SERIES_ID),
		("titles", SERIES_ID),
		("novel", "1001"),
	]


def test_fetch_series_skips_unavailable_chapters() -> None:
	"""content_titles 里 available=false 的章节要跳过，别留给抓正文时整包失败。"""
	src, client = _source()
	client.titles = [
		{"id": "1001", "title": "第一章", "available": True},
		{"id": "1002", "title": "-----", "available": False},
		{"id": "1003", "title": "第三章", "available": True},
	]
	client.series = _envelope(_series_body(publishedContentCount=3))

	series = run(src.fetch_series(SERIES_LINK))

	assert series.novel_ids == ["1001", "1003"]
	assert series.novel_titles == ["第一章", "第三章"]
	assert series.total == 2
	assert client.calls == [
		("series", SERIES_ID),
		("titles", SERIES_ID),
		("novel", "1001"),
	]


def test_fetch_series_without_available_chapters() -> None:
	src, client = _source()
	client.titles = [{"id": "1001", "title": "-----", "available": False}]
	client.series = _envelope(_series_body(publishedContentCount=1))

	series = run(src.fetch_series(SERIES_LINK))

	assert series.novel_ids == []
	assert series.novel_titles == []
	assert series.total == 0
	# 没有可下载章节时不抓首篇补统计
	assert client.calls == [("series", SERIES_ID), ("titles", SERIES_ID)]


def test_fetch_author_merges_profile_and_works() -> None:
	src, client = _source()

	author = run(src.fetch_author(AUTHOR_LINK))

	assert author.id == AUTHOR_ID
	assert author.title == "嘿，小兄弟"
	assert author.novel_ids == ["1001", "1002"]
	assert author.series_ids == [SERIES_ID]
	assert author.comment == "作者简介\n第二行"
	assert author.image_url == "https://i.pximg.net/user.jpg"
	assert client.calls == [("author", AUTHOR_ID), ("works", AUTHOR_ID)]


def test_fetch_author_reuses_profile_all_series_tags() -> None:
	"""作者申请自动核验复用 profile/all：系列标签跟着同一次请求解析出来。"""
	src, client = _source()
	client.works = _envelope(_works_body(novelSeries=[
		{"id": SERIES_ID, "title": "系列名", "tags": ["原创", "兽人"]},
		{"id": "87654322", "title": "系列二", "tags": ["兽人", "Gay"]},
	]))

	author = run(src.fetch_author(AUTHOR_LINK))

	# 两个系列里的「兽人」去重，再由 canonicalize_tags 归一成 Furry
	assert author.tags == ["Gay", "Furry", "原创"]
	# 不额外请求：profile/all 已经包含 novelSeries
	assert client.calls == [("author", AUTHOR_ID), ("works", AUTHOR_ID)]


def test_fetch_author_latest_uses_works_latest() -> None:
	src, client = _source()

	author = run(src.fetch_author_latest(AUTHOR_LINK))

	assert author.id == AUTHOR_ID
	assert author.novel_ids == ["1002", "1003"]
	# latest 响应不含 novelSeries：现有解析仍能取作品 ID，但不会补系列
	assert author.series_ids == []
	assert client.calls == [("author", AUTHOR_ID), ("works_latest", AUTHOR_ID)]


def test_fetch_author_latest_uses_last_three_novel_tags() -> None:
	"""系列标签判断不了时：取 works/latest 最后 3 篇作品对象的标签。"""
	src, client = _source()
	client.latest_works = _envelope(_latest_works_body(novels={
		"1001": {"id": "1001", "title": "更早", "tags": ["旧标签"]},
		"1002": {"id": "1002", "title": "第三新", "tags": ["原创"]},
		"1003": {"id": "1003", "title": "第二新", "tags": ["兽人"]},
		"1004": {"id": "1004", "title": "最新", "tags": [{"tag": "Gay"}]},
	}))

	author = run(src.fetch_author_latest(AUTHOR_LINK))

	# 只取最后 3 个对象（1002/1003/1004），更早的「旧标签」不参与判断
	assert author.tags == ["Gay", "Furry", "原创"]
	assert "旧标签" not in author.tags


def test_json_to_author_latest_skips_missing_novel_tags() -> None:
	"""最新作品没有 tags / tags 不是列表时跳过，不影响作者解析。"""
	author = json_to_author(
		_envelope(_profile_body()),
		_envelope(_latest_works_body(novels={
			"1002": {"id": "1002", "title": "无标签"},
			"1003": {"id": "1003", "title": "异常", "tags": "兽人"},
			"1004": {"id": "1004", "title": "正常", "tags": ["兽人"]},
		})),
	)

	assert author.tags == ["Furry"]


def test_json_to_novel_fills_series_from_series_nav() -> None:
	"""单篇属于系列时，seriesNavData 提供 ID / 标题，下载菜单才能给出「下载系列」。"""
	novel = json_to_novel(_envelope(_novel_body(seriesNavData={
		"seriesType": "novel", "seriesId": int(SERIES_ID), "title": "系列名"})))

	assert str(novel.series_id) == SERIES_ID
	assert novel.series_url == f"https://www.pixiv.net/novel/series/{SERIES_ID}"
	assert novel.series_title == "系列名"


def test_json_to_novel_missing_body() -> None:
	with pytest.raises(PixivNotFoundError):
		json_to_novel(_envelope(None))
	with pytest.raises(PixivNotFoundError):
		json_to_novel({"error": True, "message": "作品不存在", "body": None})


@skip_cleaning
def test_json_to_novel_tolerates_missing_text_fields() -> None:
	"""缺标题 / 作者名 / 正文时补空串：别把 None 带进文件名、文案和缓存。"""
	novel = json_to_novel(_envelope(_novel_body(
		title=None, userName=None, content=None)))
	assert novel.title == ""
	assert novel.author_name == ""
	assert novel.content == ""


@skip_cleaning
def test_json_to_novel_cleans_pixiv_markers() -> None:
	"""正文里的 Pixiv 方括号标记要换成可读文本，不能原样进 txt。"""
	body = _novel_body(
		content=(
			"第一页\n[newpage]\n[chapter: 图片与链接]\n"
			"[[rb:注音 > ルビ]] [b:加粗] [i:倾斜] [[emphasismark:重点 > •]]\n"
			"[pixivimage:136299928]\n"
			"[uploadedimage:22813593]\n"
			"[[jumpuri: 兽人游戏 > https://furrygames.top/]] "
			"[[jumpuri: https://example.com/ > https://example.com/]] [jump:2]"
		),
		textEmbeddedImages={
			"22813593": {"urls": {"original": "https://i.pximg.net/a.png"}},
		},
	)

	novel = json_to_novel(_envelope(body))

	assert "图片与链接" in novel.content
	assert "注音(ルビ)" in novel.content
	assert "加粗" in novel.content
	assert "倾斜" in novel.content
	assert "重点" in novel.content
	assert "https://www.pixiv.net/artworks/136299928" in novel.content
	assert "[图片 https://i.pximg.net/a.png]" in novel.content
	assert "兽人游戏 (https://furrygames.top/)" in novel.content
	assert novel.content.count("https://example.com/") == 1
	assert "(见第 2 页)" in novel.content
	for marker in ("[newpage]", "[chapter:", "[b:", "[i:", "emphasismark", "[jump:", "[uploadedimage:"):
		assert marker not in novel.content
	assert "\n\n\n" not in novel.content


@skip_cleaning
def test_json_to_novel_without_embedded_images() -> None:
	"""没有 textEmbeddedImages 时 uploadedimage 只留占位，不报错。"""
	novel = json_to_novel(_envelope(_novel_body(content="[uploadedimage:1]")))

	assert novel.content == "[图片]"


def test_json_to_series_allows_empty_series() -> None:
	# 作者清空 / 刚建的系列：没有首篇，total 也拿不到
	series = json_to_series(_envelope(_series_body(
		firstNovelId=None, publishedContentCount=None)))
	assert series.novel_id == ""
	assert series.novel_url == ""
	assert series.total == 0


def test_json_to_author_without_works() -> None:
	author = json_to_author(_envelope(_profile_body()))
	assert author.novel_ids == []
	assert author.series_ids == []
	assert author.series_id is None
	assert author.tags == []


def test_json_to_author_dedupes_series_tags() -> None:
	"""所有系列的标签合并去重；支持 Pixiv 的纯字符串写法。"""
	author = json_to_author(
		_envelope(_profile_body()),
		_envelope(_works_body(novelSeries=[
			{"id": SERIES_ID, "title": "系列名", "tags": ["原创", "兽人"]},
			{"id": "87654322", "title": "系列二", "tags": ["兽人", "Furry"]},
		])),
	)

	assert author.tags == ["Furry", "原创"]


def test_json_to_author_tolerates_missing_or_odd_series_tags() -> None:
	"""系列没有 tags / tags 不是列表时跳过，不影响作者解析。"""
	author = json_to_author(
		_envelope(_profile_body()),
		_envelope(_works_body(novelSeries=[
			{"id": SERIES_ID, "title": "无标签"},
			{"id": "87654322", "title": "标签写成字符串", "tags": "兽人"},
			{"id": "87654323", "title": "正常", "tags": ["兽人"]},
		])),
	)

	assert author.tags == ["Furry"]


def test_json_to_author_accepts_latest_works() -> None:
	"""works/latest 的作品值是摘要对象：现有解析仍能按 novels 的键取出作品 ID。"""
	author = json_to_author(_envelope(_profile_body()), _envelope(_latest_works_body()))

	assert author.novel_ids == ["1002", "1003"]
	assert author.novel_url == f"https://www.pixiv.net/novel/show.php?id=1002"
	assert author.series_ids == []
	assert author.series_id is None


def test_json_to_author_missing_profile() -> None:
	with pytest.raises(PixivNotFoundError):
		json_to_author(_envelope(None))


@live
def test_live_fetch_public_novel() -> None:
	"""公开作品：走注册表 → Pixiv client → 解析，正文不应为空。"""
	novel = run(fetch("https://www.pixiv.net/novel/show.php?id=29588542"))
	assert novel.id == "29588542"
	assert novel.title
	assert novel.content
	assert novel.author_id
	assert novel.source == "Pixiv"


@live
def test_live_fetch_public_series() -> None:
	series = run(fetch("https://www.pixiv.net/novel/series/16181401"))
	assert series.id == "16181401"
	assert series.novel_ids
	assert series.total == len(series.novel_ids)
	assert series.title


if __name__ == "__main__":
	print("请使用 pytest 运行：python -m pytest test/test_pixiv.py -q")
