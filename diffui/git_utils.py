from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

GIT_TIMEOUT = 30

_active_repo_root: Path | None = None


def set_active_repo(path: Path) -> None:
    global _active_repo_root
    _active_repo_root = path
    get_repo_root.cache_clear()
    _resolved_repo_root.cache_clear()
    clear_branch_cache()


def discover_sibling_repos(current_root: Path) -> list[Path]:
    parent = current_root.parent
    repos = []
    for child in sorted(parent.iterdir()):
        if child.is_dir() and (child / ".git").exists():
            repos.append(child)
    return repos


def resolve_repo_root(path: str | Path) -> Path:
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Not a git repository: {path}")
    return Path(result.stdout.strip())


def resolve_repos(paths: list[str] | None = None) -> tuple[list[Path], int]:
    if paths:
        seen: set[Path] = set()
        repos: list[Path] = []
        for p in paths:
            root = resolve_repo_root(Path(p).expanduser().resolve())
            if root not in seen:
                seen.add(root)
                repos.append(root)
        return repos, 0
    current = resolve_repo_root(Path.cwd())
    siblings = discover_sibling_repos(current)
    repos = siblings if len(siblings) > 1 else [current]
    return repos, repos.index(current)


def _git_at(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True, timeout=GIT_TIMEOUT)


@functools.lru_cache(maxsize=32)
def _detect_main_branch(repo_root: Path) -> str:
    for candidate in ("main", "master"):
        if _git_at(repo_root, "rev-parse", "--verify", f"refs/heads/{candidate}").returncode == 0:
            return candidate
    result = _git_at(repo_root, "rev-parse", "--abbrev-ref", "origin/HEAD")
    if result.returncode == 0:
        branch = result.stdout.strip().replace("origin/", "")
        if branch and branch != "HEAD":
            return branch
    return "main"


def _base_ref(repo_root: Path, branch: str) -> str:
    # Local main goes stale between pulls, and a stale base counts already-merged commits as branch changes.
    remote = f"origin/{branch}"
    if _git_at(repo_root, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}").returncode == 0:
        return remote
    return branch


def repo_has_changes(repo_root: Path) -> bool:
    main = _detect_main_branch(repo_root)
    base = _git_at(repo_root, "merge-base", _base_ref(repo_root, main), "HEAD")
    if base.returncode != 0:
        return False
    if _git_at(repo_root, "diff", "--quiet", base.stdout.strip()).returncode != 0:
        return True
    return bool(_git_at(repo_root, "ls-files", "--others", "--exclude-standard").stdout.strip())


def _git(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    cmd = ["git"]
    if _active_repo_root:
        cmd.extend(["-C", str(_active_repo_root)])
    cmd.extend(args)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=GIT_TIMEOUT, env=env)


def get_git_dir() -> Path:
    result = _git("rev-parse", "--git-dir")
    if result.returncode != 0:
        return get_repo_root() / ".git"
    git_dir = result.stdout.strip()
    return Path(git_dir) if Path(git_dir).is_absolute() else get_repo_root() / git_dir


def _load_json(path: Path, default: Any = None) -> Any:
    fallback = {} if default is None else default
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        # comments.json is the review record, so a file we cannot parse is kept.
        path.replace(path.with_suffix(path.suffix + ".corrupt"))
        return fallback


def _save_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


@dataclass
class Commit:
    sha: str
    message: str
    author: str
    files: list[str] = field(default_factory=list)


@functools.lru_cache(maxsize=1)
def get_repo_root() -> Path:
    if _active_repo_root is not None:
        return _active_repo_root
    result = _git("rev-parse", "--show-toplevel")
    if result.returncode != 0:
        raise RuntimeError("Not in a git repository")
    return Path(result.stdout.strip())


def get_main_branch() -> str:
    return _detect_main_branch(get_repo_root())


def get_merge_base(main_branch: str) -> str:
    result = _git("merge-base", _base_ref(get_repo_root(), main_branch), "HEAD")
    if result.returncode != 0:
        raise RuntimeError(f"Could not find merge base with {main_branch}")
    return result.stdout.strip()


def get_branch_commits(merge_base: str) -> list[Commit]:
    result = _git("log", f"{merge_base}..HEAD", "--format=%H\t%s\t%an", "--name-only", "--reverse")
    if result.returncode != 0:
        return []

    commits = []
    current: Commit | None = None
    for line in result.stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t", 2)
        if len(parts) == 3 and len(parts[0]) == 40:
            if current:
                commits.append(current)
            current = Commit(sha=parts[0], message=parts[1], author=parts[2])
        elif current:
            current.files.append(line)
    if current:
        commits.append(current)

    return commits


def get_full_diff(
    merge_base: str, path: str, context: int = 3, *, ignore_whitespace: bool = False, old_path: str | None = None
) -> str:
    # Naming both paths lets git pair them as a rename, so only the real edits show.
    args = ["diff", "-M", f"-U{context}"] if old_path else ["diff", f"-U{context}"]
    if ignore_whitespace:
        args.append("-w")
    args.extend([merge_base, "--", *([old_path] if old_path else []), path])
    result = _git(*args).stdout
    if result.strip() or _is_tracked(path):
        return result
    return _diff_untracked(path)


def get_working_diff(path: str, context: int = 3, *, ignore_whitespace: bool = False) -> str:
    ws = ["-w"] if ignore_whitespace else []
    staged = _git("diff", f"-U{context}", *ws, "--cached", "--", path).stdout
    unstaged = _git("diff", f"-U{context}", *ws, "--", path).stdout
    parts = []
    if staged.strip():
        parts.append(staged)
    if unstaged.strip():
        parts.append(unstaged)
    if parts or _is_tracked(path):
        return "".join(parts)
    return _diff_untracked(path)


def _is_tracked(path: str) -> bool:
    return bool(_git("ls-files", "--", path).stdout.strip())


def _diff_untracked(path: str) -> str:
    full_path = repo_path(path)
    if not full_path.exists():
        return ""
    try:
        content = full_path.read_text()
    except (OSError, UnicodeDecodeError):
        return ""
    if not content:
        return ""
    lines = content.splitlines()
    header = (
        f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n"
    )
    body = "\n".join(f"+{line}" for line in lines) + "\n"
    return header + body


def _path_diff(
    a: str, b: str, path: str, context: int, ignore_whitespace: bool, *flags: str
) -> subprocess.CompletedProcess[str]:
    ws = ["-w"] if ignore_whitespace else []
    return _git("diff", f"-U{context}", *ws, *flags, a, b, "--", path)


def get_commit_diff(commit_sha: str, path: str, context: int = 3, *, ignore_whitespace: bool = False) -> str:
    result = _path_diff(f"{commit_sha}~1", commit_sha, path, context, ignore_whitespace)
    if result.returncode != 0:
        empty_tree = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
        return _path_diff(empty_tree, commit_sha, path, context, ignore_whitespace).stdout
    return result.stdout


def _split_z(stdout: str) -> list[str]:
    return [f for f in stdout.split("\0") if f]


def get_changed_files(merge_base: str) -> list[str]:
    # -z keeps a non-ASCII name unquoted, so it matches the keys of get_diff_numstat and get_diff_status.
    return _split_z(_git("diff", "--name-only", "-M", "-z", merge_base).stdout)


def _parse_numstat(stdout: str) -> dict[str, tuple[int, int]]:
    """Parse `git diff --numstat -z`. A rename has an empty path field, then the old and new paths, and is keyed by the new one."""
    stats: dict[str, tuple[int, int]] = {}
    fields = iter(stdout.split("\0"))
    for field_ in fields:
        parts = field_.split("\t", 2)
        if len(parts) != 3:
            continue
        path = parts[2]
        if not path:
            next(fields, "")
            path = next(fields, "")
        adds = int(parts[0]) if parts[0] != "-" else 0
        dels = int(parts[1]) if parts[1] != "-" else 0
        stats[path] = (adds, dels)
    return stats


def get_diff_numstat(merge_base: str) -> dict[str, tuple[int, int]]:
    return _parse_numstat(_git("diff", "--numstat", "-M", "-z", merge_base).stdout)


class FileStatus(NamedTuple):
    status: str
    old_path: str | None = None


_STATUS_NAMES = {"A": "added", "C": "added", "D": "deleted", "R": "renamed"}


def _parse_name_status(stdout: str) -> dict[str, FileStatus]:
    """Parse `git diff --name-status -z` into path -> status. A rename or copy lists the old path, then the new one."""
    result: dict[str, FileStatus] = {}
    fields = iter(stdout.split("\0"))
    for code in fields:
        if not code:
            continue
        kind = code[0]
        first = next(fields, "")
        path = next(fields, "") if kind in "RC" else first
        if path:
            result[path] = FileStatus(_STATUS_NAMES.get(kind, "modified"), first if kind == "R" else None)
    return result


def get_untracked_files() -> list[str]:
    return _split_z(_git("ls-files", "--others", "--exclude-standard", "-z").stdout)


def get_diff_status(merge_base: str, untracked: list[str]) -> dict[str, FileStatus]:
    result = _parse_name_status(_git("diff", "--name-status", "-M", "-z", merge_base).stdout)
    for path in untracked:
        result.setdefault(path, FileStatus("added"))
    return result


def get_working_changed_files(untracked: list[str] | None = None) -> list[str]:
    unstaged = _split_z(_git("diff", "--name-only", "-z", "HEAD").stdout)
    staged = _split_z(_git("diff", "--name-only", "-z", "--cached").stdout)
    return sorted({*unstaged, *staged, *(get_untracked_files() if untracked is None else untracked)})


# Per-worktree, so two linked worktrees of one repo keep separate baselines.
TURN_REF = "refs/worktree/diffui/last-turn"


def snapshot_worktree() -> str:
    """The worktree as a git tree, untracked files included, built in a copy of the index so the real one is untouched."""
    index = _git("rev-parse", "--git-path", "index").stdout.strip()
    with tempfile.TemporaryDirectory(prefix="diffui-index-") as tmp:
        temp_index = Path(tmp) / "index"
        if index and (real := get_repo_root() / index).exists():
            shutil.copyfile(real, temp_index)
        env = {**os.environ, "GIT_INDEX_FILE": str(temp_index)}
        for args in (("add", "-A"), ("write-tree",)):
            result = _git(*args, env=env)
            if result.returncode != 0:
                raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def read_turn_tree() -> str | None:
    result = _git("rev-parse", "--verify", "--quiet", f"{TURN_REF}^{{tree}}")
    return result.stdout.strip() if result.returncode == 0 else None


def write_turn_tree(tree: str) -> None:
    _git("update-ref", TURN_REF, tree)


def get_tree_numstat(base: str, now: str) -> dict[str, tuple[int, int]]:
    return _parse_numstat(_git("diff", "--numstat", "-z", "--no-renames", base, now).stdout)


def get_tree_diff(base: str, now: str, path: str, context: int = 3, *, ignore_whitespace: bool = False) -> str:
    return _path_diff(base, now, path, context, ignore_whitespace, "--no-renames").stdout


class PathOutsideRepo(ValueError):
    pass


@functools.lru_cache(maxsize=1)
def _resolved_repo_root() -> Path:
    return get_repo_root().resolve()


def repo_path(path: str) -> Path:
    root = _resolved_repo_root()
    full = root / path
    if not full.resolve().is_relative_to(root):
        raise PathOutsideRepo(path)
    return full


def repo_relative(path: str) -> str:
    repo_path(path)
    # Resolving here would rewrite a symlinked path to its target.
    return path


def get_file_mtime(path: str) -> float:
    # Both callers pass paths git gave them, so repo_path() would only add a
    # resolve() per changed file to every /api/files request.
    try:
        return (get_repo_root() / path).stat().st_mtime
    except FileNotFoundError:
        return 0.0


def get_file_content(path: str) -> str:
    full_path = repo_path(path)
    try:
        return full_path.read_text()
    except (OSError, UnicodeDecodeError):
        return ""


def get_blame(path: str) -> list[dict]:
    result = _git("blame", "--porcelain", "--", path)
    if result.returncode != 0:
        return []
    lines: list[dict] = []
    authors: dict[str, str] = {}
    timestamps: dict[str, int] = {}
    current_sha = ""
    for raw_line in result.stdout.splitlines():
        if raw_line[0] not in ("\t", " ") and len(raw_line) >= 40 and " " in raw_line:
            parts = raw_line.split()
            if len(parts[0]) == 40:
                current_sha = parts[0]
        elif raw_line.startswith("author "):
            authors[current_sha] = raw_line[7:]
        elif raw_line.startswith("author-time "):
            try:
                timestamps[current_sha] = int(raw_line[12:])
            except ValueError:
                pass
        elif raw_line.startswith("\t"):
            lines.append(
                {
                    "sha": current_sha[:8],
                    "author": authors.get(current_sha, ""),
                    "timestamp": timestamps.get(current_sha, 0),
                }
            )
    return lines


def get_remote_url() -> str:
    result = _git("remote", "get-url", "origin")
    return result.stdout.strip() if result.returncode == 0 else ""


def get_head_sha() -> str:
    result = _git("rev-parse", "HEAD")
    return result.stdout.strip() if result.returncode == 0 else ""


def short_name(path: str) -> str:
    return path.split("/")[-1]


def current_branch() -> str:
    return _cached_current_branch()


def diff_stat(diff_text: str) -> tuple[int, int]:
    # diff.py pulls in pygments, which the --comments and --json paths never load.
    from diffui.diff import is_meta_line

    adds = 0
    dels = 0
    for line in diff_text.splitlines():
        if is_meta_line(line):
            continue
        if line.startswith("+"):
            adds += 1
        elif line.startswith("-"):
            dels += 1
    return adds, dels


# --- State persistence ---

_CONFIG_ROOT = Path.home() / ".config" / "diffui"


@functools.lru_cache(maxsize=1)
def _cached_current_branch() -> str:
    result = _git("rev-parse", "--abbrev-ref", "HEAD")
    return result.stdout.strip() or "HEAD"


def clear_branch_cache() -> None:
    _cached_current_branch.cache_clear()


def _safe_name(s: str) -> str:
    return s.replace("/", "_").replace("\\", "_").replace(":", "_")


def _repo_dir() -> Path:
    repo_key = _safe_name(str(get_repo_root()))
    d = _CONFIG_ROOT / repo_key
    d.mkdir(parents=True, exist_ok=True)
    return d


def _branch_dir() -> Path:
    d = _repo_dir() / _safe_name(_cached_current_branch())
    d.mkdir(exist_ok=True)
    return d


def _reviewed_path() -> Path:
    return _branch_dir() / "reviewed.json"


def _comments_path() -> Path:
    return _branch_dir() / "comments.json"


def _session_path() -> Path:
    return _branch_dir() / "session.json"


def load_session() -> dict[str, Any]:
    return _load_json(_session_path(), {})


def save_session(session: dict[str, Any]) -> None:
    _save_json(_session_path(), session)


def load_reviewed() -> dict[str, float]:
    return _load_json(_reviewed_path(), {})


def save_reviewed(reviewed: dict[str, float]) -> None:
    _save_json(_reviewed_path(), reviewed)


def is_comment_open(c: dict) -> bool:
    return c.get("status", "open") != "resolved"


def load_comments() -> dict[str, list[dict]]:
    return _load_json(_comments_path(), {})


def save_comments(comments: dict[str, list[dict]]) -> None:
    _save_json(_comments_path(), comments)


def _settings_path() -> Path:
    _CONFIG_ROOT.mkdir(parents=True, exist_ok=True)
    return _CONFIG_ROOT / "settings.json"


def load_settings() -> dict[str, Any]:
    return _load_json(_settings_path(), {})


def save_settings(settings: dict[str, Any]) -> None:
    _save_json(_settings_path(), settings)
