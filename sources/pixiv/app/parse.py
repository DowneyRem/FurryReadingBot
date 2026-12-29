"""App API 响应 → 领域模型。不发网络请求。"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from sources.base import Author, Novel, Series
from sources.format import format_caption
from sources.pixiv.errors import PixivNotFoundError
from sources.pixiv.urls import url_author, url_novel, url_series


def _get(obj: Any, name: str, default: Any = None) -> Any:
	if obj is None:
		return default
	if isinstance(obj, dict):
		return obj.get(name, default)
	return getattr(obj, name, default)


def _text(value: Any) -> str:
	return "" if value is None else str(value).strip()


def _int(value: Any) -> int:
	try:
		return int(value or 0)
	except (TypeError, ValueError):
		return 0


def _check(response: Any, missing: str) -> None:
	if not response:
		raise PixivNotFoundError(missing, raw=response)
	error = _get(response, "error")
	if error and (_get(error, "user_message") or _get(error, "message")):
		message = _text(_get(error, "user_message") or _get(error, "message"))
		raise PixivNotFoundError(message or missing, raw=response)


def _tags(raw_tags: Any, x_restrict: Any) -> list[str]:
	tags: list[str] = []
	level = _int(x_restrict)
	if level == 1:
		tags.append("R18")
	elif level >= 2:
		tags.append("R18G")
	for tag in raw_tags or []:
		name = _text(_get(tag, "name"))
		if name:
			tags.append(name.replace("R-18G", "R18G").replace("R-18", "R18"))
	return tags


def _reject_hidden(item: Any, missing: str) -> None:
	if _get(item, "is_mypixiv_only"):
		raise PixivNotFoundError("该作品仅好P友可见，无法下载")
	if _get(item, "visible", True) is False:
		raise PixivNotFoundError(missing)


def novel_from_response(detail: Any, text: str) -> Novel:
	_check(detail, "小说不存在，或已被删除")
	novel = _get(detail, "novel")
	if not novel:
		raise PixivNotFoundError("小说不存在，或已被删除", raw=detail)
	_reject_hidden(novel, "该小说未公开，无法下载")
	user = _get(novel, "user")
	author_id = _text(_get(user, "id"))
	series = _get(novel, "series")
	series_id = _text(_get(series, "id")) if series else ""
	novel_id = _text(_get(novel, "id"))
	return Novel(
		novel_id=novel_id,
		novel_url=url_novel(novel_id),
		novel_title=_text(_get(novel, "title")),
		series_id=series_id or None,
		series_url=url_series(series_id) if series_id else None,
		series_title=_text(_get(series, "title")) or None,
		author_id=author_id,
		author_url=url_author(author_id),
		author_name=_text(_get(user, "name")),
		caption=format_caption(_text(_get(novel, "caption"))),
		content=text or "",
		tags=_tags(_get(novel, "tags"), _get(novel, "x_restrict")),
		like_count=_int(_get(novel, "total_bookmarks")),
		read_count=_int(_get(novel, "total_view")),
		comment_count=_int(_get(novel, "total_comments")),
		create_date=_text(_get(novel, "create_date")),
		source="Pixiv",
		raw={},
	)


def series_from_response(response: Any, entries: Iterable[Any]) -> Series:
	_check(response, "系列不存在，或已被删除")
	series = _get(response, "novel_series_detail")
	first = _get(response, "novel_series_first_novel")
	if not series:
		raise PixivNotFoundError("系列不存在，或已被删除", raw=response)
	user = _get(series, "user") or _get(first, "user")
	author_id = _text(_get(user, "id"))
	series_id = _text(_get(series, "id"))
	visible = [item for item in entries if _get(item, "visible", True) is not False]
	if not visible:
		raise PixivNotFoundError("这个系列里没有可以下载的章节")
	first_id = _text(_get(visible[0], "id")) or _text(_get(first, "id"))
	first_title = _text(_get(visible[0], "title")) or _text(_get(first, "title"))
	tags: list[str] = []
	for item in visible:
		tags.extend(_tags(_get(item, "tags"), _get(item, "x_restrict")))
	return Series(
		novel_id=first_id,
		novel_url=url_novel(first_id) if first_id else "",
		novel_title=first_title,
		series_id=series_id,
		series_url=url_series(series_id),
		series_title=_text(_get(series, "title")),
		author_id=author_id,
		author_url=url_author(author_id),
		author_name=_text(_get(user, "name")),
		caption=format_caption(_text(_get(series, "caption"))),
		tags=tags,
		total=len(visible),
		novel_ids=[_text(_get(item, "id")) for item in visible],
		novel_titles=[_text(_get(item, "title")) for item in visible],
		like_count=_int(_get(first, "total_bookmarks")),
		read_count=_int(_get(first, "total_view")),
		comment_count=_int(_get(first, "total_comments")),
		source="Pixiv",
	)


def author_from_responses(profile: Any, entries: Iterable[Any]) -> Author:
	_check(profile, "作者不存在，或已被删除")
	user = _get(profile, "user")
	if not user:
		raise PixivNotFoundError("作者不存在，或已被删除", raw=profile)
	author_id = _text(_get(user, "id"))
	novel_ids: list[str] = []
	series_ids: list[str] = []
	tags: list[str] = []
	for item in entries:
		if _get(item, "visible", True) is False:
			continue
		novel_id = _text(_get(item, "id"))
		if novel_id:
			novel_ids.append(novel_id)
		series = _get(item, "series")
		series_id = _text(_get(series, "id") if series else _get(item, "series_id"))
		if series_id and series_id not in series_ids:
			series_ids.append(series_id)
		tags.extend(_tags(_get(item, "tags"), _get(item, "x_restrict")))
	if not novel_ids:
		raise PixivNotFoundError("该作者没有可以下载的小说")
	first_id = novel_ids[0]
	return Author(
		novel_id=first_id,
		novel_url=url_novel(first_id),
		novel_title="",
		series_id=series_ids[0] if series_ids else None,
		series_url=url_series(series_ids[0]) if series_ids else None,
		series_title=None,
		author_id=author_id,
		author_url=url_author(author_id),
		author_name=_text(_get(user, "name")),
		comment=format_caption(_text(_get(user, "comment"))),
		tags=tags,
		novel_ids=novel_ids,
		series_ids=series_ids,
		source="Pixiv",
	)


def novel_entries(response: Any) -> list[Any]:
	novels = _get(response, "novels") or []
	return list(novels)


def novel_text(response: Any) -> str:
	if response is None:
		return ""
	if isinstance(response, str):
		return response
	return _text(_get(response, "novel_text"))
