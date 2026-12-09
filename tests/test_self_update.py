import logging
import os

import pytest
from conftest import git

from modules.git_manager import GitManager


class Restarted(BaseException):
    """Raised instead of os.execv; BaseException so self_update's blanket except can't swallow it."""


@pytest.fixture
def checkout(tmp_path, upstream, monkeypatch):
    """A clone of `upstream` acting as the MoodleUpdater install."""
    path = tmp_path / "updater"
    git("clone", "-q", upstream, str(path))
    monkeypatch.setattr(os, "execv", lambda *a: (_ for _ in ()).throw(Restarted()))
    cfg = tmp_path / "config.ini"
    cfg.write_text("[settings]\n")
    return str(path), str(cfg)


def _update(checkout):
    path, cfg = checkout
    GitManager.self_update(path, cfg, cfg)


def test_no_restart_when_up_to_date(checkout):
    _update(checkout)  # must not raise Restarted


def test_restart_after_new_commit(checkout, upstream):
    with open(os.path.join(upstream, "new.txt"), "w") as f:
        f.write("x")
    git("add", ".", cwd=upstream)
    git("commit", "-q", "-m", "new", cwd=upstream)
    with pytest.raises(Restarted):
        _update(checkout)


def test_up_to_date_detection_does_not_depend_on_locale(checkout, monkeypatch):
    # Under a non-English locale git prints e.g. "Bereits aktuell."; only commits matter.
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    _update(checkout)


def test_local_changes_skip_update(checkout, upstream):
    path, _ = checkout
    with open(os.path.join(path, "version.php"), "a") as f:
        f.write("// local edit\n")
    with open(os.path.join(upstream, "new.txt"), "w") as f:
        f.write("x")
    git("add", ".", cwd=upstream)
    git("commit", "-q", "-m", "new", cwd=upstream)
    _update(checkout)  # skipped, no restart


def test_failing_git_does_not_crash(tmp_path, caplog):
    broken = tmp_path / "broken"
    (broken / ".git").mkdir(parents=True)  # looks like a repo, git disagrees
    caplog.set_level(logging.INFO)
    GitManager.self_update(str(broken), str(tmp_path / "c.ini"), str(tmp_path / "c.ini"))
    assert "Error during self-update" not in caplog.text
    assert "Continuing with the current version." in caplog.text


# --- run as root: git runs as the owner of the checkout ---------------------------------

from modules import git_manager  # noqa: E402


def _owner_entry(path):
    import pwd
    return pwd.getpwuid(os.stat(os.path.join(path, ".git")).st_uid)


@pytest.fixture
def as_root(monkeypatch):
    """Pretend root runs the update and record how git is started, then run it
    without the user switch (a test is not root)."""
    calls = []
    real_run = git_manager.subprocess.run

    def run(cmd, **kwargs):
        calls.append((cmd, dict(kwargs)))
        for key in ("user", "group", "extra_groups"):
            kwargs.pop(key, None)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(git_manager.os, "geteuid", lambda: 0)
    monkeypatch.setattr(git_manager.subprocess, "run", run)
    return calls


def test_git_runs_as_the_owner_of_the_checkout(checkout, upstream, as_root, caplog):
    path, _ = checkout
    owner = _owner_entry(path)
    with open(os.path.join(upstream, "new.txt"), "w") as f:
        f.write("x")
    git("add", ".", cwd=upstream)
    git("commit", "-q", "-m", "new", cwd=upstream)
    caplog.set_level(logging.INFO)
    with pytest.raises(Restarted):
        _update(checkout)
    git_calls = [(cmd, kwargs) for cmd, kwargs in as_root if cmd[:3] == ["git", "-C", path]]
    assert any("pull" in cmd for cmd, _ in git_calls)
    for cmd, kwargs in git_calls:
        assert kwargs["user"] == owner.pw_uid and kwargs["group"] == owner.pw_gid, cmd
        assert kwargs["extra_groups"] == os.getgrouplist(owner.pw_name, owner.pw_gid)
        assert kwargs["env"]["HOME"] == owner.pw_dir and kwargs["env"]["USER"] == owner.pw_name
    pull = next(kwargs for cmd, kwargs in git_calls if "pull" in cmd)
    assert pull["cwd"] == path
    assert f"Running git as {owner.pw_name}, the owner of {path}" in caplog.text


def test_non_interactive_pull_as_owner_keeps_the_prompt_guards(checkout, as_root):
    path, cfg = checkout
    GitManager.self_update(path, cfg, cfg, non_interactive=True)
    (pull,) = [kwargs for cmd, kwargs in as_root if cmd[:3] == ["git", "-C", path] and "pull" in cmd]
    assert pull["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert pull["env"]["HOME"] == _owner_entry(path).pw_dir


def test_root_owned_checkout_runs_git_as_root(checkout, as_root, monkeypatch):
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if str(path).endswith(".git"):
            return os.stat_result((result.st_mode, result.st_ino, result.st_dev, result.st_nlink, 0, 0,
                                   *tuple(result)[6:]))
        return result

    monkeypatch.setattr(git_manager.os, "stat", stat)
    _update(checkout)
    assert all("user" not in kwargs for cmd, kwargs in as_root if cmd[0] == "git")


def test_owner_without_account_skips_the_update(checkout, as_root, monkeypatch, caplog):
    def missing(uid):
        raise KeyError(uid)

    monkeypatch.setattr(git_manager.passwd, "getpwuid", missing)
    caplog.set_level(logging.INFO)
    _update(checkout)
    assert "owned by a user id without an account. Skipping self-update." in caplog.text
    assert not [cmd for cmd, _ in as_root if cmd[0] == "git"]


def test_not_root_runs_git_unchanged(checkout, monkeypatch):
    calls = []
    real_run = git_manager.subprocess.run
    monkeypatch.setattr(git_manager.subprocess, "run", lambda cmd, **kw: calls.append(kw) or real_run(cmd, **kw))
    _update(checkout)
    assert calls and all("user" not in kwargs for kwargs in calls)
