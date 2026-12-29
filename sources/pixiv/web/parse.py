"""Web API 的 ajax JSON → Novel / Series / Author。"""

from __future__ import annotations

from sources.base import Author, Novel, Series
from sources.format import format_caption
from sources.pixiv.errors import PixivNotFoundError
from sources.pixiv.urls import url_author, url_novel, url_series
from utils.json import JsonDict


def _tags(data: JsonDict) -> list[str]:
	names: list[str] = []
	level = int(data.xRestrict or 0)
	if level == 1:
		names.append("R18")
	elif level >= 2:
		names.append("R18G")
	block = data.tags if isinstance(data.tags, dict) else None
	items = block.get("tags") if isinstance(block, dict) else data.tags
	for item in items or []:
		if isinstance(item, dict):
			text = str(item.get("tag") or item.get("name") or "").strip()
		else:
			text = str(item or "").strip()
		if text:
			names.append(text.replace("R-18G", "R18G").replace("R-18", "R18"))
	return names


def _require_body(data: dict | JsonDict, missing: str) -> JsonDict:
	payload = JsonDict.from_obj(data)
	if not payload or payload.error:
		raise PixivNotFoundError(missing, raw=payload)
	body = JsonDict.from_obj(payload.body)
	if not body:
		raise PixivNotFoundError(missing, raw=payload)
	return body


def json_to_novel(data: dict | JsonDict) -> Novel:
	body = _require_body(data, "小说不存在，或已被删除")
	novel_id = str(body.id or "")
	series_nav = body.seriesNavData if isinstance(body.seriesNavData, dict) else None
	series_id = str(series_nav.seriesId) if series_nav and series_nav.seriesId else ""
	author_id = str(body.userId or "")
	return Novel(
		novel_id=novel_id,
		novel_url=url_novel(novel_id),
		novel_title=str(body.title or ""),
		series_id=series_id or None,
		series_url=url_series(series_id) if series_id else None,
		series_title=(str(series_nav.title) if series_nav and series_nav.title else None),
		author_id=author_id,
		author_url=url_author(author_id),
		author_name=str(body.userName or ""),
		caption=format_caption(str(body.description or "")),
		content=str(body.content or ""),
		tags=_tags(body),
		like_count=int(body.bookmarkCount or 0),
		read_count=int(body.viewCount or 0),
		comment_count=int(body.commentCount or 0),
		create_date=str(body.createDate or ""),
		images=str(body.coverUrl or ""),
		source="Pixiv",
		raw={},
	)


def json_to_series(data: dict | JsonDict) -> Series:
	body = _require_body(data, "系列不存在，或已被删除")
	series_id = str(body.id or "")
	author_id = str(body.userId or "")
	first_id = str(body.firstNovelId or "")
	return Series(
		novel_id=first_id,
		novel_url=url_novel(first_id) if first_id else "",
		novel_title="",
		series_id=series_id,
		series_url=url_series(series_id),
		series_title=str(body.title or ""),
		author_id=author_id,
		author_url=url_author(author_id),
		author_name=str(body.userName or ""),
		caption=format_caption(str(body.caption or "")),
		tags=[str(tag) for tag in (body.tags or []) if str(tag).strip()],
		total=int(body.publishedContentCount or 0),
		source="Pixiv",
		raw={},
	)


def _collect_tags(values: object, *, tags: list[str], seen: set[str]) -> None:
	if not isinstance(values, list):
		return
	for value in values:
		text = value.get("tag") if isinstance(value, dict) else value
		text = str(text or "").strip()
		if text and text not in seen:
			seen.add(text)
			tags.append(text)


def _series_tags(series: list) -> list[str]:
	tags: list[str] = []
	seen: set[str] = set()
	for item in series:
		if isinstance(item, dict):
			_collect_tags(item.get("tags"), tags=tags, seen=seen)
	return tags


def _novel_tags(novels: object, *, limit: int = 3) -> list[str]:
	"""``works/latest`` 的 ``novels`` 只保留最后几篇作品对象上的标签。

	早期作品的值是 ``null``，没有 ``tags``。系列标签为空时用这些标签补申请核验。
	"""
	items = novels.values() if isinstance(novels, dict) else ()
	objects = [item for item in items if isinstance(item, dict)]
	tags: list[str] = []
	seen: set[str] = set()
	for item in objects[-limit:]:
		_collect_tags(item.get("tags"), tags=tags, seen=seen)
	return tags


def json_to_author(profile: dict | JsonDict, works: dict | JsonDict | None = None) -> Author:
	body = _require_body(profile, "作者不存在，或已被删除")
	works_body = JsonDict.from_obj(JsonDict.from_obj(works or {}).get("body") or {})
	novel_ids = [str(novel_id) for novel_id in (works_body.novels or {})]
	series = list(works_body.novelSeries or [])
	series_ids = [str(item.get("id")) for item in series if isinstance(item, dict) and item.get("id")]
	author_id = str(body.userId or "")
	first_id = novel_ids[0] if novel_ids else ""
	first_series = series_ids[0] if series_ids else ""
	return Author(
		novel_id=first_id,
		novel_url=url_novel(first_id) if first_id else "",
		novel_title="",
		series_id=first_series or None,
		series_url=url_series(first_series) if first_series else None,
		series_title=str(series[0].get("title") or "") if series and isinstance(series[0], dict) else None,
		author_id=author_id,
		author_url=url_author(author_id),
		author_name=str(body.name or ""),
		comment=format_caption(str(body.comment or "")),
		image_url=str(body.image or ""),
		tags=_series_tags(series) or _novel_tags(works_body.novels),
		novel_ids=novel_ids,
		series_ids=series_ids,
		source="Pixiv",
		raw={},
	)
