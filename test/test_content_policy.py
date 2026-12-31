"""正文小词表：标签判断不了时，按词频决定算不算兽人小说。

运行：python -m pytest test/test_content_policy.py -q
"""

from __future__ import annotations

import tomllib

import pytest

import sources.tags as tags_module
from policy.content import (
	BODY_SCAN_CHARS,
	BODY_WINDOW_CHARS,
	BODY_WINDOW_HITS,
	_body_terms,
	body_furry_terms,
	body_suggests_furry,
	format_body_furry_terms,
)
from sources.tags import DEFAULT_PATH, Vocabulary, load_vocabulary


def _vocab() -> Vocabulary:
	return Vocabulary(
		{
			"meta": {"schema": 2, "match": "casefold"},
			"Furry": {
				"group": "species",
				"order": 10,
				"aliases": ["兽人", "kemono", "福瑞"],
			},
			"FurryNovel": {
				"group": "species",
				"order": 11,
				"print": False,
				"parts": ["Furry"],
				"aliases": ["兽人小说"],
			},
			"GayFurry": {
				"group": "orientation",
				"order": 12,
				"parts": ["Gay", "Furry"],
				"aliases": ["Gay Furry"],
			},
			"Gay": {"group": "orientation", "order": 13},
			"Transfur": {
				"group": "plot",
				"order": 14,
				"parents": ["Furry"],
				"aliases": ["兽化"],
			},
			"FurryCore": {
				"group": "species",
				"order": 15,
				"print": False,
				"parts": ["Furry"],
				"aliases": ["兽人核心"],
			},
			"Dragon": {
				"group": "species",
				"order": 40,
				"parents": ["Furry"],
				"aliases": ["龙", "龙龙", "dragonborn"],
			},
			"Wolf": {
				"group": "species",
				"order": 30,
				"parents": ["Furry"],
				"aliases": ["狼"],
			},
			"Tiger": {
				"group": "species",
				"order": 31,
				"parents": ["Furry"],
				"aliases": ["虎", "老虎"],
			},
			"Fox": {
				"group": "species",
				"order": 32,
				"parents": ["Furry"],
				"aliases": ["狐", "狐狸"],
			},
			"Cat": {
				"group": "species",
				"order": 33,
				"parents": ["Furry"],
				"aliases": ["猫", "cat"],
			},
			"Human": {"group": "species", "order": 20, "aliases": ["人类", "人間"]},
		}
	)


def test_small_list_keeps_identity_and_race_forms() -> None:
	"""兽人 / 黑狼 / 老虎留下；单字、叠字、人类和过短英文不留下。"""
	terms = dict(body_furry_terms(_vocab()))
	assert terms["兽人"] == "identity"
	assert terms["兽化"] == "identity"
	assert terms["兽人小说"] == "identity"
	assert terms["福瑞"] == "identity"
	assert terms["kemono"] == "identity"
	assert terms["gay furry"] == "identity"
	assert terms["兽人核心"] == "identity"
	assert terms["狼人"] == "anthro"
	assert terms["龙人"] == "anthro"
	assert terms["狼兽人"] == "identity"
	assert terms["黑狼"] == "race"
	assert terms["狼兽"] == "identity"
	assert terms["狼族"] == "race"
	assert terms["老虎"] == "race"
	assert terms["狐狸"] == "race"
	assert terms["龙身"] == "race"
	assert terms["狼爪"] == "race"
	assert terms["龙根"] == "race"
	assert terms["龙棒"] == "race"
	assert terms["龙穴"] == "race"
	assert terms["虎穴"] == "race"
	# 表名不是别名；英文别名后面也不接「兽人」；单字和叠字不收
	# 头、吻、尾、蹄不收。身、爪、根、棒、穴收。
	assert "furry" not in terms
	assert "furrycore" not in terms
	assert "dragonborn" not in terms
	assert "dragonborn兽人" not in terms
	assert "狼" not in terms
	assert "龙" not in terms
	assert "龙龙" not in terms
	assert "猫" not in terms
	assert "cat" not in terms
	assert "虎" not in terms
	assert "龙头" not in terms
	assert "狼尾" not in terms
	assert "狼吻" not in terms
	assert "龙蹄" not in terms
	assert "龟头" not in terms
	assert "人类" not in terms
	assert "人間" not in terms
	assert "gay furry人" not in terms


def test_export_text_lists_each_tier() -> None:
	text = format_body_furry_terms(_vocab())
	assert "\n## Furry\n\n- 原文：`兽人`、`kemono`、`福瑞`\n" in text
	assert "`gay furry`（词表写作 `Gay Furry`）" in text
	wolf = text.split("## Wolf\n", 1)[1].split("\n## ", 1)[0]
	assert "`黑狼`" in wolf
	assert "`狼兽`" in wolf
	assert "`狼人`" in wolf
	assert "`狼身`" in wolf
	assert "`狼爪`" in wolf
	assert "`狼根`" in wolf
	assert "`狼棒`" in wolf
	assert "`狼穴`" in wolf
	assert "dragonborn兽人" not in text
	assert "furrycore" not in text
	assert "不要手改" in text
	assert "已收成简体" in text
	assert "\n龙\n" not in text


def test_one_term_must_recur_on_its_own() -> None:
	vocab = _vocab()
	assert BODY_WINDOW_HITS == 2
	assert not body_suggests_furry("兽人", vocab=vocab)
	assert body_suggests_furry("兽人" * 2, vocab=vocab)
	# 不同的词不累加
	assert not body_suggests_furry("兽人" + "兽化", vocab=vocab)
	# 兽人小说整段吃掉，不把里面的兽人再计一次
	assert not body_suggests_furry("兽人小说" + "兽人", vocab=vocab)
	assert body_suggests_furry("兽人小说" * 2, vocab=vocab)


def test_single_characters_do_not_count() -> None:
	vocab = _vocab()
	assert not body_suggests_furry("龙" * 80 + "猫" * 40 + "狼" * 40, vocab=vocab)
	assert body_suggests_furry("老虎" * 2, vocab=vocab)
	assert body_suggests_furry("狐狸" * 2, vocab=vocab)
	assert not body_suggests_furry("人类" * 30, vocab=vocab)
	assert not body_suggests_furry("猫娘" * 20, vocab=vocab)
	assert not body_suggests_furry("category " * 10, vocab=vocab)


def test_werewolf_uses_the_same_bar() -> None:
	"""西方狼人小说和兽人狼族用词相同，不再单独抬高门槛。"""
	vocab = _vocab()
	assert not body_suggests_furry("狼人", vocab=vocab)
	assert body_suggests_furry("狼人" * 2, vocab=vocab)
	assert body_suggests_furry("黑狼" * 2, vocab=vocab)
	assert not body_suggests_furry("狼人" + "龙人", vocab=vocab)
	assert body_suggests_furry("龙穴" * 2, vocab=vocab)
	assert body_suggests_furry("虎穴" * 2, vocab=vocab)
	assert not body_suggests_furry("龙头" * 8, vocab=vocab)


def test_tag_can_turn_off_prefix_or_suffix() -> None:
	"""body_prefix / body_suffix 各自关闭。省略时仍展开。动物名不受这两个开关影响。"""
	vocab = Vocabulary({
		"meta": {"schema": 2, "match": "casefold"},
		"Furry": {"group": "species", "order": 10, "aliases": ["兽人"]},
		"Dragon": {
			"group": "species", "order": 40, "parents": ["Furry"],
			"aliases": ["龙"], "body_prefix": False,
		},
		"Wolf": {
			"group": "species", "order": 30, "parents": ["Furry"],
			"aliases": ["狼"], "body_suffix": False,
		},
		"Panda": {
			"group": "species", "order": 50, "parents": ["Furry"],
			"aliases": ["熊猫"], "body_prefix": False, "body_suffix": False,
		},
	})
	terms = dict(body_furry_terms(vocab, simplify=False))
	assert "黑龙" not in terms
	assert "龙兽" in terms
	assert "黑狼" in terms
	assert "狼兽" not in terms
	assert "狼人" not in terms
	assert "狼身" not in terms
	assert terms["熊猫"] == "race"
	assert "黑熊猫" not in terms
	assert "熊猫兽" not in terms
	assert "熊猫人" not in terms
	bad = Vocabulary({
		"meta": {"schema": 2, "match": "casefold"},
		"Furry": {"group": "species", "order": 10},
		"Wolf": {
			"group": "species", "order": 20, "parents": ["Furry"],
			"aliases": ["狼"], "body_prefix": "no",
		},
	})
	assert any("body_prefix" in error for error in bad.errors)
	plain = Vocabulary(tomllib.loads(
		'[meta]\nschema = 2\nmatch = "casefold"\n\n'
		'[Furry]\ngroup = "species"\norder = 10\naliases = ["兽人"]\n\n'
		'[WereWolf]\ngroup = "species"\norder = 20\nparents = ["Furry"]\n'
		'aliases = ["狼人", "猫熊兽人"]\n'
	))
	plain_terms = dict(body_furry_terms(plain, simplify=False))
	assert "狼人" in plain_terms
	assert "黑狼人" not in plain_terms
	assert "狼人兽" not in plain_terms
	assert "黑猫熊兽人" not in plain_terms
	opened = Vocabulary(tomllib.loads(
		'[meta]\nschema = 2\nmatch = "casefold"\n\n'
		'[Furry]\ngroup = "species"\norder = 10\naliases = ["兽人"]\n\n'
		'[WereWolf]\ngroup = "species"\norder = 20\nparents = ["Furry"]\n'
		'aliases = ["狼人", "猫熊兽人"]\n'
		'body_prefix = true\nbody_suffix = true\n'
	))
	assert opened.errors == []
	opened_terms = dict(body_furry_terms(opened, simplify=False))
	assert "黑狼人" in opened_terms
	assert "狼人兽" in opened_terms
	assert "狼人身" in opened_terms
	assert "狼人人" not in opened_terms
	assert "黑猫熊兽人" in opened_terms
	assert "猫熊兽人兽" in opened_terms


def test_two_char_keeps_only_the_side_a_single_char_does_not_cover() -> None:
	"""红狮盖住红狮子；狮兽人盖不住狮子兽人。虎兽人盖住老虎兽人；红虎盖不住红老虎。"""
	vocab = Vocabulary({
		"meta": {"schema": 2, "match": "casefold"},
		"Furry": {"group": "species", "order": 10, "aliases": ["兽人"]},
		"Lion": {
			"group": "species", "order": 20, "parents": ["Furry"],
			"aliases": ["狮", "狮子"],
		},
		"Tiger": {
			"group": "species", "order": 30, "parents": ["Furry"],
			"aliases": ["虎", "老虎"],
		},
	})
	terms = dict(body_furry_terms(vocab, simplify=False))
	assert "红狮" in terms
	assert "红狮子" not in terms
	assert "狮兽人" in terms
	assert "狮子兽人" in terms
	assert "狮子" in terms
	assert "红虎" in terms
	assert "红老虎" in terms
	assert "虎兽人" in terms
	assert "老虎兽人" not in terms
	assert "老虎" in terms


def test_traditional_and_japanese_fold_into_simplified() -> None:
	"""默认收成简体：龍兽和龙兽算同一个词。关掉开关则各算各的。"""
	vocab = _vocab()
	vocab.tags["Dragon"]["aliases"].append("龍")
	gap = "的" * BODY_WINDOW_CHARS
	assert body_suggests_furry("龍兽" + gap + "龙兽" + gap, vocab=vocab)
	assert body_suggests_furry("獣人" * 2, vocab=vocab)
	assert not body_suggests_furry("龍兽" + gap + "龙兽" + gap, vocab=vocab, simplify=False)
	terms = dict(body_furry_terms(vocab))
	text = format_body_furry_terms(vocab)
	assert "龍" not in terms
	assert "龍" not in text
	assert "龙兽" in terms
	assert _body_terms(vocab) is _body_terms(vocab)


def test_repeat_inside_one_window_does_not_pass_a_long_text() -> None:
	"""够两个窗口时，同一段里重复不算第二次。后文超出扫描范围也不看。"""
	vocab = _vocab()
	gap = "的" * BODY_WINDOW_CHARS
	assert not body_suggests_furry("兽人" * 8 + gap * 2, vocab=vocab)
	assert body_suggests_furry("兽人" + gap + "兽人" + gap, vocab=vocab)
	assert not body_suggests_furry(
		("的" * BODY_SCAN_CHARS) + ("兽人" * 8), vocab=vocab)


def test_ascii_boundary_and_casefold() -> None:
	vocab = _vocab()
	assert body_suggests_furry("KEMONO " * 5, vocab=vocab)
	assert body_suggests_furry("ｋｅｍｏｎｏ " * 5, vocab=vocab)
	assert not body_suggests_furry("kemonos " * 8, vocab=vocab)
	# 换行不能把两个字粘成一个词
	assert not body_suggests_furry("兽\n人" * 8, vocab=vocab)


def test_empty_or_missing_vocabulary_is_not_furry(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	assert not body_suggests_furry(None)
	assert not body_suggests_furry("   ")
	assert not body_suggests_furry("兽人" * 10, vocab=Vocabulary(
		{"meta": {"schema": 2, "match": "casefold"}}
	))

	def boom() -> Vocabulary:
		raise FileNotFoundError("data/tags.toml 不存在")

	monkeypatch.setattr(tags_module, "get_vocabulary", boom)
	assert not body_suggests_furry("兽人" * 10)


def test_shipped_vocabulary_skips_generic_animals() -> None:
	"""生产词表若在本机，小词表必须含兽人 / 狼人，且不含龙猫狼。"""
	if not DEFAULT_PATH.exists():
		pytest.skip(f"词表不存在：{DEFAULT_PATH}")
	terms = dict(body_furry_terms(load_vocabulary(DEFAULT_PATH)))
	for generic in ("龙", "貓", "猫", "狼", "虎", "狗", "人类"):
		assert generic not in terms, generic
	assert "老虎" in terms
	assert "狐狸" in terms
	assert "龙身" in terms
	assert "龙爪" in terms
	assert "龙根" in terms
	assert "龙棒" in terms
	assert "龙穴" in terms
	assert "虎穴" in terms
	assert all("龍" not in needle and "獣" not in needle and "獸" not in needle for needle in terms)
	assert "龙头" not in terms
	assert "龙尾" not in terms
	assert "马尾" not in terms
	assert "龟头" not in terms
	assert terms["兽人"] == "identity"
	assert terms["狼人"] == "anthro"
	assert terms["龙人"] == "anthro"
