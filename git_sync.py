"""Safe local GitHub remote inspection and pull/push helpers for the GUI."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit


class GitSyncError(RuntimeError):
    """Raised when the selected folder cannot be safely synchronized."""


_SCP_GITHUB = re.compile(r"^git@github\.com:([^/]+)/([^/]+?)(?:\.git)?/?$", re.I)


def normalize_github_url(value: str) -> str:
    """Validate a GitHub repository URL and strip harmless trailing slashes."""
    value = (value or "").strip()
    if not value:
        raise GitSyncError("Enter a GitHub repository URL or configure origin first.")

    match = _SCP_GITHUB.fullmatch(value)
    if match:
        owner, repo = match.groups()
        return f"git@github.com:{owner}/{repo}.git"

    parsed = urlsplit(value)
    if parsed.scheme not in ("https", "ssh") or parsed.hostname is None:
        raise GitSyncError("Use an HTTPS or SSH GitHub repository URL.")
    if parsed.hostname.casefold() != "github.com":
        raise GitSyncError("The repository URL must point to github.com.")
    if parsed.username or parsed.password:
        raise GitSyncError("Do not put a token or password in the URL; use Git Credential Manager.")
    if parsed.query or parsed.fragment:
        raise GitSyncError("Enter the repository URL only, without query strings or fragments.")

    parts = [part for part in parsed.path.strip("/").split("/") if part]
    if len(parts) != 2 or any(part in (".", "..") for part in parts):
        raise GitSyncError("Enter a repository URL in the form https://github.com/owner/repo.")
    owner, repo = parts
    repo = repo.removesuffix(".git")
    if not owner or not repo:
        raise GitSyncError("The GitHub owner and repository name are required.")
    suffix = ".git" if parsed.path.rstrip("/").lower().endswith(".git") else ""
    path = f"/{owner}/{repo}{suffix}"
    if parsed.scheme == "ssh":
        return f"ssh://git@github.com{path}"
    return f"https://github.com{path}"


def safe_remote_display(value: str) -> str:
    """Return a credential-free URL for the GUI, including legacy token URLs."""
    value = (value or "").strip()
    try:
        return normalize_github_url(value)
    except GitSyncError:
        parsed = urlsplit(value)
        if parsed.scheme in ("https", "ssh") and parsed.hostname and parsed.hostname.casefold() == "github.com":
            parts = [part for part in parsed.path.strip("/").split("/") if part]
            if len(parts) == 2:
                path = "/" + "/".join(parts)
                return f"{parsed.scheme}://github.com{path}"
        match = _SCP_GITHUB.fullmatch(value)
        if match:
            return f"git@github.com:{match.group(1)}/{match.group(2)}.git"
        return ""


def _run_git(project_path: Path, *args: str, timeout: float = 8.0) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            ["git", "-C", str(project_path), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
    except FileNotFoundError as exc:
        raise GitSyncError("Git is not installed or is not available on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitSyncError(f"Git {' '.join(args)} timed out.") from exc

    if result.returncode:
        detail = (result.stderr or result.stdout or f"Git exited with code {result.returncode}").strip()
        raise GitSyncError(detail[:1200])
    return result


def inspect_git_project(project_path: str | Path) -> Dict[str, Any]:
    """Return the resolved repo root, current branch, origin URL and dirty state."""
    path = Path(project_path).expanduser().resolve()
    if not path.is_dir():
        raise GitSyncError(f"Project folder does not exist: {path}")

    root_text = _run_git(path, "rev-parse", "--show-toplevel").stdout.strip()
    root = Path(root_text).resolve()
    branch = _run_git(path, "branch", "--show-current").stdout.strip()
    try:
        remote_raw = _run_git(path, "remote", "get-url", "origin").stdout.strip()
    except GitSyncError:
        remote_raw = ""
    status = _run_git(path, "status", "--short").stdout.strip()
    return {
        "project_path": str(path),
        "repo_root": str(root),
        "branch": branch,
        "remote_url": remote_raw,
        "dirty": bool(status),
        "status": status,
    }


def sync_git_project(
    project_path: str | Path,
    github_url: Optional[str],
    action: str,
    *,
    timeout: float = 300.0,
) -> Dict[str, Any]:
    """Pull with fast-forward-only or push the current branch to GitHub origin."""
    action = (action or "").strip().lower()
    if action not in ("pull", "push"):
        raise GitSyncError("Git action must be 'pull' or 'push'.")

    info = inspect_git_project(project_path)
    if info["dirty"]:
        changed = info.get("status", "").splitlines()
        summary = ", ".join(changed[:6])
        if len(changed) > 6:
            summary += f", and {len(changed) - 6} more"
        raise GitSyncError(
            f"Refusing Git {action}: the selected project has uncommitted or untracked files. "
            f"No files were staged, overwritten, or pushed. Working tree: {summary or 'dirty'}"
        )

    branch = info["branch"]
    if not branch:
        raise GitSyncError("The repository is in detached-HEAD state; check out a branch first.")

    entered = normalize_github_url(github_url) if github_url and github_url.strip() else ""
    current_raw = info["remote_url"]
    current = safe_remote_display(current_raw)
    target = entered or current
    if not target:
        raise GitSyncError("No GitHub origin is configured. Enter the repository URL first.")

    if not current_raw:
        _run_git(Path(info["project_path"]), "remote", "add", "origin", target)
    elif entered and safe_remote_display(entered) != current:
        _run_git(Path(info["project_path"]), "remote", "set-url", "origin", target)

    if action == "pull":
        operation = _run_git(
            Path(info["project_path"]), "pull", "--ff-only", "origin", branch, timeout=timeout
        )
    else:
        operation = _run_git(
            Path(info["project_path"]), "push", "--set-upstream", "origin", "HEAD", timeout=timeout
        )

    refreshed = inspect_git_project(project_path)
    return {
        **refreshed,
        "action": action,
        "output": (operation.stdout or operation.stderr or "Git operation completed.").strip()[:3000],
    }
