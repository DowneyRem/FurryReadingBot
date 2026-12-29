"""www.pixiv.net/ajax 的接口地址。"""

from sources.pixiv.web.config import API_BASE


def url_novel_data(novel_id: str | int) -> str:
	return f"{API_BASE}/novel/{novel_id}"


def url_series_data(series_id: str | int) -> str:
	return f"{API_BASE}/novel/series/{series_id}"


def url_series_novels_title(series_id: str | int) -> str:
	return f"{API_BASE}/novel/series/{series_id}/content_titles"


def url_user_data(user_id: str | int) -> str:
	return f"{API_BASE}/user/{user_id}?full=1"


def url_user_works_all(user_id: str | int) -> str:
	return f"{API_BASE}/user/{user_id}/profile/all"


def url_user_works_latest(user_id: str | int) -> str:
	return f"{API_BASE}/user/{user_id}/works/latest"
