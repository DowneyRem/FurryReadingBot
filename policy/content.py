"""正文兽人判定：标签判断不了时，用小词表再看一段正文。

分享能走到这里时，作者已经在兽人名单里。仙侠文因此少很多，只写动物的正文也
可以算兽人小说。词仍从 ``tags.toml`` 来，不手写一份新表：

- 闭包含 Furry 的别名里，带兽 / 獣 / ケモ / kemono / furry / 福瑞 的写法；
- 兽人种族的中文别名，加上颜色前缀（黑龙、白狼）和「兽 / 人 / 族」（狼兽、狼人、龙族）；
- 同一批词干再加「身 / 爪 / 根 / 棒 / 穴」（龙身、龙爪、龙根、龙穴、虎穴）；
- 两个字及以上的动物名（老虎、狐狸）。单字（龙、狼、猫）不收。

不收「头 / 吻 / 尾 / 蹄」。``龟头``、``龙头``、``马尾``、``马蹄`` 是别的词。
``黑胶`` 是把「胶」当成种族词干切出来的，胶只做前缀。来源是 Pixiv，
``龙穴``、``虎穴`` 没有风水或成语那种用法，保留。西方狼人小说和兽人里的狼
用的是同一批词（狼人、黑狼），词表分不开，不再单独抬高门槛。

``SIMPLIFY_BODY_TERMS`` 默认开：词和正文都先过 OpenCC ``jp2t``、``t2s``，收成
简体再匹配。同一份词表只算一次，留在内存里。关掉则繁简日文各算各的。

只看前 ``BODY_SCAN_CHARS`` 字。每 ``BODY_WINDOW_CHARS`` 字里，同一个词最多算
1 次；这个词要落在两段里。正文不足两段时，同一个词出现两次即可。不同的词
不累加。次数不够、词表不可用、或正文不在手边时返回否，分享仍进中转。
不做大模型识别。
"""

from __future__ import annotations

import logging
import re
import unicodedata
import weakref
from functools import lru_cache
from typing import NamedTuple

import sources.tags as tags_module
from sources.tags import Vocabulary, normalize


logger = logging.getLogger(__name__)

# 只读开头。2025 年的兽人小说上，5 万字和 20 万字只差几篇，后面多半是角色名字。
BODY_SCAN_CHARS = 50_000
# 每这么多字里，同一个词最多记 1 次。一段里重复十遍也只算一次。
BODY_WINDOW_CHARS = 2_000
# 全文够长时，同一个词要出现在这么多段不同的窗口里。
BODY_WINDOW_HITS = 2
# 默认把繁体、日文汉字收成简体。词表和正文走同一套 jp2t → t2s。
SIMPLIFY_BODY_TERMS = True

# 简体、繁体、日文共用的颜色和体型前缀。胶只做前缀（胶龙），不做种族词干，
# 否则「黑胶」会被当成种族。
_SHARED_PREFIXES = ("赤", "橙", "青", "紫", "黑", "白", "灰", "棕", "小")
_HANS_PREFIXES = ("红", "黄", "绿", "蓝", "胶")
_HANT_PREFIXES = ("紅", "黃", "綠", "藍", "膠")
_HANS_SUFFIXES = ("兽人", "兽", "人", "族")
_HANT_SUFFIXES = ("獸人", "獸", "人", "族")
_JP_SUFFIXES = ("獣人", "獣", "人", "族")
# 简繁日相同。头、吻、尾、蹄不收。这里是 Pixiv，龙穴、虎穴留在表里。
_BODY_SUFFIXES = ("身", "爪", "根", "棒", "穴")
_HANT_CHARS = set("龍獸龜馬魚鳥貓獅豬鱷鯨膠紅黃綠藍頭門車貝見")
_LATEX_STEMS = {"胶", "膠"}
_BLOCKED_TERMS = {"龟头", "龜頭"}

# 归一后的身份标记。别名只要含其中之一，就归身份词，不归普通动物。
_IDENTITY_MARKERS = tuple(
	normalize(marker)
	for marker in (
		"兽", "獸", "獣",
		"ケモ", "けも",
		"kemono", "furry",
		"福瑞", "ファーリー", "じゅうじん",
	)
)


class BodyTerm(NamedTuple):
	"""一条正文候选：归一写法、分类、来源、所属规范名、词干。"""

	needle: str
	tier: str
	origin: str
	tag: str
	source: str


def format_body_furry_terms(
	vocab: Vocabulary,
	*,
	simplify: bool | None = None,
) -> str:
	"""给人看的小词表 Markdown。扫描不读这个文件，改词请改 ``tags.toml``。"""
	use_simplify = _use_simplify(simplify)
	kept = _body_terms(vocab, simplify=use_simplify)
	lines = [
		"# 正文小词表",
		"",
		"由 `tags.toml` 的 aliases 生成。词表更新后重写本文件。不要手改，扫描也不读它。",
		"走到这一步时，作者已经在兽人名单里。",
		"",
		"## 怎么计数",
		"",
		(
			f"只看开头 {BODY_SCAN_CHARS} 字，不扫全文。"
			f"每 {BODY_WINDOW_CHARS} 字为一段，同一个词在一段里无论出现几次都算 1 次。"
			f"这个词要在 {BODY_WINDOW_HITS} 段里都出现。"
			f"正文不足 {BODY_WINDOW_CHARS * BODY_WINDOW_HITS} 字时，同一个词出现"
			f" {BODY_WINDOW_HITS} 次即可。"
		),
		"",
		"不同的词不放在一起数。次数不够仍进中转，由人工审核。",
		"",
		(
			f"本表共 {len(kept)} 条。"
			+ ("已收成简体。" if use_simplify else "")
			+ "包括带「兽 / 福瑞 / kemono / furry」的别名、颜色前缀（黑龙、白狼）、"
			"「兽 / 人 / 族」、「身 / 爪 / 根 / 棒 / 穴」，以及两个字以上的动物名（老虎、狐狸）。"
			"单字不收。头、吻、尾、蹄不收。龙穴、虎穴保留。"
			"表名（如 `FurryCore`）也不是词。"
		),
		"",
		(
			"狼人、黑狼分不开西方狼人小说和兽人狼族。作者已经在兽人名单里时，"
			"这两种都按兽人小说处理。"
		),
		"",
		"下面按 `tags.toml` 的标签排列。",
		"",
		"**原文**是 aliases 里写明、并且留在本表的写法。",
		"",
		"**前缀 / 后缀 / 动物名**不是文件里的原文，是从种族别名推出来的。",
		"",
	]
	lines.extend(_format_sections(vocab, kept))
	return "\n".join(lines).rstrip() + "\n"


# 每个 Vocabulary 一份。tags.toml 热加载会换成新对象，这里的旧份随之丢掉。
_TERM_CACHE: weakref.WeakKeyDictionary[
	Vocabulary, dict[bool, tuple[BodyTerm, ...]]
] = weakref.WeakKeyDictionary()


def _use_simplify(simplify: bool | None) -> bool:
	return SIMPLIFY_BODY_TERMS if simplify is None else simplify


@lru_cache(maxsize=1)
def _opencc_pair() -> tuple[object, object]:
	"""进程里只建一次。jp2t 把日文汉字收成繁体，t2s 再收成简体。"""
	import opencc

	return opencc.OpenCC("jp2t"), opencc.OpenCC("t2s")


def simplify_han(text: str) -> str:
	"""``jp2t`` 然后 ``t2s``。转换器只在第一次调用时加载。"""
	jp2t, t2s = _opencc_pair()
	return t2s.convert(jp2t.convert(text))  # type: ignore[attr-defined]


def _body_terms(
	vocab: Vocabulary,
	*,
	simplify: bool | None = None,
) -> tuple[BodyTerm, ...]:
	"""正文候选，长的在前。显式别名优先于后来推出来的同形词。

	同一份词表、同一个开关只算一次，之后用内存里的结果。
	"""
	use_simplify = _use_simplify(simplify)
	cached = _TERM_CACHE.get(vocab)
	if cached is not None and use_simplify in cached:
		return cached[use_simplify]
	found = _collect_body_terms(vocab)
	if use_simplify:
		found = _simplify_terms(found)
	found = _drop_covered_compounds(found)
	ordered = tuple(sorted(found.values(), key=lambda item: (-len(item.needle), item.needle)))
	_TERM_CACHE.setdefault(vocab, {})[use_simplify] = ordered
	return ordered


def _collect_body_terms(vocab: Vocabulary) -> dict[str, BodyTerm]:
	"""展开前的正文候选。显式别名先占位，后来的同形词不覆盖。"""
	found: dict[str, BodyTerm] = {}
	for item in vocab.furry_mention_aliases():
		tier = _term_tier(item.needle)
		if tier is None or item.needle in _BLOCKED_TERMS:
			continue
		if item.origin == "suffix":
			rec = vocab.tags.get(item.tag)
			if isinstance(rec, dict) and _body_mode(rec, "body_suffix") == "off":
				continue
		found.setdefault(
			item.needle,
			BodyTerm(item.needle, tier, item.origin, item.tag, item.source),
		)
	for name, rec in vocab.tags.items():
		if not isinstance(rec, dict) or not vocab._is_furry_race(name):
			continue
		aliases = rec.get("aliases") if isinstance(rec.get("aliases"), list) else []
		for alias in aliases:
			if not isinstance(alias, str):
				continue
			stem = normalize(alias)
			auto = _cjk_stem(stem) and not stem.endswith("人")
			forced = _cjk_text(stem)
			use_prefix = _expand_side(_body_mode(rec, "body_prefix"), auto=auto, forced=forced)
			use_suffix = _expand_side(_body_mode(rec, "body_suffix"), auto=auto, forced=forced)
			if not auto and not use_prefix and not use_suffix:
				continue
			for word, origin in _expansions(stem, prefix=use_prefix, suffix=use_suffix):
				if word in found or word in _BLOCKED_TERMS or len(word) < 2:
					continue
				found[word] = BodyTerm(word, _term_tier(word) or "race", origin, name, stem)
	return found


def _simplify_terms(found: dict[str, BodyTerm]) -> dict[str, BodyTerm]:
	"""收成简体。先进入表的写法留下，繁体和日文并进去，不再各算一条。"""
	folded: dict[str, BodyTerm] = {}
	for item in found.values():
		needle = simplify_han(item.needle)
		if needle in _BLOCKED_TERMS or len(needle) < 2:
			continue
		source = simplify_han(item.source) if item.source else item.source
		folded.setdefault(
			needle,
			BodyTerm(needle, _term_tier(needle) or item.tier, item.origin, item.tag, source),
		)
	return folded


def _drop_covered_compounds(found: dict[str, BodyTerm]) -> dict[str, BodyTerm]:
	"""两字词只丢掉已经被单字词盖住的一侧。

	``红狮`` 在 ``红狮子`` 里，前缀不必再生成。``狮兽人`` 不在 ``狮子兽人`` 里，后缀留下。
	``虎兽人`` 在 ``老虎兽人`` 里，后缀不必再生成。``红虎`` 不在 ``红老虎`` 里，前缀留下。
	"""
	prefix_chars: set[str] = set()
	suffix_chars: set[str] = set()
	for item in found.values():
		if len(item.source) != 1 or not _cjk_text(item.source):
			continue
		if item.origin == "prefix":
			prefix_chars.add(item.source)
		elif item.origin == "suffix":
			suffix_chars.add(item.source)
	kept: dict[str, BodyTerm] = {}
	for needle, item in found.items():
		source = item.source
		if len(source) == 2 and _cjk_text(source):
			if item.origin == "prefix" and source[0] in prefix_chars:
				continue
			if item.origin == "suffix" and source[1] in suffix_chars:
				continue
		kept[needle] = item
	return kept


def _cjk_text(surface: str) -> bool:
	"""纯中日汉字，不含英文字母。"""
	if not surface or any("a" <= char <= "z" for char in surface):
		return False
	return all("\u4e00" <= char <= "\u9fff" for char in surface)


def _cjk_stem(surface: str) -> bool:
	return _cjk_text(surface) and 1 <= len(surface) <= 3


def _body_mode(rec: dict, field: str) -> str:
	"""``true`` 强制展开，``false`` 关掉，省略只走原来的词干规则。"""
	value = rec.get(field)
	if value is True:
		return "force"
	if value is False:
		return "off"
	return "auto"


def _expand_side(mode: str, *, auto: bool, forced: bool) -> bool:
	if mode == "off":
		return False
	if mode == "force":
		return forced
	return auto


def _expansions(
	stem: str,
	*,
	prefix: bool = True,
	suffix: bool = True,
) -> list[tuple[str, str]]:
	hant = any(char in _HANT_CHARS for char in stem)
	jp = "獣" in stem or "竜" in stem
	prefixes = _SHARED_PREFIXES + (_HANT_PREFIXES if hant else _HANS_PREFIXES)
	suffixes = _JP_SUFFIXES if jp else (_HANT_SUFFIXES if hant else _HANS_SUFFIXES)
	words: list[tuple[str, str]] = []
	if prefix and stem not in _LATEX_STEMS:
		words.extend((prefix + stem, "prefix") for prefix in prefixes)
	if suffix:
		for suffix in suffixes + _BODY_SUFFIXES:
			if stem.endswith("人") and suffix == "人":
				continue
			words.append((stem + suffix, "suffix"))
	# 龙龙这种叠字不是动物名。老虎、狐狸这种两个字以上的才收。
	if len(stem) >= 2 and len(set(stem)) > 1:
		words.append((stem, "name"))
	return words


def _format_sections(vocab: Vocabulary, kept: tuple[BodyTerm, ...]) -> list[str]:
	by_tag: dict[str, list[BodyTerm]] = {}
	for item in kept:
		by_tag.setdefault(item.tag, []).append(item)
	lines: list[str] = []
	for name in sorted(by_tag, key=vocab.sort_key):
		lines.append(f"## {name}")
		lines.append("")
		items = by_tag[name]
		aliases = [item for item in items if item.origin == "alias"]
		if aliases:
			aliases.sort(key=lambda item: _alias_position(vocab, name, item.source))
			lines.append("- 原文：" + "、".join(_show_alias(item) for item in aliases))
		sources = list(dict.fromkeys(
			item.source for item in items if item.origin != "alias"
		))
		sources.sort(key=lambda source: _alias_position(vocab, name, source))
		for source in sources:
			owned = [item for item in items if item.source == source and item.origin != "alias"]
			prefixes = _ordered_needles(owned, "prefix", _prefix_order(source))
			suffixes = _ordered_needles(owned, "suffix", _suffix_order(source))
			names = [item.needle for item in owned if item.origin == "name"]
			if prefixes:
				lines.append(f"- 由 {_code(source)} 加前缀：" + "、".join(_code(word) for word in prefixes))
			if suffixes:
				lines.append(f"- 由 {_code(source)} 加后缀：" + "、".join(_code(word) for word in suffixes))
			if names:
				lines.append("- 动物名：" + "、".join(_code(word) for word in names))
		lines.append("")
	return lines


def _prefix_order(stem: str) -> tuple[str, ...]:
	hant = any(char in _HANT_CHARS for char in stem)
	prefixes = _SHARED_PREFIXES + (_HANT_PREFIXES if hant else _HANS_PREFIXES)
	return tuple(prefix + stem for prefix in prefixes)


def _suffix_order(stem: str) -> tuple[str, ...]:
	hant = any(char in _HANT_CHARS for char in stem)
	jp = "獣" in stem or "竜" in stem
	suffixes = _JP_SUFFIXES if jp else (_HANT_SUFFIXES if hant else _HANS_SUFFIXES)
	return tuple(stem + suffix for suffix in suffixes + _BODY_SUFFIXES)


def _ordered_needles(items: list[BodyTerm], origin: str, order: tuple[str, ...]) -> list[str]:
	have = {item.needle for item in items if item.origin == origin}
	return [word for word in order if word in have]


def _alias_position(vocab: Vocabulary, name: str, source: str) -> int:
	rec = vocab.tags.get(name)
	aliases = rec.get("aliases") if isinstance(rec, dict) else None
	if not isinstance(aliases, list):
		return 0
	for index, alias in enumerate(aliases):
		if isinstance(alias, str) and normalize(alias) == normalize(source):
			return index
	return len(aliases)


def _code(text: str) -> str:
	"""词放进行内代码，避免 ``*``、``_`` 被 Markdown 吃掉。"""
	return "`" + text.replace("`", "\\`") + "`"


def _show_alias(item: BodyTerm) -> str:
	"""词表写法与实际计数不一致时，两种都写出来。"""
	needle = _code(item.needle)
	if normalize(item.source) == item.needle and item.source != item.needle:
		return f"{needle}（词表写作 {_code(item.source)}）"
	return needle


def body_furry_rows(
	vocab: Vocabulary,
	*,
	simplify: bool | None = None,
) -> tuple[tuple[str, str, str], ...]:
	"""``((归一写法, "identity" | "anthro" | "race", 来源), ...)``，长的在前。"""
	terms = _body_terms(vocab, simplify=simplify)
	return tuple((item.needle, item.tier, item.origin) for item in terms)


def body_furry_terms(
	vocab: Vocabulary,
	*,
	simplify: bool | None = None,
) -> tuple[tuple[str, str], ...]:
	"""小词表 → ``((归一写法, "identity" | "anthro"), ...)``，长的在前。

	长的在前是为了扫描时先吃掉「兽人小说」，不要再把里面的「兽人」计一次。
	"""
	return tuple((needle, tier) for needle, tier, _origin in body_furry_rows(vocab, simplify=simplify))


def body_suggests_furry(
	text: str | None,
	*,
	vocab: Vocabulary | None = None,
	simplify: bool | None = None,
) -> bool:
	"""正文开头是否足以视为兽人小说。

	只看前 ``BODY_SCAN_CHARS`` 字。同一个词在每个 ``BODY_WINDOW_CHARS`` 字窗口里
	最多算 1 次，并且要落在 ``BODY_WINDOW_HITS`` 个窗口里。正文比两个窗口还短时，
	退回到「同一个词出现这么多次」。不同的词不累加。
	"""
	if not text or not str(text).strip():
		return False
	vocabulary = vocab
	if vocabulary is None:
		try:
			vocabulary = tags_module.get_vocabulary()
		except Exception:
			logger.debug("正文兽人判定时词表不可用，不视为兽人", exc_info=True)
			return False
	use_simplify = _use_simplify(simplify)
	terms = body_furry_terms(vocabulary, simplify=use_simplify)
	if not terms:
		return False
	folded = _fold_body(str(text))[:BODY_SCAN_CHARS]
	if use_simplify:
		folded = simplify_han(folded)
	if not folded:
		return False
	use_windows = len(folded) >= BODY_WINDOW_CHARS * BODY_WINDOW_HITS
	counts: dict[str, int] = {}
	windows: dict[str, set[int]] = {}
	for match in _pattern(terms).finditer(folded):
		term = match.group(0)
		counts[term] = counts.get(term, 0) + 1
		if use_windows:
			windows.setdefault(term, set()).add(match.start() // BODY_WINDOW_CHARS)
			reached = len(windows[term]) >= BODY_WINDOW_HITS
		else:
			reached = counts[term] >= BODY_WINDOW_HITS
		if reached:
			logger.info(
				"正文词「%s」在开头 %d 字里达到门槛，视为兽人小说",
				term, len(folded),
			)
			return True
	return False


def _term_tier(needle: str) -> str | None:
	if len(needle) < 2:
		return None
	if any(marker in needle for marker in _IDENTITY_MARKERS):
		return "identity"
	# 狼人 / 龙人 / 猫兽人。身份词里的「兽人」已经在上面归类。
	if needle.endswith("人"):
		return "anthro"
	return None


def _fold_body(text: str) -> str:
	"""与标签归一同一套 NFKC + casefold，空白折成一个空格，避免跨行粘成一个词。"""
	folded = unicodedata.normalize("NFKC", text).casefold()
	return re.sub(r"\s+", " ", folded)


@lru_cache(maxsize=4)
def _pattern(terms: tuple[tuple[str, str], ...]) -> re.Pattern[str]:
	"""长词在前的正则。纯 ASCII 词加上字母边界，避免 kemono 命中 kemonos。"""
	parts: list[str] = []
	for needle, _tier in terms:
		body = re.escape(needle)
		if needle.isascii():
			body = rf"(?<![a-z]){body}(?![a-z])"
		parts.append(body)
	return re.compile("|".join(parts))
