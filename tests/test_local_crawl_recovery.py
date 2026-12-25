"""tools/local_crawl.ps1 after a run that was cut off (shutdown, killed, time limit): it leaves its marker
(logs/local-crawl.running) and/or the crawler's data/.crawl.lock, and uncommitted data.
Runs the real script in a throw-away repo with a fake crawler; nothing touches this repo or the network."""
import json
import os
import shutil
import subprocess
import sys
import sysconfig
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="local_crawl.ps1 runs on Windows only")
ROOT = Path(__file__).resolve().parent.parent
DEAD_PID = 999999996
FAKE_CRAWLER = '''
import json, pathlib, sys
if "--index-only" in sys.argv:
    p = pathlib.Path("docs/data"); p.mkdir(parents=True, exist_ok=True)
    (p / "index.json").write_text(json.dumps({"sources": [{"slug": "a", "active": 1}]}))
else:
    assert not pathlib.Path("data/.crawl.lock").exists(), "the dead lock is still there"
    for s in [sys.argv[i + 1] for i, x in enumerate(sys.argv) if x == "--source"]:
        d = pathlib.Path("data") / s; d.mkdir(parents=True, exist_ok=True)
        (d / "_status.json").write_text(json.dumps({"ok": True, "listed": 1, "new": 1, "details_fetched": 0,
                                                    "errors": [], "finished": "2026-12-22T00:00:00Z"}))
'''


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def shard(path, value):
    pq.write_table(pa.table({"id": [value]}), path)


def make_template(tmp_path):
    r = tmp_path / "work"
    (r / "tools").mkdir(parents=True)
    (r / "crawler").mkdir()
    shutil.copy(ROOT / "tools" / "local_crawl.ps1", r / "tools")
    (r / "crawler" / "__init__.py").write_text("")
    (r / "crawler" / "run.py").write_text(FAKE_CRAWLER)
    (r / "sources.yaml").write_text("sources:\n  - slug: a\n  - slug: b\n")
    (r / ".gitignore").write_text(".venv/\nlogs/\n__pycache__/\ndata/.crawl.lock\n")
    for s in "ab":
        (r / "data" / s).mkdir(parents=True)
        (r / "data" / s / "_status.json").write_text(json.dumps({"ok": True, "finished": "2026-12-01T00:00:00Z"}))
        shard(r / "data" / s / "org.parquet", "published")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(r / ".venv")], check=True)
    (r / ".venv" / "Lib" / "site-packages" / "deps.pth").write_text(sysconfig.get_paths()["purelib"])
    git(tmp_path, "init", "-q", "--bare", "-b", "master", "origin.git")
    git(r, "init", "-q", "-b", "master")
    for k, v in {"user.name": "t", "user.email": "t@example.invalid", "core.autocrlf": "false",
                 "commit.gpgsign": "false"}.items():
        git(r, "config", k, v)
    git(r, "remote", "add", "origin", str(tmp_path / "origin.git"))
    git(r, "add", ".")
    git(r, "commit", "-q", "-m", "start")
    git(r, "push", "-q", "-u", "origin", "master")


def lock(repo, pid, started=None):
    started = started or datetime.now(timezone.utc)
    (repo / "data" / ".crawl.lock").write_text(json.dumps({"pid": pid, "started": started.strftime("%Y-%m-%dT%H:%M:%SZ")}))


def mark(repo, pid):
    (repo / "logs").mkdir(exist_ok=True)
    (repo / "logs" / "local-crawl.running").write_text(
        json.dumps({"pid": pid, "started": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}))


def crawl(repo):
    p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "tools\\local_crawl.ps1",
                        "-Slugs", "a"], cwd=repo, capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout + p.stderr


def published(repo, slug, name="org.parquet"):
    git(repo, "fetch", "-q")
    assert git(repo, "rev-parse", "HEAD") == git(repo, "rev-parse", "origin/master")
    assert git(repo, "status", "--porcelain") == ""
    return pq.read_table(repo / "data" / slug / name)["id"].to_pylist()


# Each scenario prepares its own copy of the repo and runs the script. A run starts a dozen processes (10-15 s on Windows),
# so all scenarios run once, four at a time, and the tests below look at the results.
def dead_lock_with_data(repo):
    lock(repo, DEAD_PID)
    shard(repo / "data" / "b" / "org.parquet", "saved")
    shard(repo / "data" / "b" / "new.parquet", "saved too")
    return crawl(repo)


def unreadable_lock(repo):
    (repo / "data" / ".crawl.lock").write_bytes(b"\0" * 40)
    return crawl(repo)


def reused_number(repo):
    lock(repo, os.getpid(), datetime.now(timezone.utc) - timedelta(days=30))       # Python, but started after the lock
    return crawl(repo)


def running(repo):
    lock(repo, os.getpid())
    shard(repo / "data" / "b" / "org.parquet", "being written")
    return crawl(repo)


def other_edits(repo):
    lock(repo, DEAD_PID)
    shard(repo / "data" / "b" / "org.parquet", "saved")
    (repo / "sources.yaml").write_text("sources:\n  - slug: a\n  - slug: b\n# my edit\n")
    return crawl(repo)


def no_lock(repo):
    shard(repo / "data" / "b" / "org.parquet", "by hand")
    return crawl(repo)


def damaged(repo):
    lock(repo, DEAD_PID)
    (repo / "data" / "b" / "org.parquet").write_bytes(b"\0" * 100)
    return crawl(repo)


def offline(repo):
    lock(repo, DEAD_PID)
    shard(repo / "data" / "b" / "org.parquet", "saved")
    url = git(repo, "remote", "get-url", "origin")
    git(repo, "remote", "set-url", "origin", url + "-gone")
    first = crawl(repo)
    git(repo, "remote", "set-url", "origin", url)
    return first, crawl(repo)


def cut_off_after_the_crawl(repo):
    """24-12-2026: the crawler had finished (no lock left) and the index was rebuilt, but nothing was committed."""
    mark(repo, DEAD_PID)
    shard(repo / "data" / "b" / "org.parquet", "saved")
    (repo / "docs" / "data").mkdir(parents=True)
    (repo / "docs" / "data" / "left.json").write_text("{}")
    return crawl(repo)


def publishing(repo):
    p = subprocess.Popen(["powershell", "-NoProfile", "-Command", "Start-Sleep 100"])
    try:
        mark(repo, p.pid)
        shard(repo / "data" / "b" / "org.parquet", "about to be committed")
        return crawl(repo)
    finally:
        p.kill()


SCENARIOS = (offline, cut_off_after_the_crawl, publishing, dead_lock_with_data, unreadable_lock, reused_number, damaged, running, other_edits, no_lock)


@pytest.fixture(scope="module")
def results(tmp_path_factory):
    base = tmp_path_factory.mktemp("recovery")
    (base / "template").mkdir()
    make_template(base / "template")

    def run(scenario):
        home = base / scenario.__name__
        shutil.copytree(base / "template", home)
        git(home / "work", "remote", "set-url", "origin", str(home / "origin.git"))
        return home / "work", scenario(home / "work")

    with ThreadPoolExecutor(4) as pool:
        return dict(zip((s.__name__ for s in SCENARIOS), pool.map(run, SCENARIOS)))


def test_a_dead_lock_is_cleared_and_the_saved_data_is_published(results):
    repo, (rc, out) = results["dead_lock_with_data"]
    assert rc == 0 and "DONE: pushed" in out, out
    assert published(repo, "b") == ["saved"] and published(repo, "b", "new.parquet") == ["saved too"]
    assert not (repo / "data" / ".crawl.lock").exists()
    assert not (repo / "logs" / "local-crawl.running").exists()


def test_a_run_cut_off_between_crawling_and_publishing_is_carried_over(results):
    repo, (rc, out) = results["cut_off_after_the_crawl"]
    assert rc == 0 and "DONE: pushed" in out, out
    assert published(repo, "b") == ["saved"]
    assert not (repo / "logs" / "local-crawl.running").exists()


def test_a_run_that_is_still_publishing_is_left_alone(results):
    repo, (rc, out) = results["publishing"]
    assert rc == 1 and "another local_crawl.ps1 is running here" in out, out
    assert pq.read_table(repo / "data" / "b" / "org.parquet")["id"].to_pylist() == ["about to be committed"]


def test_an_unreadable_lock_does_not_stop_the_run(results):
    _, (rc, out) = results["unreadable_lock"]
    assert rc == 0 and "DONE: pushed" in out, out


def test_a_reused_process_number_is_not_taken_for_the_crawl(results):
    _, (rc, out) = results["reused_number"]
    assert rc == 0, out


def test_a_running_crawl_is_left_alone(results):
    repo, (rc, out) = results["running"]
    assert rc == 1 and "a crawl is running here" in out, out
    assert (repo / "data" / ".crawl.lock").exists()
    assert pq.read_table(repo / "data" / "b" / "org.parquet")["id"].to_pylist() == ["being written"]


def test_other_edits_are_never_discarded(results):
    repo, (rc, out) = results["other_edits"]
    assert rc == 1 and "working tree is not clean" in out, out
    assert "# my edit" in (repo / "sources.yaml").read_text()
    assert (repo / "data" / ".crawl.lock").exists()


def test_data_changes_without_a_dead_lock_still_stop_the_run(results):
    _, (rc, out) = results["no_lock"]
    assert rc == 1 and "working tree is not clean" in out, out


def test_a_damaged_file_falls_back_to_the_published_data(results):
    repo, (rc, out) = results["damaged"]
    assert rc == 0 and "unreadable files" in out, out
    assert published(repo, "b") == ["published"]


def test_offline_keeps_the_lock_and_the_data_for_the_retry(results):
    repo, ((rc1, out1), (rc2, out2)) = results["offline"]
    assert rc1 == 1 and "git fetch failed" in out1, out1
    assert rc2 == 0, out2
    assert published(repo, "b") == ["saved"]
