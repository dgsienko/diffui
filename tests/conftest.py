from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import diffui.git_utils
from diffui.server.app import create_app
from diffui.server.state import app_state

_APP_V1 = "\n".join(f"line {i}" for i in range(1, 21)) + "\n"
_APP_V2 = _APP_V1.replace("line 5", "line five").replace("line 12", "line twelve")
_APP_DIRTY = _APP_V2 + "uncommitted tail\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=test@diffui", "-c", "user.name=diffui test", "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture(scope="session", autouse=True)
def diffui_config_root(tmp_path_factory):
    root = tmp_path_factory.mktemp("diffui-config")
    mp = pytest.MonkeyPatch()
    mp.setattr(diffui.git_utils, "_CONFIG_ROOT", root)
    # app_state read settings.json when diffui.server.state was imported, from the real
    # config root, so the developer's own theme, keys and display settings reached the tests.
    app_state.__init__()
    # A suite run from a herdr pane would otherwise write to the live sidebar.
    mp.delenv("HERDR_WORKSPACE_ID", raising=False)
    # A pre-push hook in a linked worktree exports GIT_DIR, which points the temp repos' git calls at the checkout.
    for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        mp.delenv(var, raising=False)
    yield root
    mp.undo()


@pytest.fixture(autouse=True)
def _isolate_repo_state():
    """Comments, reviewed marks and the active repo are process-wide, so one test's leftovers would reach the next."""
    from diffui.server.state import app_state

    active = diffui.git_utils._active_repo_root
    yield
    if active is not None:
        diffui.git_utils.set_active_repo(active)
    app_state.comments = {}
    app_state.reviewed = {}
    diffui.git_utils.save_comments({})
    diffui.git_utils.save_reviewed({})


@pytest.fixture(scope="session")
def temp_repo(tmp_path_factory) -> Path:
    repo = tmp_path_factory.mktemp("diffui-repo")
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("# fixture repo\n")
    (repo / "app.py").write_text(_APP_V1)
    (repo / "renderer.py").write_text("".join(f"def render_{i}(): ...\n" for i in range(1, 41)))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "initial commit")

    _git(repo, "checkout", "-qb", "feature")
    (repo / "app.py").write_text(_APP_V2)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "reword two lines")
    (repo / "extra.py").write_text("VALUE = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "add extra module")

    (repo / "app.py").write_text(_APP_DIRTY)
    (repo / "untracked.txt").write_text("never committed\n")
    return repo


@pytest.fixture(scope="session")
def rename_repo(tmp_path_factory) -> Path:
    """A feature branch with a renamed and edited file, a file that only gained lines, a deleted file, a non-ASCII name and an untracked file."""
    repo = tmp_path_factory.mktemp("diffui-rename-repo")
    _git(repo, "init", "-q", "-b", "main")
    (repo / "old.py").write_text("".join(f"def f{i}(): ...\n" for i in range(10)))
    (repo / "mod.py").write_text("a\nb\nc\n")
    (repo / "gone.py").write_text("bye\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "initial commit")

    _git(repo, "checkout", "-qb", "feature")
    _git(repo, "mv", "old.py", "new.py")
    (repo / "new.py").write_text("".join(f"def f{i}(): ...\n" for i in range(9)) + "def changed(): ...\n")
    (repo / "mod.py").write_text("a\nb\nc\nd\ne\n")
    (repo / "café.py").write_text("x = 1\ny = 2\n")
    _git(repo, "rm", "-q", "gone.py")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "rename, extend, delete")
    (repo / "frésh.txt").write_text("untracked\n")
    return repo


@pytest.fixture(scope="class")
def _server_app(temp_repo) -> TestClient:
    diffui.git_utils.set_active_repo(temp_repo)
    return TestClient(create_app([temp_repo]), base_url="http://localhost")


def post_comment(client: TestClient, **fields) -> str:
    """Add a comment on app.py line 1 unless `fields` say otherwise, and return its id."""
    payload = {"file_path": "app.py", "line_index": 1, "comment": "check", **fields}
    client.post("/api/comments", json=payload)
    return client.get("/api/comments").json()[payload["file_path"]][-1]["id"]
