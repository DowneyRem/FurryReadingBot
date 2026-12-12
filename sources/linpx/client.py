from __future__ import annotations

from typing import Any

from infra.http import HttpError, get_json
from sources.linpx.urls import url_fav_user_data, url_novel_data, url_series_data, url_author_data
from sources.linpx.config import HEADERS
from sources.linpx.errors import LinpxNetworkError
from utils.json import JsonDict


async def _get(url: str, *, use_cache: bool | None = None) -> Any:
	"""请求 Linpx 接口；404 视为没有数据，交给解析层报「不存在」，其余失败报网络错误。

	`use_cache=None` 走 `get_json` 的默认缓存策略；显式传 False 时绕过请求缓存，
	供每天定时任务拿最新推荐作者（见 `script/sync_linpx.py`）。
	"""
	kwargs: dict[str, Any] = {"headers": HEADERS}
	if use_cache is not None:
		kwargs["use_cache"] = use_cache
	try:
		data = await get_json(url, **kwargs)
	except HttpError as e:
		if e.status == 404:
			return JsonDict()
		raise LinpxNetworkError("Linpx 暂时无法访问，请稍后重试", raw=e.url) from e
	except ValueError as e:
		# 200 但响应不是合法 JSON：按传输问题处理，别让调用方直接抛异常
		raise LinpxNetworkError("Linpx 返回的数据不是合法 JSON", raw=url) from e
	return JsonDict.from_obj(data)


async def get_novel(novel_id: str | int) -> JsonDict:
	return await _get(url_novel_data(novel_id))


async def get_series(series_id: str | int) -> JsonDict:
	return await _get(url_series_data(series_id))


async def get_author(user_id: str | int) -> JsonDict:
	return await _get(url_author_data(user_id))


async def get_fav_users(*, use_cache: bool | None = None) -> list[JsonDict]:
	data = await _get(url_fav_user_data(), use_cache=use_cache)
	if not isinstance(data, list):
		return []
	return data

