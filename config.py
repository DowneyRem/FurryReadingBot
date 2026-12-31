# config.py
from __future__ import annotations

import os
from urllib.parse import urlsplit

from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()


def _split_list(raw: str) -> list[str]:
	text = (raw or "").replace("||", "\n").replace(",", "\n")
	return [part.strip() for part in text.splitlines() if part.strip()]


# App API 用刷新令牌；Web API 用浏览器 Cookie。PIXIV_API：app / web / auto。
PIXIV_TOKENS = _split_list(os.environ.get("PIXIV_TOKENS", ""))
PIXIV_API = (os.environ.get("PIXIV_API") or "app").strip().lower() or "app"
PIXIV_COOKIE = os.environ.get("PIXIV_COOKIE", "").strip()


# Telegram 频道
FURRY_READING = os.environ.get("FURRY_READING", "").strip()
FURRY_NOVELS = os.environ.get("FURRY_NOVELS", "").strip()
TEST_CHANNEL = os.environ.get("TEST_CHANNEL", "").strip()
TRANSIT_CHANNEL = os.environ.get("TRANSIT_CHANNEL", "").strip()
if not TRANSIT_CHANNEL:
	TRANSIT_CHANNEL = TEST_CHANNEL

# Telegram 群组：分享时同时发这里（prod 用 FURRY_READING_NEW_GROUP，test 用 TEST_GROUP）
FURRY_READING_NEW_GROUP = os.environ.get("FURRY_READING_NEW_GROUP", "").strip()
TEST_GROUP = os.environ.get("TEST_GROUP", "").strip()


# WebDAV 归档（可选）：仅在确认进入正式频道时上传长期区 root/小说/年/月
# 触发：用户公开/匿名分享到正式频道，或中转管理员 cfy 放行
# SHARE_MODE=test 不写生产根目录；配了 WEBDAV_TEST_ROOT 才上传到那个根
WEBDAV_BASEURL = os.environ.get("WEBDAV_BASEURL", "").strip()
WEBDAV_USERNAME = os.environ.get("WEBDAV_USERNAME", "").strip()
WEBDAV_PASSWORD = os.environ.get("WEBDAV_PASSWORD", "").strip()
WEBDAV_ROOT = "兽人小说"
WEBDAV_OFFICIAL_DIR = "小说"
WEBDAV_TEST_ROOT = os.environ.get("WEBDAV_TEST_ROOT", "").strip()


def read_share_mode(raw: str | None) -> str:
	"""空值按 prod。大小写与首尾空白不影响。"""
	return (raw or "prod").strip().lower() or "prod"


# 分享模式：test 只发测试频道；prod 按评分分流到正式频道。来自环境变量，默认 prod
SHARE_MODES = ("test", "prod")
SHARE_MODE = read_share_mode(os.environ.get("SHARE_MODE"))
# prod 模式下，评分达到该值的作品同时发到兽人阅读和兽人小说；否则只发兽人小说
SHARE_SCORE_THRESHOLD = 6.5


# update 并发数：1 = 串行处理；越高越容易撞 Telegram 限流，也会把磁盘和线程池打满。
CONCURRENT_UPDATES = 8
# 作者整包（dan）未命中缓存时脱离当前 update，在后台打包。
# 同时进行的个数与上面的 update 并发分开：1 = 同时只打一个，避免叠乘打满 Pixiv。
# 系列 zip 另有名额，不要把这里调高，否则两条后台抓取会叠在一起打 Pixiv。
AUTHOR_PACK_CONCURRENCY = 1
# 系列 zip（dsz）未命中缓存时同样脱离当前 update。名额与作者整包分开，也是 1：
# 脱离 update 之后不能再靠 CONCURRENT_UPDATES 封顶。
SERIES_ZIP_CONCURRENCY = 1


# 时间参数：storage 里的 TTL / 冷却 / 有效期 -----
# 按一次使用流程的先后顺序排列：抓来源 → 下载产物 → 分享 → 分享记录保留 → 下架申请 → 申请冷却 → 申请记录保留
# ① 抓来源：同一链接的 JSON 响应缓存多久；预检 / 解析系列 / 打包共用同一份
FETCH_CACHE_TTL_HOURS = 24
# ② 下载产物：file_id 在该时间（天）内可直接复用，不再重新上传
FILE_CACHE_TTL_DAYS = 3
# 本地源文件与 file_id 缓存同寿：缓存过期清理时一并删本地；
# 延迟任务作兜底（进程内 create_task，重启后靠 clear_work_root）。
# 分享成功 / 拒绝会提前删，不必等满 TTL。
LOCAL_FILE_KEEP_SECONDS = int(FILE_CACHE_TTL_DAYS * 24 * 3600)
# ③ 分享：同一部作品在该时间（天）内不会重复发送到频道
SHARE_COOLDOWN_DAYS = 3
# 自动私密分享：下载后该时间（分钟）内用户没做任何分享选择（公开 / 私密 / 拒绝），
# 到期自动按「私密分享」发到频道（署名匿名、不加「下载作者」次数）；
# 用户点过任一分享按钮就取消待办
AUTO_PRIVATE_SHARE_MINUTES = 30
AUTO_PRIVATE_SHARE_SECONDS = AUTO_PRIVATE_SHARE_MINUTES * 60
# 自动私密分享成功后给下载者的私聊提示：发送后多少秒自动删除（不留长期占着会话）
AUTO_SHARE_NOTICE_DELETE_SECONDS = 5 * 60
# ④ 分享记录：频道消息保留多久；下架核验通过后按记录回溯删除
SHARE_RECORD_TTL_DAYS = 365 * 2
# ⑤ 下架申请：点「申请下架」后必须在该时间（分钟）内提交后台截图，过期作废
BLACK_REQUEST_MATERIAL_TTL_MINUTES = 30
# ⑥ 申请冷却：同一作者在该时间（小时）内只能申请一次（兽人名单 / 黑名单共用）
#    兽人名单按「提交申请」算；黑名单按「提交截图送审」算（受理后超过材料时限未交截图会作废，不该再等整个冷却期）
APPLY_COOLDOWN_HOURS = 24
# ⑦ 申请记录保留：已结束（通过 / 拒绝）的申请在该时间（天）后淘汰
#    还在流程里的申请（pending / pending_material / pending_review）不按 TTL 淘汰：
#    等审核的不能凭空消失，等截图的过期后要被下一位申请人接手（见 storage/black_request.py）
FURRY_REQUEST_TTL_DAYS = 90
# 拉黑记录本身就是「作者本人申请下架」的凭据，比被拒的兽人作者申请留得更久
BLACK_REQUEST_TTL_DAYS = 365
# ⑧ 下载作者配额：每个 TG 用户每天可下载作者的基础次数；
#    每次成功公开分享 +AUTHOR_DOWNLOAD_SHARE_BONUS 次（当日有效），封顶规则：
#    非会员 = min(基础 + 分享奖励, AUTHOR_DOWNLOAD_MAX_DAILY_LIMIT)；
#    会员   = min(基础 + AUTHOR_DOWNLOAD_MEMBER_BONUS + 分享奖励,
#                 AUTHOR_DOWNLOAD_MEMBER_MAX_DAILY_LIMIT)（按 UTC+8 自然日重置）
AUTHOR_DOWNLOAD_DAILY_LIMIT = 1
AUTHOR_DOWNLOAD_SHARE_BONUS = 1
AUTHOR_DOWNLOAD_MAX_DAILY_LIMIT = 5
AUTHOR_DOWNLOAD_MEMBER_BONUS = 5
AUTHOR_DOWNLOAD_MEMBER_MAX_DAILY_LIMIT = 10


def author_daily_cap(*, member: bool) -> int:
	"""当天作者下载的基础次数。``/sponsor`` 按这个数现算，不写死。

	会员是基础加会员加成，否则只有基础，并且不超过对应封顶。
	公开分享能再加的次数不计入这里。``member_max <= 0`` 视为没有会员档。
	"""
	member_tier = member and AUTHOR_DOWNLOAD_MEMBER_MAX_DAILY_LIMIT > 0
	if member_tier:
		base = AUTHOR_DOWNLOAD_DAILY_LIMIT + AUTHOR_DOWNLOAD_MEMBER_BONUS
		ceiling = AUTHOR_DOWNLOAD_MEMBER_MAX_DAILY_LIMIT
	else:
		base = AUTHOR_DOWNLOAD_DAILY_LIMIT
		ceiling = AUTHOR_DOWNLOAD_MAX_DAILY_LIMIT
	return min(max(0, base), max(0, ceiling))


# ⑨ 会员激活码：按时长分池生成，一码只能用一次（使用时绑定 TG 用户）
#    码字符集去掉了易混字符（0O1I），剩 32 个；默认 5 组 × 4 = 20 字符 ≈ 100 bit 熵
#    定时档位按固定天数折算（1/3/6/12 个月 → 30/91/182/365 天）
ACTIVATION_CODE_PLANS = (1, 3, 6, 12)
ACTIVATION_CODE_GROUPS = 5
ACTIVATION_CODE_GROUP_LEN = 4
#    Bot 侧防撞库：同一用户窗口内最多尝试次数，超限后冷却一段时间
ACTIVATION_MAX_ATTEMPTS = 5
ACTIVATION_ATTEMPT_WINDOW_SECONDS = 60
ACTIVATION_COOLDOWN_SECONDS = 300
#    单次 /codeadd 最多生成数量（一条消息装得下，也避免脚本一次拉太多）
ACTIVATION_MAX_BATCH = 100


def config_errors() -> list[str]:
	"""启动前检查配置，返回问题列表；为空表示可以启动。"""
	errors: list[str] = []
	if not BOT_TOKEN:
		errors.append("BOT_TOKEN 未配置")
	if PIXIV_API not in {"app", "web", "auto"}:
		errors.append("PIXIV_API 只能是 app、web 或 auto")
	elif PIXIV_API == "app" and not PIXIV_TOKENS:
		errors.append("PIXIV_TOKENS 未配置")
	elif PIXIV_API == "web" and not PIXIV_COOKIE:
		errors.append("PIXIV_COOKIE 未配置")
	elif PIXIV_API == "auto" and not PIXIV_TOKENS and not PIXIV_COOKIE:
		errors.append("PIXIV_API=auto 时至少要配置 PIXIV_TOKENS 或 PIXIV_COOKIE")
	
	if SHARE_MODE not in SHARE_MODES:
		errors.append(f"SHARE_MODE 只能是 {' / '.join(SHARE_MODES)}，当前为 {SHARE_MODE!r}")
	required = {"test": ("TEST_CHANNEL",), "prod": ("FURRY_NOVELS", "FURRY_READING", "TRANSIT_CHANNEL")}
	for name in required.get(SHARE_MODE, ()):
		if not globals()[name]:
			errors.append(f"SHARE_MODE={SHARE_MODE} 时必须配置 {name}")
	if SHARE_MODE == "test" and WEBDAV_TEST_ROOT == WEBDAV_ROOT:
		errors.append("SHARE_MODE=test 时 WEBDAV_TEST_ROOT 不能与生产根目录相同")

	# WebDAV 可选；配了就必须是能用的 http(s) 地址
	if WEBDAV_BASEURL:
		parsed = urlsplit(WEBDAV_BASEURL)
		if parsed.scheme not in ("http", "https") or not parsed.netloc:
			errors.append(
				"WEBDAV_BASEURL 必须以 http:// 或 https:// 开头并包含域名")
	return errors
