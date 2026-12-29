"""The news scorer runs as root, so it must never run, or read, what the Godspeed folder's own account can write.

The folder belongs to Godspeed's assistant (an unprivileged account). Whoever can write there can change the helper,
so root starts it as that account. The unit tests run anywhere; the last two need root, an account and node, and run
in a throwaway container (they are skipped otherwise)."""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from godspeed_crypto_bot import cli, config, godspeed, news, news_score, records, uninstall
from godspeed_crypto_bot.names import NAME

posix = pytest.mark.skipif(not hasattr(os, "geteuid") or sys.platform == "win32", reason="needs a POSIX system")
ACCOUNT = SimpleNamespace(pw_name="ai", pw_dir="/home/ai", pw_gid=1001)


def fake_which(*present):
    return lambda name, path=None: f"/usr/sbin/{name}" if name in present else None


def command(tmp_path, owner, euid=0, getpwuid=None, present=("runuser", "setpriv")):
    folder = tmp_path / "godspeed"
    folder.mkdir(exist_ok=True)
    return news_score.helper_command(folder / ".godspeed" / "model.mjs", folder, euid=euid,
                                     getpwuid=getpwuid or (lambda uid: ACCOUNT), which=fake_which(*present),
                                     stat_of=lambda _p: SimpleNamespace(st_uid=owner)), folder


@posix
def test_root_starts_the_helper_as_the_folders_owner_in_a_clean_environment(tmp_path):
    (argv, env, cwd), folder = command(tmp_path, 1001)
    helper = str(folder / ".godspeed" / "model.mjs")
    assert argv == ["/usr/sbin/runuser", "-u", "ai", "--", "env", "-i", "HOME=/home/ai", "USER=ai", "LOGNAME=ai",
                    "PATH=/home/ai/.local/bin:/usr/local/bin:/usr/bin:/bin", "node", helper, "--workspace",
                    os.path.realpath(folder)]
    assert env is None and cwd == os.path.realpath(folder)  # the bot's own folder is closed to that account


@posix
def test_setpriv_is_the_fallback_and_says_so_when_nothing_is_there(tmp_path):
    (argv, _env, _cwd), _folder = command(tmp_path, 1001, present=("setpriv",))
    assert argv[:6] == ["/usr/sbin/setpriv", "--reuid=1001", "--regid=1001", "--init-groups", "--", "env"]
    with pytest.raises(news_score.HelperRefused, match="Neither runuser nor setpriv"):
        command(tmp_path, 1001, present=())


@posix
def test_an_owner_without_an_account_is_refused_in_one_sentence(tmp_path):
    def nobody(_uid):
        raise KeyError("no such user")

    with pytest.raises(news_score.HelperRefused, match="user number 1001, who has no account"):
        command(tmp_path, 1001, getpwuid=nobody)


@posix
def test_a_folder_of_root_and_a_run_that_is_not_root_start_node_as_before(tmp_path):
    (argv, env, cwd), folder = command(tmp_path, 0)
    assert argv[0] == "node" and env is None and cwd is None
    (argv, _env, cwd), _folder = command(tmp_path, 1001, euid=1000)
    assert argv[0] == "node" and cwd is None


@posix
def test_the_owner_is_read_from_the_folder_after_links_are_resolved(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    seen = []
    news_score.helper_command(link / ".godspeed" / "model.mjs", link, euid=0, which=fake_which("runuser"),
                              getpwuid=lambda uid: seen.append(uid) or ACCOUNT)
    assert seen == [os.stat(real).st_uid] or os.stat(real).st_uid == 0


def test_a_refusal_scores_nothing_and_the_command_says_why(tmp_path, monkeypatch):
    store = records.Store(tmp_path / "bot.sqlite", "paper", "mainnet")
    news.archive(store, [news._event("sec", "one", "https://example.test/one", "T", "B", 1, 2)])
    cfg = config.Config(state_dir=str(tmp_path), godspeed_dir=str(tmp_path / "godspeed")).validate()
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(cli.news, "collect", lambda _store: {"sources": 1})

    def refuse(*_args, **_kwargs):
        raise news_score.HelperRefused("The Godspeed folder belongs to a user who has no account.")

    monkeypatch.setattr(news_score, "helper_command", refuse)
    rec = {}
    args = SimpleNamespace(command="ai-news", action="collect-score")
    assert cli._dispatch(args, cfg, store, None, rec) == 1
    assert "error" in rec["outcome"]
    assert store.db.execute("SELECT COUNT(*) FROM news_scores").fetchone()[0] == 0  # a later run can still score it


@posix
def test_root_hashes_only_a_plain_file_never_a_link_a_pipe_or_a_huge_file(tmp_path):
    god = tmp_path / "god"
    (god / ".godspeed").mkdir(parents=True)
    helper = god / ".godspeed" / "model.mjs"
    helper.write_text("x")
    assert news_score._helper_hash(helper, god) == news_score._sha("x")
    secret = tmp_path / "secret"
    secret.write_text("root only")
    helper.unlink()
    helper.symlink_to(secret)
    assert news_score._helper_hash(helper, god) is None  # a link to any file
    helper.unlink()
    os.mkfifo(helper)
    assert news_score._helper_hash(helper, god) is None  # a pipe does not make root wait
    helper.unlink()
    helper.write_bytes(b"x" * (news_score.MAX_HELPER_BYTES + 1))
    assert news_score._helper_hash(helper, god) is None
    helper.unlink()
    (god / ".godspeed").rename(tmp_path / "moved")
    (god / ".godspeed").symlink_to(tmp_path / "moved")  # the folder below the Godspeed folder is a link
    (tmp_path / "moved" / "model.mjs").write_text("x")
    assert news_score._helper_hash(helper, god) is None


@posix
def test_the_recipe_is_removed_without_following_a_link_in_the_godspeed_folder(tmp_path):
    god = tmp_path / "godspeed"
    (god / "skills" / "crypto-bot").mkdir(parents=True)
    (god / "skills" / "crypto-bot" / f".installed-by-{NAME}").write_text("v")
    (god / "skills" / "crypto-bot" / "SKILL.md").write_text("recipe")
    outside = tmp_path / "outside" / "crypto-bot"
    outside.mkdir(parents=True)
    (outside / f".installed-by-{NAME}").write_text("v")
    (outside / "keep").write_text("keep")
    (god / ".claude").mkdir()
    (god / ".claude" / "skills").symlink_to(outside.parent)  # a link planted to lead root elsewhere
    cfg = config.Config(godspeed_dir=str(god)).validate()
    uninstall.remove_recipe(cfg, godspeed.find(str(god)))
    assert not (god / "skills" / "crypto-bot").exists()
    assert (outside / "keep").read_text() == "keep"


# ---- with real accounts: root only, in a throwaway container

root_only = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() != 0 or not shutil.which("node") or not shutil.which("runuser")
    or not shutil.which("useradd"), reason="needs root, node, runuser and useradd (a throwaway container)")


def make_account(name="scorerowner"):
    if subprocess.run(["id", name], capture_output=True).returncode != 0:
        subprocess.run(["useradd", "--create-home", "--shell", "/usr/sbin/nologin", name], check=True)
    return name


def event(tmp_path):
    store = records.Store(tmp_path / "bot.sqlite", "paper", "mainnet")
    news.archive(store, [news._event("sec", "one", "https://example.test/one", "Approved", "Body", 1, 2)])
    return store.db.execute("SELECT * FROM news_events").fetchone()


@root_only
def test_a_root_run_starts_the_real_helper_as_the_owner_never_as_root(tmp_path):
    name = make_account()
    god = Path("/home") / name / "godspeed"
    (god / ".godspeed").mkdir(parents=True, exist_ok=True)
    shutil.chown(god.parent / "godspeed", name, name)
    shutil.chown(god / ".godspeed", name, name)
    helper = god / ".godspeed" / "model.mjs"
    helper.write_text(
        "let s='';for await(const c of process.stdin)s+=c;"
        "console.log(JSON.stringify({text:JSON.stringify({uid:process.getuid(),home:process.env.HOME,"
        "user:process.env.USER,cwd:process.cwd(),path:process.env.PATH,leak:process.env.GODSPEED_LEAK||null}),"
        "provider:'p',model:'m'}));", encoding="utf-8")
    shutil.chown(helper, name, name)
    cwd = tmp_path / "bot-state"  # like the bot's own state folder: closed to every other account
    cwd.mkdir(mode=0o700)
    os.environ["GODSPEED_LEAK"] = "root-secret"
    old = os.getcwd()
    os.chdir(cwd)
    try:
        raw, route = news_score.run_helper(helper, god, event(tmp_path))
    finally:
        os.chdir(old)
        del os.environ["GODSPEED_LEAK"]
    seen = json.loads(raw)
    assert seen["uid"] != 0 and seen["home"] == f"/home/{name}" and seen["user"] == name
    assert seen["cwd"] == os.path.realpath(god) and seen["leak"] is None
    assert seen["path"].startswith(f"/home/{name}/.local/bin:/usr/local/bin")
    assert route == "p/m"


@root_only
def test_a_timeout_kills_the_helper_and_what_it_started(tmp_path, monkeypatch):
    name = make_account()
    god = Path("/home") / name / "godspeed"
    (god / ".godspeed").mkdir(parents=True, exist_ok=True)
    helper = god / ".godspeed" / "model.mjs"
    marker = god / "child.pid"
    helper.write_text(
        "import {spawn} from 'node:child_process';import fs from 'node:fs';"
        f"const c=spawn('sleep',['300'],{{stdio:'ignore'}});fs.writeFileSync('{marker}',String(c.pid));"
        "setTimeout(()=>{},300000);", encoding="utf-8")
    for p in (god, god.parent / "godspeed" / ".godspeed", helper):
        shutil.chown(p, name, name)
    monkeypatch.setattr(news_score, "MODEL_TIMEOUT_SECONDS", 3)
    with pytest.raises(subprocess.TimeoutExpired):
        news_score.run_helper(helper, god, event(tmp_path))
    pid = int(marker.read_text())
    time.sleep(0.5)
    assert not Path(f"/proc/{pid}").exists() or Path(f"/proc/{pid}/stat").read_text().split()[2] == "Z"
