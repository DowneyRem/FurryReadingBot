from sources.pixiv.app.parse import author_from_responses, novel_from_response, series_from_response


def _obj(**kwargs):
	return type("Obj", (), kwargs)()


def test_novel_from_app_response() -> None:
	detail = _obj(novel=_obj(
		id=9,
		title="标题",
		caption="简介",
		tags=[_obj(name="原创")],
		x_restrict=1,
		total_bookmarks=3,
		total_view=4,
		total_comments=5,
		create_date="2020-01-02T03:04:05+09:00",
		visible=True,
		user=_obj(id=7, name="作者"),
		series=_obj(id=8, title="系列"),
	))
	novel = novel_from_response(detail, "正文")
	assert novel.novel_id == "9"
	assert novel.content == "正文"
	assert novel.author_name == "作者"
	assert novel.series_id == "8"
	assert "R18" in novel.tags
	assert "原创" in novel.tags


def test_series_skips_hidden_chapters() -> None:
	detail = _obj(
		novel_series_detail=_obj(id=8, title="系列", caption="", user=_obj(id=7, name="作者")),
		novel_series_first_novel=_obj(id=1, title="一", total_bookmarks=1, total_view=2, total_comments=0),
	)
	entries = [
		_obj(id=1, title="一", visible=True, tags=[], x_restrict=0),
		_obj(id=2, title="隐藏", visible=False, tags=[], x_restrict=0),
	]
	series = series_from_response(detail, entries)
	assert series.novel_ids == ["1"]
	assert series.total == 1


def test_author_collects_series_ids() -> None:
	profile = _obj(user=_obj(id=7, name="作者", comment=""))
	entries = [
		_obj(id=1, title="单篇", visible=True, series=None, tags=[], x_restrict=0),
		_obj(id=2, title="章", visible=True, series=_obj(id=8), tags=[], x_restrict=0),
		_obj(id=3, title="章2", visible=True, series=_obj(id=8), tags=[], x_restrict=0),
	]
	author = author_from_responses(profile, entries)
	assert author.novel_ids == ["1", "2", "3"]
	assert author.series_ids == ["8"]
