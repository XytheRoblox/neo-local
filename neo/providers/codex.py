"""Codex structured-response mode with a restricted macOS process profile."""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from neo.config import ProviderConfig
from neo.providers.base import ProviderError, Request, Response
from neo.sandbox.process import ProcessLimit, capture
from neo.schemas import Usage

BUNDLED_ROOT = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli")
BUNDLED = BUNDLED_ROOT / "CodexCLI.app/Contents/MacOS/codex"


def isolated_auth() -> dict:
    key = os.environ.get("NEO_CODEX_API_KEY")
    if key:
        return {"auth_mode": "apikey", "OPENAI_API_KEY": key}
    source = os.environ.get("NEO_CODEX_AUTH_FILE")
    if not source:
        raise ProviderError("set NEO_CODEX_API_KEY or NEO_CODEX_AUTH_FILE for Codex")
    try:
        fd = os.open(Path(source).expanduser(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or metadata.st_mode & 0o077
                or metadata.st_size > 64_000
            ):
                raise ValueError("insecure auth file")
            tokens = json.loads(stream.read(64_001))["tokens"]
            session = {field: tokens[field] for field in ("access_token", "id_token", "account_id")}
            if any(not isinstance(value, str) or not value for value in session.values()):
                raise ValueError("incomplete session")
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise ProviderError("Codex sign-in file must contain a private ChatGPT session") from error
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {**session, "refresh_token": ""},
        "last_refresh": datetime.now(UTC).isoformat(),
    }


async def inspect() -> Path:
    configured = os.environ.get("NEO_CODEX_BIN")
    candidates = [configured] if configured else [shutil.which("codex"), str(BUNDLED)]
    for path in candidates:
        if not path or not Path(path).is_file():
            continue
        result = await capture([path, "exec", "--help"], 5, 64_000)
        flags = ("--sandbox", "--ignore-user-config", "--ephemeral", "--ignore-rules", "--json")
        if result.code == 0 and all(flag in result.output for flag in flags):
            return Path(path).resolve()
    raise ProviderError("no compatible Codex executable found")


class CodexProvider:
    def __init__(self, config: ProviderConfig):
        self.config = config

    async def complete(self, request: Request) -> Response:
        sandbox = Path("/usr/bin/sandbox-exec")
        if sys.platform != "darwin" or not sandbox.is_file():
            raise ProviderError("Codex restricted process isolation is unavailable")
        credential = isolated_auth()
        executable = await inspect()
        features = await capture([str(executable), "features", "list"], 5, 128_000)
        if features.code != 0 or not any(
            line.split()[:1] == ["shell_tool"] for line in features.output.splitlines()
        ):
            raise ProviderError("Codex executable cannot disable the shell tool")
        with tempfile.TemporaryDirectory(prefix="neo-codex-") as path:
            home = Path(path).resolve()
            scratch = home / "tmp"
            scratch.mkdir(mode=0o700)
            auth = home / "auth.json"
            fd = os.open(auth, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as file:
                json.dump(credential, file)
            model = (
                self.config.planning_model
                if request.phase == "planning"
                else self.config.coding_model
            ) or self.config.model
            resource_root = executable.parent
            if executable.is_relative_to(BUNDLED_ROOT):
                resource_root = BUNDLED_ROOT
            # Keep Codex in an empty home. The OS profile denies reads of arbitrary user data.
            profile = "\n".join(
                [
                    "(version 1)",
                    "(deny default)",
                    "(allow process*)",
                    "(allow sysctl-read)",
                    "(allow network-outbound)",
                    "(allow mach-lookup)",
                    "(allow file-read-metadata)",
                    (
                        "(allow user-preference-read (preference-domain "
                        '"kcfpreferencesanyapplication" "com.openai.codex"))'
                    ),
                    (
                        "(allow ipc-posix-shm-read-data (ipc-posix-name "
                        '"apple.shm.notification_center" "apple.cfprefs.daemonv1" '
                        f'"apple.cfprefs.{os.getuid()}v1"))'
                    ),
                    (
                        '(allow file-read* (literal "/") (subpath "/System") (subpath "/usr/lib")'
                        ' (subpath "/private/etc") (subpath "/private/var/db/timezone")'
                        ' (literal "/dev/null") (literal "/dev/urandom")'
                        f" (subpath {json.dumps(str(resource_root))})"
                        f" (subpath {json.dumps(str(home))}))"
                    ),
                    f'(allow file-write* (subpath {json.dumps(str(home))}) (literal "/dev/null"))',
                ]
            )
            argv = [
                str(sandbox),
                "-p",
                profile,
                str(executable),
                "-a",
                "never",
                "exec",
                "--sandbox",
                "read-only",
                "--skip-git-repo-check",
                "--ephemeral",
                "--ignore-user-config",
                "--ignore-rules",
                "--disable",
                "shell_tool",
                "-c",
                'web_search="disabled"',
                "--json",
                "--color",
                "never",
            ]
            if model != "auto":
                argv.extend(["--model", model])
            argv.append("-")
            env = {
                "HOME": str(home),
                "CODEX_HOME": str(home),
                "TMPDIR": str(scratch),
                "PATH": "/usr/bin:/bin",
                "LANG": "en_US.UTF-8",
            }
            try:
                result = await capture(
                    argv,
                    self.config.timeout,
                    512_000,
                    cwd=home,
                    env=env,
                    stdin=request.prompt.encode(),
                    split_stderr=True,
                )
            except ProcessLimit as error:
                raise ProviderError("Codex event stream exceeded its byte limit") from error
            if result.code:
                raise ProviderError("restricted Codex execution failed")
        message: str | None = None
        usage: Usage | None = None
        for line in result.output.splitlines():
            try:
                event = json.loads(line)
                if event.get("type") == "item.completed":
                    item = event["item"]
                    if item.get("type") == "agent_message":
                        message = item["text"]
                if event.get("type") == "turn.completed":
                    counts = event["usage"]
                    usage = Usage(
                        input=counts["input_tokens"],
                        output=counts["output_tokens"],
                        cached=counts.get("cached_input_tokens", 0),
                        estimated=False,
                    )
            except (ValueError, TypeError, AttributeError, KeyError) as error:
                raise ProviderError("Codex returned an invalid event") from error
        if not isinstance(message, str):
            raise ProviderError("Codex returned no final message")
        return Response(message, usage)
