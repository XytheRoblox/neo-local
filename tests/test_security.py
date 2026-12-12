from __future__ import annotations

import asyncio
import subprocess
import uuid

import pytest

from neo.metrics.fixtures import git_seed
from neo.sandbox import docker_runner
from neo.sandbox.process import ProcessLimit, capture
from neo.sandbox.worktree import GitError, Repository


def test_snapshot_rejects_symlink(tmp_path):
    path = tmp_path / "repo"
    git_seed(path, {"app.py": "pass\n"})
    (path / "external").symlink_to("/etc/passwd")
    repo = Repository(path)
    repo.git("add", "external")
    repo.git("commit", "-m", "Add fixture symlink")
    with pytest.raises(GitError, match="symlink"):
        repo.catalog(repo.head())


@pytest.mark.docker
def test_docker_limits_and_cleanup(tmp_path, config, docker_image):
    (tmp_path / "source.py").write_text("unchanged\n")

    async def run() -> None:
        secure = await docker_runner.run(
            tmp_path,
            [
                "python",
                "-I",
                "-c",
                (
                    "import errno, os, socket; assert os.getuid() == 65534, os.getuid(); "
                    "assert not os.path.exists('/var/run/docker.sock'), 'docker socket'; "
                    "assert not os.path.exists('/workspace/.git'), 'git metadata'; "
                    "assert not os.access('/workspace/source.py', os.W_OK), 'workspace appears writable'; "
                    "assert 'OPENAI_API_KEY' not in os.environ, 'host key present'; "
                    "open('/tmp/scratch', 'w').close(); "
                    "s=socket.socket(); s.settimeout(0.5); "
                    "assert s.connect_ex(('192.0.2.1', 9)) == errno.ENETUNREACH"
                ),
            ],
            config.sandbox,
            10,
            image=docker_image,
        )
        assert secure.code == 0, secure.output
        name = docker_runner.container_name("security-" + uuid.uuid4().hex)
        with pytest.raises(TimeoutError):
            await docker_runner.run(
                tmp_path,
                ["python", "-c", "import time; time.sleep(30)"],
                config.sandbox,
                1,
                image=docker_image,
                name=name,
            )
        result = await capture(["docker", "inspect", name], 10, 5000)
        assert result.code != 0
        with pytest.raises(ProcessLimit):
            await docker_runner.run(
                tmp_path,
                ["python", "-c", "print('x' * 250000)"],
                config.sandbox,
                10,
                image=docker_image,
                name=name,
            )
        result = await capture(["docker", "inspect", name], 10, 5000)
        assert result.code != 0

    asyncio.run(run())


def test_process_timeout_and_output_cap():
    async def run() -> None:
        with pytest.raises(TimeoutError):
            await capture(["/bin/sleep", "30"], 0.1, 10000)
        with pytest.raises(ProcessLimit):
            await capture(["/usr/bin/yes", "x"], 1, 1024)

    asyncio.run(run())


def test_tracked_security_inputs_used_from_commit(tmp_path):
    repo_path = tmp_path / "repo"
    git_seed(repo_path, {"app.py": "original\n", "test_app.py": "trusted\n"})
    (repo_path / "test_app.py").write_text("modified working copy\n")
    repo = Repository(repo_path)
    with repo.isolated(tmp_path / "worktrees" / "actor", repo.head()) as source:
        assert (source / "test_app.py").read_text() == "trusted\n"
        assert not (source / ".git").exists()
    assert not repo.clean()
    assert subprocess.check_output(["git", "-C", str(repo_path), "status", "--porcelain"])
