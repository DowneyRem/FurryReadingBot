"""script.sync_data：跨平台同步脚本的提交 / 拉取 / 跳过 / 冲突 / 锁与退出码。

用临时裸仓库当 origin，验证真实 git 行为；不联网。

运行（在项目根目录）:
	.venv\\Scripts\\python.exe -m pytest test/test_sync_data_script.py -q
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

import script.sync_data as mod

ROOT = Path(__file__).resolve().parent.parent

# 子进程：拿到同步锁后写 marker，再持有一段时间（用来测等锁超时）
HOLD_LOCK = """\
import sys, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from script.sync_data import SyncLock

lock = SyncLock(Path(sys.argv[2]))
assert lock.acquire()
with open(sys.argv[3], "w", encoding="utf-8") as handle:
	handle.write("locked")
	handle.flush()
time.sleep(float(sys.argv[4]))
lock.release()
"""


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
	return subprocess.run(
		["git", *args],
		cwd=str(cwd),
		capture_output=True,
		text=True,
		encoding="utf-8",
		errors="replace",
		check=check,
	)


class GitSandbox:
	"""临时 origin（裸仓库）+ seed + data 克隆，模拟服务器 data 仓库。"""

	def __init__(self, tmp_path: Path) -> None:
		self.origin = tmp_path / "origin.git"
		self.seed = tmp_path / "seed"
		self.data = tmp_path / "repo" / "data"
		self._build()

	def _build(self) -> None:
		subprocess.run(
			["git", "init", "-b", "data", str(self.seed)],
			capture_output=True, check=True)
		_git(self.seed, "config", "user.name", "Test")
		_git(self.seed, "config", "user.email", "test@example.com")
		(self.seed / "furry_authors.json").write_text(
			'{"authors":{}}', encoding="utf-8")
		(self.seed / "tags.toml").write_text("schema = 2\n", encoding="utf-8")
		_git(self.seed, "add", ".")
		_git(self.seed, "commit", "-m", "init")
		subprocess.run(
			["git", "init", "--bare", "--initial-branch=data", str(self.origin)],
			capture_output=True, check=True)
		_git(self.seed, "remote", "add", "origin", str(self.origin))
		_git(self.seed, "push", "-u", "origin", "data")
		_git(self.origin, "symbolic-ref", "HEAD", "refs/heads/data")
		self.data.parent.mkdir(parents=True, exist_ok=True)
		subprocess.run(
			["git", "clone", "-b", "data", str(self.origin), str(self.data)],
			capture_output=True, check=True)

	@property
	def lock_path(self) -> Path:
		return self.data / ".git" / "sync.lock"

	def push_remote_change(
		self, content: str, name: str = "furry_authors.json"
	) -> None:
		"""在 seed（代表远端）提交一次 `name` 改动并推送。"""
		(self.seed / name).write_text(content, encoding="utf-8")
		_git(self.seed, "add", ".")
		_git(self.seed, "commit", "-m", "remote change")
		_git(self.seed, "push", "origin", "data")


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitSandbox:
	box = GitSandbox(tmp_path)
	monkeypatch.setattr(mod, "DATA_DIR", box.data)
	return box


def test_nothing_changed_is_skipped(sandbox: GitSandbox, capsys) -> None:
	assert mod.main() == 0
	out = capsys.readouterr().out
	assert "没有发现数据变动，跳过同步。" in out


def test_json_change_is_committed_and_pushed(sandbox: GitSandbox, capsys) -> None:
	(sandbox.data / "furry_authors.json").write_text(
		'{"authors":{"1":{"name":"a"}}}', encoding="utf-8")

	assert mod.main() == 0
	out = capsys.readouterr().out
	assert "检测到本地有新的数据，正在提交..." in out
	assert "数据同步到私有仓库成功！" in out

	# 远端收到提交：消息前缀与提交身份保持旧契约
	latest = _git(
		sandbox.origin, "log", "-1", "--format=%s%n%an", "data"
	).stdout.splitlines()
	assert latest[0].startswith("同步数据：")
	assert latest[1] == "github-actions[bot]"
	assert '"1"' in _git(
		sandbox.origin, "show", "data:furry_authors.json").stdout


def test_wrong_branch_is_refused(sandbox: GitSandbox, capsys) -> None:
	_git(sandbox.data, "checkout", "-b", "other")

	assert mod.main() == 3
	out = capsys.readouterr().out
	assert "不是 data，已放弃同步。" in out


def test_missing_data_dir_is_reported(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
	monkeypatch.setattr(mod, "DATA_DIR", tmp_path / "missing")

	assert mod.main() == 1
	assert "数据目录不存在" in capsys.readouterr().out


def test_lock_timeout_returns_2(
	sandbox: GitSandbox, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
	marker = sandbox.data.parent / "marker.txt"
	child = subprocess.Popen(
		[
			sys.executable, "-c", HOLD_LOCK, str(ROOT),
			str(sandbox.lock_path), str(marker), "1.0",
		],
		cwd=str(ROOT))
	try:
		deadline = time.monotonic() + 15
		while not marker.exists():
			assert time.monotonic() < deadline, "子进程没有拿到同步锁"
			time.sleep(0.02)

		monkeypatch.setattr(mod, "LOCK_TIMEOUT_SECONDS", 0.3)
		assert mod.main() == 2
		assert "等待其他同步任务超时，本次跳过。" in capsys.readouterr().out
		assert child.wait(timeout=15) == 0
	finally:
		if child.poll() is None:
			child.kill()
			child.wait(timeout=10)


def test_pull_conflict_returns_4_and_keeps_local_commit(
	sandbox: GitSandbox, capsys
) -> None:
	# 本地改了同一行，远端也改了同一行 → pull --rebase 冲突
	(sandbox.data / "furry_authors.json").write_text(
		'{"authors":{"1":{"name":"local"}}}', encoding="utf-8")
	sandbox.push_remote_change('{"authors":{"1":{"name":"remote"}}}')

	assert mod.main() == 4
	out = capsys.readouterr().out
	assert "拉取远端数据失败，本次同步已放弃（本地提交仍然保留）。" in out

	# rebase 已 abort：本地提交还在，也没有残留半截 rebase 目录
	head = _git(sandbox.data, "log", "-1", "--format=%s").stdout.strip()
	assert head.startswith("同步数据：")
	assert not (sandbox.data / ".git" / "rebase-merge").exists()
	assert not (sandbox.data / ".git" / "rebase-apply").exists()


def test_push_failure_returns_5(sandbox: GitSandbox, capsys) -> None:
	(sandbox.data / "furry_authors.json").write_text(
		'{"authors":{"2":{"name":"x"}}}', encoding="utf-8")
	_git(
		sandbox.data, "remote", "set-url", "--push", "origin",
		str(sandbox.data.parent / "missing-push.git"))

	assert mod.main() == 5
	assert "推送到私有仓库失败，请检查网络或凭据配置。" in capsys.readouterr().out


def test_remote_update_is_pulled_without_local_changes(
	sandbox: GitSandbox, capsys
) -> None:
	"""本地没有 *.json 变动时也要 pull：远端 tags.toml 会被带回工作区。"""
	sandbox.push_remote_change('schema = 2\n# remote\n', name="tags.toml")

	assert mod.main() == 0
	out = capsys.readouterr().out
	assert "已拉取远端数据更新。" in out
	assert "没有发现数据变动" not in out
	assert (sandbox.data / "tags.toml").read_text(encoding="utf-8") == (
		"schema = 2\n# remote\n")
	# 只拉取，不产生新的提交
	latest = _git(
		sandbox.origin, "log", "-1", "--format=%s", "data").stdout.strip()
	assert latest == "remote change"


def test_local_change_and_remote_change_are_merged_in_order(
	sandbox: GitSandbox, capsys, monkeypatch, tmp_path: Path
) -> None:
	"""先 commit 再 pull --rebase：本地 JSON 与远端 tags.toml 都保留并推送。"""
	# 模拟 CI / 新服务器：去掉全局 git 身份，rebase 重放本地提交仍要能成功。
	# 保留 core.autocrlf（Windows 上克隆出的换行转换依赖它），只去掉 user.* 等配置。
	autocrlf = _git(
		ROOT, "config", "--get", "core.autocrlf", check=False).stdout.strip()
	empty_config = tmp_path / "empty-gitconfig"
	empty_config.write_text(
		f"[core]\n\tautocrlf = {autocrlf}\n" if autocrlf else "",
		encoding="utf-8")
	monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_config))
	monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

	(sandbox.data / "furry_authors.json").write_text(
		'{"authors":{"1":{"name":"local"}}}', encoding="utf-8")
	sandbox.push_remote_change('schema = 2\n# remote\n', name="tags.toml")

	assert mod.main() == 0
	out = capsys.readouterr().out
	assert "检测到本地有新的数据，正在提交..." in out
	assert "数据同步到私有仓库成功！" in out
	assert '"local"' in (sandbox.data / "furry_authors.json").read_text(
		encoding="utf-8")
	assert "remote" in (sandbox.data / "tags.toml").read_text(encoding="utf-8")
	subjects = _git(
		sandbox.origin, "log", "--format=%s", "data").stdout.splitlines()
	assert subjects[0].startswith("同步数据：")
	assert subjects[1] == "remote change"
	status = _git(
		sandbox.data, "status", "--porcelain", "--untracked-files=no").stdout
	assert status.strip() == ""


def test_pull_failure_without_local_changes_returns_4(
	sandbox: GitSandbox, capsys
) -> None:
	_git(
		sandbox.data, "remote", "set-url", "origin",
		str(sandbox.data.parent / "missing-origin.git"))

	assert mod.main() == 4
	out = capsys.readouterr().out
	assert "拉取远端数据失败，本次同步已放弃。" in out
	assert "本地提交仍然保留" not in out


def test_unpushed_local_commit_is_pushed_without_new_changes(
	sandbox: GitSandbox, capsys
) -> None:
	"""本地已有未推送提交：没有新数据时也 pull，然后补推。"""
	(sandbox.data / "furry_authors.json").write_text(
		'{"authors":{"9":{"name":"pending"}}}', encoding="utf-8")
	_git(sandbox.data, "add", "furry_authors.json")
	_git(
		sandbox.data, "-c", "user.name=Test", "-c", "user.email=test@example.com",
		"commit", "-m", "local pending")

	assert mod.main() == 0
	out = capsys.readouterr().out
	assert "没有新的数据变动，但本地有未推送的提交，继续推送。" in out
	assert "数据同步到私有仓库成功！" in out
	latest = _git(
		sandbox.origin, "log", "-1", "--format=%s", "data").stdout.strip()
	assert latest == "local pending"
