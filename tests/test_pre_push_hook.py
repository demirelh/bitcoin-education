"""The pre-push hook: code needs 'QA-Review: freigegeben', docs do not."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / ".githooks" / "pre-push"
RUN_SH = ROOT / "run.sh"
ZERO = "0" * 40
ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, env=ENV, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], env=ENV, check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], env=ENV, check=True)
    _git(work, "remote", "add", "origin", str(remote))
    (work / "btcedu").mkdir()
    (work / "btcedu" / "x.py").write_text("x = 1\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "base", "--trailer", "QA-Review: freigegeben")
    _git(work, "push", "-q", "--no-verify", "origin", "main")
    return work


def _commit(repo: Path, path: str, text: str, *trailer: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    _git(repo, "add", "-A")
    extra = ["--trailer", trailer[0]] if trailer else []
    _git(repo, "commit", "-q", "-m", f"change {path}", *extra)
    return _git(repo, "rev-parse", "HEAD")


def _push(repo: Path, local_sha: str, remote_sha: str | None = None) -> subprocess.CompletedProcess:
    remote_sha = remote_sha or _git(repo, "rev-parse", "origin/main")
    return subprocess.run(
        [str(HOOK), "origin", "url"],
        cwd=repo,
        env=ENV,
        input=f"refs/heads/main {local_sha} refs/heads/main {remote_sha}\n",
        capture_output=True,
        text=True,
    )


def test_code_without_approval_is_refused(repo):
    head = _commit(repo, "btcedu/x.py", "x = 2\n")
    result = _push(repo, head)
    assert result.returncode == 1
    assert "change btcedu/x.py" in result.stderr


def test_approved_code_may_be_pushed(repo):
    head = _commit(repo, "btcedu/x.py", "x = 2\n", "QA-Review: freigegeben")
    assert _push(repo, head).returncode == 0


def test_a_rejected_review_is_not_an_approval(repo):
    head = _commit(repo, "btcedu/x.py", "x = 2\n", "QA-Review: abgelehnt")
    assert _push(repo, head).returncode == 1


def test_documentation_needs_no_review(repo):
    head = _commit(repo, "docs/ROADMAP.md", "# Plan\n")
    assert _push(repo, head).returncode == 0


def test_every_commit_of_the_push_is_checked(repo):
    _commit(repo, "btcedu/x.py", "x = 2\n")
    head = _commit(repo, "btcedu/x.py", "x = 3\n", "QA-Review: freigegeben")
    result = _push(repo, head)
    assert result.returncode == 1
    assert result.stderr.count("change btcedu/x.py") == 1


def test_moving_code_into_docs_is_not_documentation(repo):
    (repo / "docs").mkdir()
    _git(repo, "mv", "btcedu/x.py", "docs/x.py")
    _git(repo, "commit", "-q", "-m", "move")
    assert _push(repo, _git(repo, "rev-parse", "HEAD")).returncode == 1


def test_a_symlink_below_docs_is_not_documentation(repo):
    (repo / "docs").mkdir()
    (repo / "docs" / "link").symlink_to("../btcedu/x.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "link")
    assert _push(repo, _git(repo, "rev-parse", "HEAD")).returncode == 1


def test_documentation_with_a_non_ascii_name_needs_no_review(repo):
    head = _commit(repo, "docs/Übersicht ä.md", "# Ü\n")
    assert _push(repo, head).returncode == 0


def test_an_unknown_remote_state_asks_for_a_fetch(repo):
    head = _commit(repo, "docs/a.md", "a\n")
    result = _push(repo, head, "1" * 40)
    assert result.returncode == 1
    assert "git fetch" in result.stderr


def test_a_new_branch_is_checked_only_for_its_own_commits(repo):
    _git(repo, "checkout", "-q", "-b", "feature")
    head = _commit(repo, "docs/a.md", "a\n")
    assert _push(repo, head, ZERO).returncode == 0


def test_deleting_a_branch_is_allowed(repo):
    result = subprocess.run(
        [str(HOOK), "origin", "url"],
        cwd=repo,
        env=ENV,
        input=f"(delete) {ZERO} refs/heads/old {_git(repo, 'rev-parse', 'HEAD')}\n",
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0


def test_git_runs_the_hook_on_a_real_push(repo):
    (repo / ".git" / "hooks" / "pre-push").symlink_to(HOOK)
    _commit(repo, "btcedu/x.py", "x = 2\n")
    refused = subprocess.run(
        ["git", "push", "-q", "origin", "main"], cwd=repo, env=ENV, capture_output=True, text=True
    )
    assert refused.returncode != 0
    _git(repo, "commit", "-q", "--amend", "--no-edit", "--trailer", "QA-Review: freigegeben")
    _git(repo, "push", "-q", "origin", "main")


def _install(repo: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", f"source {RUN_SH}; cd {repo} && install_git_hooks"],
        capture_output=True,
        text=True,
    )


def test_run_sh_links_the_hook_once(repo):
    assert _install(repo).returncode == 0
    assert _install(repo).returncode == 0
    link = repo / ".git" / "hooks" / "pre-push"
    assert os.readlink(link) == "../../.githooks/pre-push"


def test_run_sh_leaves_a_hand_made_hook_alone(repo):
    hook = repo / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\nexit 0\n")
    result = _install(repo)
    assert result.returncode == 0
    assert hook.read_text() == "#!/bin/sh\nexit 0\n"
    assert "left in place" in result.stderr + result.stdout
