"""标签词表（tags.toml）：加载 / 校验 / 解析。

设计见 docs/08-标签词表.md：
	- 复合标签（有 parts）：拆成基础标签，自身默认不输出；print = true 时也输出自身；
	- parts 内的标签按其自身规则继续解析：有 parents 就继续继承；
	- 分类标签（有 parents）：默认输出自己 + parents 的传递闭包；
	- 纯原子标签（无 parts、无 parents）：默认输出自己；
- species 组别名的类人后缀（人 / 兽人 / 獸人 / 獣人）在索引阶段自动扩展，只用于匹配；
	- print 是所有标签通用的自身输出开关：false 隐藏自身，true 强制输出自身；
	  省略时按类型取默认值（parts 默认 false，其余默认 true）；
	- parts 与 parents 互斥，且上级只能是原子标签；
	- TOML 字段 print 在 Python 内读取为 print_self，避免遮蔽内置 print。

本模块不碰网络与 Telegram：给一份 TOML 数据，得到规范标签集合。
校验在 `Vocabulary` 构造时完成，结果读 `errors` / `warnings`：
errors 非空应阻断启动，warnings 打日志即可。改完词表跑
`pytest test/test_tags.py -q`（含两份词表的守门用例）就能确认没写坏。

运行时用 `get_vocabulary()` 拿进程内唯一实例（首次加载就把 errors / warnings 写进日志）；
`data/tags.toml` 的 mtime/size 变了会自动热加载，写坏时保留旧词表。

接线方式：**数据入口一次搞定**。`sources.base` 的 `Novel/Series/Author.__post_init__`
调用 `canonicalize_tags()` 把来源写法换成规范名——txt 头部、私聊文案、缓存、分享都自动生效，
新代码不需要再接线。未识别写法的留档**不在这里写盘**：

	set_unknown_recorder(fn)    由 services 启动时装配（services/tag_service.install_tag_archive）
	                            装配时还会清掉词表已认识的旧留档
	set_vocabulary_reload_hook(fn) 同上装配：词表热加载成功后回调（如再清一次旧留档）
	                            fn 为空时只打 debug 日志，sources 不 import storage
	canonicalize_tags()         入口规范化：不截断；词表缺失 / 出错时原样返回，不阻断抓取
	display_tags()              展示：排序 + 截断 + 未识别写法原样带出（业务侧要限流时用）
"""

from __future__ import annotations

import logging
import re
import threading
import tomllib
import unicodedata
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, NamedTuple


NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
# 来源标签的唯一分隔符：只按 / 拆（不含空格、逗号等）
SPLIT_RE = re.compile(r"/+")
# 表头行 [Name]（不含数组表 [[Name]]）：把 tomllib 的「重复声明」翻译成行号提示
TABLE_HEADER_RE = re.compile(r"^\s*\[([^\[\]]+)]\s*(?:#.*)?$")
# tomllib 的定位后缀：3.12 还没有 .lineno / .colno 属性，只能从消息里取
TOML_POSITION_RE = re.compile(r"\(at line (\d+), column (\d+)\)")
# 顶层非标签的保留键
RESERVED = {"meta"}
MATCH_MODES = {"casefold"}
SUPPORTED_SCHEMA = 2
DEFAULT_ORDER = 10**6
# species 组别名的类人后缀：熊 → 熊人 / 熊兽人 / 熊獸人 / 熊獣人，最终都解析成 Bear。
# 只扩展匹配索引，不改 aliases、不影响输出；显式别名 / 规范名优先（如「狼人」仍归 WereWolf）。
SPECIES_GROUP = "species"
SPECIES_SUFFIXES = ("人", "兽人", "獸人", "獣人")
PERSON_SUFFIX = "人"


class FurryMention(NamedTuple):
	"""一条正文候选：归一后的写法、它从哪来、属于哪个规范名。

	``origin`` 为 ``alias`` 时，``source`` 就是这条别名本身。
	``origin`` 为 ``suffix`` 时，``source`` 是被扩展的别名（如「狼」），
	``needle`` 是加上「人 / 兽人」之后的写法。
	"""

	needle: str
	origin: str
	tag: str
	source: str


# 这些组的规范名惯例是全小写（#en #zh #txt），其余组建议 PascalCase
LOWERCASE_GROUPS = {"format", "lang"}
DEFAULT_PATH = Path(__file__).parent.parent.resolve() / "data" / "tags.toml"
logger = logging.getLogger(__name__)

# 未识别写法的留档实现：(归一键, 原样写法) → 写入 data/unknown_tags.json
# 由 services 层启动时注入；默认是空实现，保证 sources 不依赖 storage
UnknownRecorder = Callable[[Iterable[tuple[str, str]]], object]


def _ignore_unknown(_entries: Iterable[tuple[str, str]]) -> None:
	"""默认留档实现：什么都不做（没装配时 sources 不碰存储）。"""


_recorder: UnknownRecorder = _ignore_unknown


def normalize(s: str) -> str:
	"""NFKC + 去 # + 折叠空白 + casefold。所有匹配键都经过这里。"""
	s = unicodedata.normalize("NFKC", s).strip()
	s = s.lstrip("#＃").strip()
	s = re.sub(r"\s+", " ", s)
	return s.casefold()


def _surface(raw: str) -> str:
	"""展示用的原样写法：NFKC + 去前导 #，其余保持来源大小写。"""
	text = unicodedata.normalize("NFKC", raw).strip()
	return text.lstrip("#＃").strip()


def _split_surface_pieces(surface: str) -> list[str]:
	"""只按 ``/`` 拆成非空片段，保留各片段在来源里的表面写法。"""
	return [piece.strip() for piece in SPLIT_RE.split(surface) if piece.strip()]


def _cjk_alias(surface: str) -> bool:
	"""别名里没有英文字母。species 后缀只扩展这种写法。"""
	return not any("a" <= char <= "z" for char in normalize(surface))


def _is_str_list(value: Any) -> bool:
	return isinstance(value, list) and all(isinstance(x, str) for x in value)


def _duplicated_aliases(aliases: list[str]) -> list[str]:
	"""按 normalize() 找出重复的别名，返回重复出现的原样写法（保持出现顺序）。"""
	seen: set[str] = set()
	duplicates: list[str] = []
	for alias in aliases:
		key = normalize(alias)
		if key in seen and alias not in duplicates:
			duplicates.append(alias)
		seen.add(key)
	return duplicates


class VocabularyLoadError(ValueError):
	"""词表文件读不进来：编码错误 / TOML 语法错误。

	消息已经带文件名、行列与修复提示，`str(exc)` 就能直接贴进 issue 或终端。
	（继承 ValueError：调用方原有 `except ValueError` 仍然能接住。）
	"""


class Vocabulary:
	"""一份 tags.toml 的解析结果：别名索引 + 输出闭包 + 校验问题。"""

	def __init__(self, data: dict[str, Any]) -> None:
		meta = data.get("meta")
		self.meta: dict[str, Any] = meta if isinstance(meta, dict) else {}
		self.tags: dict[str, Any] = {
			str(key): value for key, value in data.items() if key not in RESERVED
		}
		self.errors: list[str] = []
		self.warnings: list[str] = []
		self.alias_index: dict[str, str] = {}
		# 组 → 序号，决定输出顺序的第一关键字
		self.group_rank: dict[str, int] = {}
		# 只存顶层解析结果，且是不可变集合：对外一律给副本
		self._resolved: dict[str, frozenset[str]] = {}
		# 兽人种族别名（归一后、按长度降序）：is_furry 子串补判用，首次用时再建
		self._race_needles: tuple[str, ...] | None = None
		# 闭包含 Furry 的正文候选，首次用时再建
		self._mention_aliases: tuple[FurryMention, ...] | None = None
		self._validate()
		self._build_index()
		self._build_group_rank()
		self._check_cycles()


	# ---------- 校验 ----------
	def _err(self, msg: str) -> None:
		self.errors.append(msg)


	def _warn(self, msg: str) -> None:
		self.warnings.append(msg)


	def _validate(self) -> None:
		schema = self.meta.get("schema")
		if schema is None:
			self._warn("meta.schema 未配置，按 schema=2 处理")
		elif schema != SUPPORTED_SCHEMA:
			self._err(f"meta.schema 必须是 {SUPPORTED_SCHEMA}，当前为 {schema!r}")
		match = self.meta.get("match")
		if match is not None and match not in MATCH_MODES:
			self._err(f"meta.match 只支持 {sorted(MATCH_MODES)}；归一规则写死在 normalize() 里")

		seen: dict[str, str] = {}
		for name, rec in self.tags.items():
			if not NAME_RE.match(name):
				self._err(f"{name!r}: 标签名必须是 [A-Za-z][A-Za-z0-9_]*")
			cf = name.casefold()
			if cf in seen:
				self._err(f"标签名仅大小写不同：{seen[cf]!r} 与 {name!r}")
			seen[cf] = name
			if not isinstance(rec, dict):
				self._err(f"{name!r}: 记录必须是表")
				continue
			group = rec.get("group")
			if group is not None and not isinstance(group, str):
				self._err(f"{name}.group: 必须是字符串")
			elif isinstance(group, str) and group not in LOWERCASE_GROUPS and not name[:1].isupper():
				self._warn(f"{name!r}: 建议改成 PascalCase（输出就是 #{name}）")
			order = rec.get("order")
			if order is not None and (not isinstance(order, int) or isinstance(order, bool)):
				self._err(f"{name}.order: 必须是整数，当前为 {order!r}")
			for field in ("parts", "parents", "aliases"):
				if field in rec and not _is_str_list(rec[field]):
					self._err(f"{name}.{field}: 必须是字符串数组")

		for name, rec in self.tags.items():
			if not isinstance(rec, dict):
				continue
			parts = rec.get("parts") if _is_str_list(rec.get("parts")) else []
			parents = rec.get("parents") if _is_str_list(rec.get("parents")) else []
			if parts and parents:
				self._err(f"{name}: parts 与 parents 互斥（复合标签只拆分，原子标签才加上级）")
			if "print" in rec:
				print_self = rec["print"]
				if not isinstance(print_self, bool):
					self._err(f"{name}.print: 必须是布尔值")
			for field in ("body_prefix", "body_suffix"):
				if field in rec and not isinstance(rec[field], bool):
					self._err(f"{name}.{field}: 必须是布尔值")
			for field in ("parts", "parents"):
				refs = rec.get(field) if _is_str_list(rec.get(field)) else []
				for ref in refs:
					if ref not in self.tags:
						self._err(f"{name}.{field}: 未定义的标签 {ref!r}")
					elif ref == name:
						self._err(f"{name}.{field}: 不能引用自己")
			for ref in parents:
				target = self.tags.get(ref)
				if isinstance(target, dict) and target.get("parts"):
					self._err(f"{name}.parents: 上级 {ref!r} 是复合标签；上级必须是原子标签")
			for ref in parts:
				target = self.tags.get(ref)
				if isinstance(target, dict) and target.get("parts"):
					self._err(f"{name}.parts: {ref!r} 也是复合标签；parts 不支持嵌套")
			aliases = rec.get("aliases") if _is_str_list(rec.get("aliases")) else []
			duplicates = _duplicated_aliases(aliases)
			if duplicates:
				self._warn(
					f"{name}: aliases 内部有重复 {duplicates}（已忽略，不影响结果）"
				)
			if any(normalize(alias) == name.casefold() for alias in aliases):
				self._warn(f"{name}: 不必把规范名自己写进 aliases")


	# ---------- 索引 ----------
	def _build_index(self) -> None:
		"""规范名 + 别名 → 匹配键索引；归一后全局唯一。"""
		for name, rec in self.tags.items():
			if not isinstance(rec, dict):
				continue
			aliases = rec.get("aliases") if _is_str_list(rec.get("aliases")) else []
			for surface in [name, *aliases]:
				self._index_surface(name, surface)
		self._build_species_suffix_index()

	def _index_surface(self, name: str, surface: str) -> None:
		"""登记一条来源写法；空写法 / 撞车按原有规则处理（撞车记 ERROR）。"""
		key = normalize(surface)
		if not key:
			self._err(f"{name}: 空别名")
			return
		prev = self.alias_index.get(key)
		if prev is not None and prev != name:
			self._err(f"别名冲突 {surface!r}: {prev!r} 与 {name!r}")
		self.alias_index[key] = name

	def _build_species_suffix_index(self) -> None:
		"""species 别名自动扩展「类人」写法：熊 → 熊人 / 熊兽人 / 熊獸人 / 熊獣人。

		只处理 ``group = "species"`` 且写了 ``aliases`` 的标签；别名本身已经以
		「人」结尾时不再追加（避免 ``狼人人`` 这种写法）。

		生成的是**匹配键**，不写进 ``aliases``、不参与输出、不算别名冲突：
		- 第二轮才登记，所以显式别名 / 规范名永远优先（「狼人」还是 WereWolf、
		  「龙人」还是 AnthroDragon）；
		- 键已存在就跳过，先出现的标签保留该写法；
		- 这是精确匹配的扩展，不是子串匹配：``猫耳`` 仍然不会命中 Cat。
		"""
		for name, rec in self.tags.items():
			if not isinstance(rec, dict) or rec.get("group") != SPECIES_GROUP:
				continue
			aliases = rec.get("aliases") if _is_str_list(rec.get("aliases")) else []
			for alias in aliases:
				surface = _surface(alias)
				if not surface or surface.endswith(PERSON_SUFFIX):
					continue
				for suffix in SPECIES_SUFFIXES:
					key = normalize(surface + suffix)
					if key and key not in self.alias_index:
						self.alias_index[key] = name


	def _build_group_rank(self) -> None:
		"""组顺序：meta.groups 显式声明，否则按词表里 group 首次出现的顺序。"""
		declared = self.meta.get("groups")
		if _is_str_list(declared) and declared:
			order = list(dict.fromkeys(declared))
			self.group_rank = {group: index for index, group in enumerate(order)}
			for name, rec in self.tags.items():
				group = rec.get("group") if isinstance(rec, dict) else None
				if isinstance(group, str) and group and group not in self.group_rank:
					self._warn(f"{name}.group: {group!r} 不在 meta.groups 里，排在最后")
			return
		derived: list[str] = []
		for rec in self.tags.values():
			group = rec.get("group") if isinstance(rec, dict) else None
			if isinstance(group, str) and group and group not in derived:
				derived.append(group)
		self.group_rank = {group: index for index, group in enumerate(derived)}


	def _check_cycles(self) -> None:
		color = {name: 0 for name in self.tags}
		reported: set[str] = set()

		def dfs(name: str, path: list[str]) -> None:
			color[name] = 1
			rec = self.tags.get(name)
			rec = rec if isinstance(rec, dict) else {}
			for field in ("parts", "parents"):
				refs = rec.get(field) if _is_str_list(rec.get(field)) else []
				for ref in refs:
					if ref not in self.tags:
						continue
					if color[ref] == 1:
						cycle = " -> ".join([*path, name, ref])
						if cycle not in reported:
							reported.add(cycle)
							self._err("循环：" + cycle)
					elif color[ref] == 0:
						dfs(ref, [*path, name])
			color[name] = 2

		for name in self.tags:
			if color[name] == 0:
				dfs(name, [])


	# ---------- 解析 ----------
	def resolve(self, name: str) -> set[str]:
		"""规范名 → 输出集合（默认只有原子标签；print=true 可包含 compound 自身）。

		纯函数：不排序、不落盘。未知名只返回空集合（打 debug，不写进
		`unknown_tags`——入参已经是规范名，不命中说明调用方写了词表里没有的名字）。

		返回的是副本：调用方随便 `add` / `|=` 都改不到内部缓存。
		"""
		if name not in self.tags:
			logger.debug("resolve() 收到词表里没有的规范名：%r", name)
		return set(self._resolve(name, ()))

	def _resolve(self, name: str, stack: tuple[str, ...]) -> set[str]:
		"""带防环栈的递归实现：只有顶层结果（stack 为空）才写缓存。

		递归中途的局部结果会被 `stack` 截断（环已在校验阶段报 ERROR），
		写进缓存会把错误结果永久留下来，所以一律不缓存、不改缓存。
		"""
		cached = self._resolved.get(name)
		if cached is not None:
			return set(cached)
		if name in stack or name not in self.tags:
			return set()
		rec = self.tags[name]
		if not isinstance(rec, dict):
			return set()
		parts = rec.get("parts") if _is_str_list(rec.get("parts")) else []
		print_self = rec.get("print")
		if print_self is None:
			print_self = not parts
		out: set[str] = {name} if print_self is not False else set()
		for ref in parts:
			out |= self._resolve(ref, (*stack, name))
		parents = rec.get("parents") if _is_str_list(rec.get("parents")) else []
		for ref in parents:
			out |= self._resolve(ref, (*stack, name))
		if not stack:
			self._resolved[name] = frozenset(out)
		return out.copy()


	def resolve_one(self, raw: str) -> list[str] | None:
		"""任意来源写法 → 命中的规范名；完全不命中返回 None。

		一律先按 ``/`` 拆分，再对每个片段独立匹配（无整串优先）。
		不含 ``/`` 时等价于单片段整串匹配（带空格的别名如 ``Gay Furry`` 仍可命中）。
		"""
		surface = _surface(raw)
		if not normalize(surface):
			return None
		hits: list[str] = []
		for piece in _split_surface_pieces(surface):
			name = self.alias_index.get(normalize(piece))
			if name is not None and name not in hits:
				hits.append(name)
		return hits or None


	def resolve_all(
		self, raws: Iterable[str], *, record: bool = True
	) -> tuple[list[str], list[str]]:
		"""批量解析 → （已排序的规范名，未识别的原始串）。

		一律按 ``/`` 拆分，片段独立匹配：命中的进规范集合，未命中的片段
		各自进入 residual（不再把整串 ``A/B/C`` 记成一条未知）。

		解析到此为止：这是**唯一的留档点**——未识别写法默认写进
		`data/unknown_tags.json`（同一次调用内去重，`count` 记「作品数」）。
		`record=False` 只解析不留档（试规则 / 单测）。
		"""
		out: set[str] = set()
		rest: list[str] = []
		for raw in raws:
			if not isinstance(raw, str):
				continue
			surface = _surface(raw)
			if not normalize(surface):
				continue
			for piece in _split_surface_pieces(surface):
				piece_key = normalize(piece)
				if not piece_key:
					continue
				name = self.alias_index.get(piece_key)
				if name is not None:
					out |= self.resolve(name)
				else:
					rest.append(piece)
		if record and rest:
			_record_residual(rest)
		return sorted(out, key=self.sort_key), rest


	def _is_furry_race(self, name: str) -> bool:
		"""species 组里、闭包含 Furry、且不是「兽人」本身的种族节点。"""
		rec = self.tags.get(name)
		if not isinstance(rec, dict) or rec.get("group") != SPECIES_GROUP:
			return False
		if name == "Furry":
			return False
		parts = rec.get("parts") if _is_str_list(rec.get("parts")) else []
		# 兽人 / 兽文 这类同义词只拆成 Furry，不是龙、狼这种种族
		if parts and set(parts) <= {"Furry"}:
			return False
		return "Furry" in self.resolve(name)


	def furry_race_needles(self) -> tuple[str, ...]:
		"""兽人种族的匹配别名，归一后按长度从长到短。

		含 species 后缀扩展（狼 → 狼人 / 狼兽人），与精确索引同一套写法。
		纯 ASCII 且短于 4 个字符的别名不收，避免把普通英文单词拆碎。
		``#Furry`` 自己的别名不在这里。
		"""
		if self._race_needles is not None:
			return self._race_needles
		found: dict[str, None] = {}
		for name, rec in self.tags.items():
			if not isinstance(rec, dict) or not self._is_furry_race(name):
				continue
			aliases = rec.get("aliases") if _is_str_list(rec.get("aliases")) else []
			for alias in aliases:
				surface = _surface(alias)
				self._add_race_needle(found, surface)
				if not surface or surface.endswith(PERSON_SUFFIX):
					continue
				for suffix in SPECIES_SUFFIXES:
					self._add_race_needle(found, surface + suffix)
		self._race_needles = tuple(sorted(found, key=len, reverse=True))
		return self._race_needles


	@staticmethod
	def _add_race_needle(found: dict[str, None], surface: str) -> None:
		key = normalize(surface)
		if not key or (key.isascii() and len(key) < 4):
			return
		found.setdefault(key, None)


	def furry_mention_aliases(self) -> tuple[FurryMention, ...]:
		"""闭包含 Furry 的正文候选，长的在前。

		只收 ``aliases`` 里写明的写法，不收 TOML 表名（``FurryCore`` 不会变成
		``furrycore``）。兽人种族再按匹配索引同一条规则扩展类人后缀，但只扩展
		不含英文字母的别名：``狼`` → ``狼人`` / ``狼兽人``，不把 ``兽人`` 接到
		``dragonborn`` 后面。显式别名优先于扩展。单字与短 ASCII 不收。
		"""
		if self._mention_aliases is not None:
			return self._mention_aliases
		found: dict[str, FurryMention] = {}
		furry_records: list[tuple[str, dict[str, Any]]] = []
		for name, rec in self.tags.items():
			if not isinstance(rec, dict) or "Furry" not in self.resolve(name):
				continue
			furry_records.append((name, rec))
			aliases = rec.get("aliases") if _is_str_list(rec.get("aliases")) else []
			for alias in aliases:
				surface = _surface(alias)
				self._add_mention_alias(found, surface, "alias", name, surface)
		for name, rec in furry_records:
			# 只扩展种族（狼、龙），不扩展「兽人 / 兽文」这种身份词
			if not self._is_furry_race(name):
				continue
			aliases = rec.get("aliases") if _is_str_list(rec.get("aliases")) else []
			for alias in aliases:
				surface = _surface(alias)
				if not _cjk_alias(surface) or surface.endswith(PERSON_SUFFIX):
					continue
				for suffix in SPECIES_SUFFIXES:
					self._add_mention_alias(
						found, surface + suffix, "suffix", name, surface)
		ordered = sorted(found.values(), key=lambda item: (-len(item.needle), item.needle))
		self._mention_aliases = tuple(ordered)
		return self._mention_aliases


	@staticmethod
	def _add_mention_alias(
		found: dict[str, FurryMention],
		surface: str,
		origin: str,
		tag: str,
		source: str,
	) -> None:
		key = normalize(surface)
		if len(key) < 2 or (key.isascii() and len(key) < 4):
			return
		# 显式别名优先，避免和后面的后缀扩展互相覆盖
		if origin != "alias" and key in found:
			return
		found[key] = FurryMention(key, origin, tag, source)


	def sort_key(self, name: str) -> tuple[int, int, str]:
		"""输出顺序：group（声明序/首次出现序）→ order → 名字。"""
		rec = self.tags.get(name)
		rec = rec if isinstance(rec, dict) else {}
		group = rec.get("group")
		tail = len(self.group_rank)
		rank = self.group_rank.get(group, tail) if isinstance(group, str) else tail
		order = rec.get("order")
		if not isinstance(order, int) or isinstance(order, bool):
			order = DEFAULT_ORDER
		return rank, order, name


# ---------- 加载 ----------
def _duplicate_table_headers(text: str) -> dict[str, list[int]]:
	"""扫出重复声明的表头 → {表名: [行号, ...]}（数组表 ``[[x]]`` 不参与）。"""
	positions: dict[str, list[int]] = {}
	for linenumber, line in enumerate(text.splitlines(), start=1):
		match = TABLE_HEADER_RE.match(line)
		if match:
			positions.setdefault(match.group(1).strip(), []).append(linenumber)
	return {name: lines for name, lines in positions.items() if len(lines) > 1}


def _toml_error_message(
	path: Path, text: str, exc: tomllib.TOMLDecodeError
) -> str:
	"""把 tomllib 的位置型报错翻译成能直接定位 / 修复的一段话。

	tomllib 只说 ``Cannot declare ('Incest',) twice (at line 1093, column 8)``，
	不知道另一处在哪；这里补上重复表头的全部行号与出错源码行。
	"""
	lineno = getattr(exc, "lineno", None)
	colno = getattr(exc, "colno", None)
	if lineno is None:
		match = TOML_POSITION_RE.search(str(exc))
		if match:
			lineno, colno = int(match.group(1)), int(match.group(2))
	where = f"第 {lineno} 行，第 {colno} 列" if lineno else "位置未知"
	parts = [f"标签词表 {path} 解析失败（{where}）：{exc}"]
	duplicates = _duplicate_table_headers(text)
	if duplicates:
		detail = "；".join(
			f"[{name}] 出现在" + "、".join(f"第 {line} 行" for line in lines)
			for name, lines in duplicates.items()
		)
		parts.append(f"表头重复声明：{detail}。同一张表只能声明一次，请合并成一张。")
	lines = text.splitlines()
	if lineno and 0 < lineno <= len(lines):
		parts.append(f"第 {lineno} 行：{lines[lineno - 1].strip()}")
	return "\n".join(parts)


def load_vocabulary(path: str | Path | None = None) -> Vocabulary:
	"""读一份 tags.toml 并完成校验。

	文件缺失直接抛 ``FileNotFoundError``；编码 / TOML 语法错误抛
	``VocabularyLoadError``（消息带文件、行列与修复提示），交给启动流程处理。
	结构性问题不抛异常，读 `Vocabulary.errors`（非空应阻断启动）与 `warnings`。
	"""
	target = Path(path) if path is not None else DEFAULT_PATH
	try:
		text = target.read_text(encoding="utf-8")
	except UnicodeDecodeError as exc:
		raise VocabularyLoadError(
			f"标签词表 {target} 不是 UTF-8 编码：{exc}（请另存为 UTF-8）"
		) from exc
	# Windows 记事本可能带 BOM；TOML 规范不认它，但没必要因此拒载
	if text.startswith("\ufeff"):
		text = text.lstrip("\ufeff")
	try:
		data = tomllib.loads(text)
	except tomllib.TOMLDecodeError as exc:
		raise VocabularyLoadError(_toml_error_message(target, text, exc)) from exc
	return Vocabulary(data)


# ---------- 词表缓存与热加载 ----------
# 缓存 Vocabulary + 来源文件指纹 (mtime_ns, size)：文件没变只做一次 stat，
# 变了就重新 load_vocabulary()；只有加载成功才替换（写坏时保留旧词表）。
_vocab_lock = threading.RLock()
_vocab_cache: Vocabulary | None = None
_vocab_stamp: tuple[int, int] | None = None
_vocab_failed_stamp: tuple[int, int] | None = None
VocabReloadHook = Callable[[Vocabulary], object]
_vocab_reload_hook: VocabReloadHook | None = None


def _vocab_file_stamp() -> tuple[int, int] | None:
	"""词表文件指纹 (mtime_ns, size)；文件不存在 / stat 失败返回 None。"""
	try:
		stat = DEFAULT_PATH.stat()
	except OSError:
		return None
	return (stat.st_mtime_ns, stat.st_size)


def _load_vocabulary_for_cache() -> Vocabulary:
	try:
		vocab = load_vocabulary()
	except VocabularyLoadError as exc:
		# 文件存在但写坏（重复表头 / 语法错误 / 编码不对）才打 ERROR；
		# 文件不存在属于「标签功能未启用」，由调用方按原有约定降级。
		logger.error("标签词表加载失败：%s", exc)
		raise
	for error in vocab.errors:
		logger.error("标签词表：%s", error)
	for warning in vocab.warnings:
		logger.warning("标签词表：%s", warning)
	return vocab


def set_vocabulary_reload_hook(hook: VocabReloadHook | None) -> None:
	"""装配词表热加载成功后的回调（services 启动时调用一次；传 None 清空）。

	sources 不 import storage / services：清理 unknown_tags 之类的动作由上层在回调里做。
	回调抛异常只记 warning，不影响新词表已经生效。
	"""
	global _vocab_reload_hook
	_vocab_reload_hook = hook


def _notify_vocabulary_reloaded(vocab: Vocabulary) -> None:
	hook = _vocab_reload_hook
	if hook is None:
		return
	try:
		hook(vocab)
	except Exception:
		logger.warning("标签词表热加载回调执行失败", exc_info=True)


def reset_vocabulary_cache() -> None:
	"""清空进程内词表缓存（测试用）；下次 ``get_vocabulary()`` 会重新读文件。"""
	global _vocab_cache, _vocab_stamp, _vocab_failed_stamp
	with _vocab_lock:
		_vocab_cache = None
		_vocab_stamp = None
		_vocab_failed_stamp = None


def get_vocabulary() -> Vocabulary:
	"""进程内共享一份词表；``data/tags.toml`` 变化时自动热加载。

	- 文件没变（mtime_ns + size 相同）：直接返回缓存实例（只 stat，不重读 TOML）；
	- 文件变了且加载成功：替换缓存并记 INFO，再调上层注册的回调
	  （``set_vocabulary_reload_hook``，例如清理 unknown_tags.json）；
	- 文件变了但加载失败（TOML 写坏 / 读到半截 / 编码错）：**保留旧词表**并记 ERROR，
	  同一份坏文件不反复重试（等它再次变化再试），不让运行中的进程崩；
	- 首次加载失败照旧抛异常（``VocabularyLoadError`` / ``FileNotFoundError``），
	  交给启动流程 ``services.tag_service.check_vocabulary()`` 处理。
	"""
	global _vocab_cache, _vocab_stamp, _vocab_failed_stamp
	with _vocab_lock:
		stamp = _vocab_file_stamp()
		if _vocab_cache is not None:
			if stamp is None or stamp == _vocab_stamp:
				return _vocab_cache
			if stamp == _vocab_failed_stamp:
				return _vocab_cache
		try:
			vocab = _load_vocabulary_for_cache()
		except VocabularyLoadError:
			_vocab_failed_stamp = stamp
			if _vocab_cache is not None:
				logger.error(
					"标签词表热加载失败，继续使用旧词表（%d 个标签）",
					len(_vocab_cache.tags))
				return _vocab_cache
			raise
		reloaded = _vocab_cache is not None
		_vocab_cache = vocab
		_vocab_stamp = stamp
		_vocab_failed_stamp = None
		if reloaded:
			logger.info("标签词表已热加载：%d 个标签", len(vocab.tags))
			_notify_vocabulary_reloaded(vocab)
		return vocab


# 兼容旧的 lru_cache 风格调用：get_vocabulary.cache_clear()
get_vocabulary.cache_clear = reset_vocabulary_cache  # type: ignore[attr-defined]


# ---------- 展示与未识别记账 ----------
# 评级互斥（业务约定，见 docs/08 §7）：命中 R18 / R18G 时 SFW 不成立。
# 词表里 R18G 的 parents 是 R18，闭包已经带上 R18，所以只看这两个规范名。
EXCLUSIVE_RATINGS = frozenset({"R18", "R18G"})
EXCLUDED_BY_EXCLUSIVE = frozenset({"SFW"})


def set_unknown_recorder(recorder: UnknownRecorder | None) -> None:
	"""装配未识别写法的留档实现（services 启动时调用一次；传 None 恢复空实现）。

	sources 只调用回调，不 import storage —— 留档位置由上层决定（现在是
	`data/unknown_tags.json`，见 `services/tag_service.install_tag_archive()`）。
	"""
	global _recorder
	_recorder = recorder or _ignore_unknown


def _apply_rating_exclusion(tokens: list[str]) -> list[str]:
	"""评级互斥：出现 R18 / R18G 时丢掉 SFW（来源两者都标时按 R18 优先）。"""
	if EXCLUSIVE_RATINGS.isdisjoint(tokens):
		return tokens
	return [tag for tag in tokens if tag not in EXCLUDED_BY_EXCLUSIVE]


def display_tags(
	raws: Iterable[str] | None,
	*,
	limit: int | None = 8,
	vocab: Vocabulary | None = None,
	record: bool = True,
) -> list[str]:
	"""来源写法 → 可直接展示的标签列表（排序 + 截断 + 未识别写法原样带出）。

	- 规范标签按 group / order 排序，`limit` 只约束**规范标签**的数量
	  （`None` 不截断；未识别写法通常很少，不占这个名额，免得被截掉后看不见）；
	- 未识别写法只做全角归一 + 去前导 `#`（大小写保持来源原样），按出现顺序去重，
	  追加在规范标签之后；
	- 评级互斥：规范标签里同时出现 `R18` / `R18G` 时丢掉 `SFW`（先互斥再截断）；
	- 留档由 `resolve_all()` 触发（`record` 透传），一次调用只记一次；
	- `record=False` 只展示不留档（试规则 / 单测 / 自定义词表）；
	- 落盘失败只打 warning，不影响返回结果。
	"""
	vocabulary = vocab if vocab is not None else get_vocabulary()
	tokens, residual = vocabulary.resolve_all(raws or [], record=record)
	tokens = _apply_rating_exclusion(tokens)
	unknown = list(_unique_surfaces(residual).values())
	if limit is not None:
		tokens = tokens[:limit]
	return tokens + unknown


def canonicalize_tags(raws: Iterable[str] | None) -> list[str]:
	"""数据入口规范化：不截断，词表缺失 / 出错时原样返回，绝不阻断抓取。

	`Novel/Series/Author.__post_init__` 用它，所以「构造即规范」：txt 头部、私聊文案、
	file_id 缓存、分享都直接拿到规范标签。幂等：已经规范的写法再跑一遍结果不变。
	"""
	values = [str(raw) for raw in (raws or []) if isinstance(raw, str) and raw.strip()]
	if not values:
		return []
	try:
		return display_tags(values, limit=None)
	except Exception as exc:
		logger.warning(
			"标签规范化失败，保留原始写法：%s（词表有问题，详见启动日志）",
			exc,
			exc_info=True,
		)
		return values


# ---------- 兽人判定 ----------
# 作品级「是不是兽人」先认规范标签 #Furry，**不看 group**：
#   - Human / NonHuman / DemiHuman 虽然也属于 species 组，但不是兽人，不能误判；
#   - Bear / Cat / Dragon 等兽人标签在词表里都挂了 parents（直接或间接）到 Furry，
#     规范化后一定带 #Furry，所以命中它们同样算兽人。
# 精确判定失败时，再用兽人种族别名做子串补判（见 FURRY_RACE_MIN_HITS）：
#   #雷狼龙 / #火龙 / #灭尽龙 不等于 #龙，但都含「龙」。
# 解析本身仍不做子串匹配。这条不变式由 test/test_tags.py 守门。
# 同一标签里命中两次，或两个标签各命中一次，都算达到次数。
FURRY_RACE_MIN_HITS = 2


def is_furry(
	tags: Iterable[str] | None,
	*,
	vocab: Vocabulary | None = None,
	count_race_substrings: bool = False,
) -> bool:
	"""规范化标签 → 是否兽人作品。

	入参应来自 `Novel/Series/Author.tags`（构造时已 `canonicalize_tags()`）或
	`Vocabulary.resolve_all()` 的输出；未规范化的来源写法（如 ``兽人`` / ``熊``）
	请先规范化，这里不再跑别名索引。

	精确判定只认 ``#Furry``：`Bear` / `Cat` 这类子类规范名会通过父集闭包命中
	`Furry`。`Human` / `NonHuman` / `DemiHuman` 的闭包不含 `Furry`，不会被误判。

	``count_race_substrings=True`` 时，精确判定失败后再用兽人种族别名做子串补判：
	标签含「龙」但不是 ``#龙``（如 ``雷狼龙`` / ``火龙`` / ``灭尽龙``）也算一次。
	同一部作品里命中不少于 `FURRY_RACE_MIN_HITS` 次（多个标签，或同一标签里多次）
	才视为兽人。``#Furry`` 自身的别名（兽人 / ケモノ）和 Human 系别名不参与。
	只出现一次仍不算。分享单部小说时打开；作者申请会把多部作品的标签合在一起，
	不要打开，否则两篇各出现一次也会被加成通过。

	正文里的兽人词不在这里数。标签判断不了时，由 `policy.content.body_suggests_furry`
	扫本地 txt。zip 不参与分享，不扫。

	词表不可用时降级为「出现显式 ``#Furry`` 才算」，避免把标签全部当成兽人。
	"""
	if isinstance(tags, str):
		# 单个标签误传字符串时不要逐字符遍历
		tags = (tags,)
	names = {
		str(tag).strip().lstrip("#＃").strip()
		for tag in (tags or ())
		if isinstance(tag, str)
	}
	names.discard("")
	if "Furry" in names:
		return True
	if not names:
		return False
	vocabulary = vocab
	if vocabulary is None:
		try:
			vocabulary = get_vocabulary()
		except Exception:
			# 词表缺失 / TOML 写坏：canonicalize_tags() 会原样保留标签，
			# 此时只认显式 #Furry，宁可转中转频道核对，也不放宽判定。
			logger.debug("兽人判定时词表不可用，只认显式 #Furry", exc_info=True)
			return False
	if any(
		"Furry" in vocabulary.resolve(name)
		for name in names
		if name in vocabulary.tags
	):
		return True
	if not count_race_substrings:
		return False
	hits = furry_race_hits(names, vocabulary)
	if hits >= FURRY_RACE_MIN_HITS:
		logger.debug("兽人判定：种族标签子串命中 %d 次，视为兽人", hits)
		return True
	return False


def furry_race_hits(tags: Iterable[str], vocab: Vocabulary) -> int:
	"""统计标签里嵌进兽人种族别名的次数（精确词表匹配失败后的补判）。

	每个标签先归一，再从左到右取当前位置能配上的最长别名，记 1 次并跳过这段。
	因此 ``虎鲸`` 只算虎鲸一次，不会再拆成「虎」+「鲸」；``雷狼龙`` 里的
	「狼」和「龙」各算一次。同一写法重复出现只计一次。
	"""
	needles = vocab.furry_race_needles()
	if not needles:
		return 0
	total = 0
	seen: set[str] = set()
	for tag in tags:
		if not isinstance(tag, str):
			continue
		surface = normalize(tag)
		if not surface or surface in seen:
			continue
		seen.add(surface)
		total += _count_race_hits(surface, needles)
	return total


def _count_race_hits(surface: str, needles: tuple[str, ...]) -> int:
	"""``needles`` 必须按长度从长到短。命中后跳过整段，避免短别名再计一次。"""
	hits = 0
	index = 0
	length = len(surface)
	while index < length:
		matched = 0
		for needle in needles:
			if surface.startswith(needle, index):
				matched = len(needle)
				break
		if matched:
			hits += 1
			index += matched
		else:
			index += 1
	return hits


def _unique_surfaces(residual: Iterable[str]) -> dict[str, str]:
	"""residual → {归一键: 原样写法}，保持首次出现顺序；空写法直接跳过。"""
	surfaces: dict[str, str] = {}
	for raw in residual:
		if not isinstance(raw, str):
			continue
		surface = _surface(raw)
		key = normalize(surface)
		if not key:
			continue
		surfaces.setdefault(key, surface)
	return surfaces


def _record_residual(residual: Iterable[str]) -> None:
	"""未识别写法留档：同一次解析内按归一写法去重（`count` = 作品数）。"""
	surfaces = _unique_surfaces(residual)
	if not surfaces:
		return
	logger.debug("标签未识别（已原样带出，可补 aliases）：%s", list(surfaces.values()))
	try:
		_recorder(surfaces.items())
	except Exception:
		# 只是记账：磁盘满 / 权限不对都不该让下载和分享失败
		logger.warning("未识别标签落盘失败（不影响解析与展示）", exc_info=True)
