from __future__ import annotations

import asyncio
import json
import os
import subprocess
from collections.abc import Callable

from ..config import LlmConfig
from ..paths import ProjectPaths
from .base import LlmError
from .claude_sdk import ClaudeSdkProvider, resolve_cli_path, scrub_environment
from .codex_cli import resolve_cli, subscription_env


def _claude_subscription(status: subprocess.CompletedProcess[str]) -> bool:
    try:
        account = json.loads(status.stdout)
    except ValueError:
        return False
    return status.returncode == 0 and account.get("loggedIn") is True and account.get("authMethod") == "claude.ai"


def _codex_subscription(status: subprocess.CompletedProcess[str]) -> bool:
    return status.returncode == 0 and "logged in using chatgpt" in (status.stdout + status.stderr).lower()


def _signed_in(cli: str, status_args: list[str], env: dict[str, str],
               check: Callable[[subprocess.CompletedProcess[str]], bool]) -> bool:
    return check(subprocess.run([cli, *status_args], env=env, capture_output=True, text=True, timeout=15))


def _verify_claude(config: LlmConfig, paths: ProjectPaths) -> None:
    settings = config.claude_sdk.model_copy(update={"timeout_seconds": 75})
    provider = ClaudeSdkProvider(settings, paths.llm_cwd)
    try:
        asyncio.run(provider.complete_json('Return exactly {"ok":true}.', "Check subscription access.",
                                           config.stage_models.scoring))
    except LlmError as exc:
        message = str(exc).lower()
        if "oauth_org_not_allowed" in message or "disabled claude subscription access" in message:
            raise LlmError("Claude Code subscription access is disabled for this organization. "
                           "Ask its admin to enable access or sign in to another Claude subscription.",
                           "auth", False) from exc
        if exc.kind != "limit":
            raise LlmError(f"Claude Code could not verify the subscription: {exc}", exc.kind, False) from exc


def connect_subscription(config: LlmConfig, paths: ProjectPaths) -> None:
    if config.provider == "claude_sdk":
        name = "Claude Code"
        cli = resolve_cli_path(config.claude_sdk.cli_path)
        env = os.environ.copy()
        scrub_environment(env)
        status_args, login_args = ["auth", "status"], ["auth", "login", "--claudeai"]
        check = _claude_subscription
    elif config.provider == "codex_cli":
        name = "Codex"
        cli = resolve_cli(config.codex_cli.cli_path)
        env = subscription_env()
        status_args, login_args = ["login", "status"], ["login"]
        check = _codex_subscription
    else:
        raise LlmError("Select a subscription provider.", "auth", False)

    if not cli:
        raise LlmError(f"{name} CLI is missing. Install it and select the provider again.", "auth", False)
    try:
        if not _signed_in(cli, status_args, env, check):
            subprocess.run([cli, *login_args], env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
            if not _signed_in(cli, status_args, env, check):
                raise LlmError(f"Sign in to your {name} subscription and select the provider again.", "auth", False)
        if config.provider == "claude_sdk":
            _verify_claude(config, paths)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LlmError(f"{name} sign-in did not finish. Complete it and select the provider again.",
                       "auth", False) from exc
