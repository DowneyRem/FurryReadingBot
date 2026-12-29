"""Web API 的 ajax JSON 解析。"""

from sources.pixiv.web.parse import json_to_author, json_to_novel, json_to_series


def test_json_to_novel_reads_ajax_body() -> None:
	novel = json_to_novel({
		"error": False,
		"body": {
			"id": "9",
			"title": "标题",
			"description": "简介",
			"content": "正文",
			"userId": "7",
			"userName": "作者",
			"xRestrict": 1,
			"bookmarkCount": 3,
			"viewCount": 4,
			"commentCount": 5,
			"createDate": "2020-01-02",
			"coverUrl": "https://example.test/cover.jpg",
			"tags": {"tags": [{"tag": "原创"}]},
			"seriesNavData": {"seriesId": "8", "title": "系列"},
		},
	})

	assert novel.novel_id == "9"
	assert novel.content == "正文"
	assert novel.author_name == "作者"
	assert novel.series_id == "8"
	assert "R18" in novel.tags
	assert "原创" in novel.tags


def test_json_to_series_and_author() -> None:
	series = json_to_series({
		"error": False,
		"body": {
			"id": "8",
			"title": "系列",
			"caption": "",
			"userId": "7",
			"userName": "作者",
			"firstNovelId": "9",
			"publishedContentCount": 2,
			"tags": ["原创"],
		},
	})
	author = json_to_author(
		{"error": False, "body": {"userId": "7", "name": "作者", "comment": "", "image": ""}},
		{"error": False, "body": {
			"novels": {"9": None, "10": None},
			"novelSeries": [{"id": 8, "title": "系列", "tags": ["兽人"]}],
		}},
	)

	assert series.series_id == "8"
	assert series.total == 2
	assert author.novel_ids == ["9", "10"]
	assert author.series_ids == ["8"]
	assert "Furry" in author.tags
