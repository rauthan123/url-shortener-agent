import difflib
import json
import shutil
from pathlib import Path

PATCH_ROOTS = {"approvals", "orchestrator", "service", "tests"}


def create_patch_workspace(
    project_root: Path,
    workspace_root: Path,
    patch_spec: dict,
) -> tuple[list[dict], str]:
    changes = patch_spec.get("changes")
    if not isinstance(changes, list) or not changes:
        raise ValueError("Implementation patch must contain a non-empty changes list")

    workspace_root.mkdir(parents=True, exist_ok=False)
    workspace = workspace_root / "project"
    shutil.copytree(
        project_root,
        workspace,
        ignore=shutil.ignore_patterns(
            ".git",
            ".venv",
            "__pycache__",
            ".pytest_cache",
            ".ruff_cache",
            "*.py[cod]",
            "*.db",
            "*.db-shm",
            "*.db-wal",
            "*.egg-info",
            "artifacts",
        ),
    )

    snapshots: list[dict] = []
    diff_lines: list[str] = []
    try:
        for change in changes:
            if not isinstance(change, dict):
                raise TypeError("Every implementation change must be an object")
            relative_path = Path(str(change.get("path", "")))
            if (
                relative_path.is_absolute()
                or ".." in relative_path.parts
                or relative_path.suffix != ".py"
                or not relative_path.parts
                or relative_path.parts[0] not in PATCH_ROOTS
            ):
                raise ValueError(f"Implementation patch path is not allowed: {relative_path}")

            target = workspace / relative_path
            if not target.resolve().is_relative_to(workspace.resolve()):
                raise ValueError(f"Implementation patch escapes workspace: {relative_path}")
            before = change.get("before")
            after = change.get("after")
            if not isinstance(before, str) or not isinstance(after, str) or before == after:
                raise ValueError(f"Invalid source replacement for {relative_path}")

            existed = target.is_file()
            original = target.read_text(encoding="utf-8") if existed else ""
            if existed:
                if not before or original.count(before) != 1:
                    raise ValueError(
                        f"Expected exactly one matching source block in {relative_path}"
                    )
                updated = original.replace(before, after, 1)
            else:
                if before:
                    raise ValueError(
                        f"New source file {relative_path} must have an empty before value"
                    )
                updated = after

            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(updated, encoding="utf-8")
            snapshots.append(
                {
                    "path": relative_path.as_posix(),
                    "existed": existed,
                    "content": original,
                }
            )
            diff_lines.extend(
                difflib.unified_diff(
                    original.splitlines(keepends=True),
                    updated.splitlines(keepends=True),
                    fromfile=f"a/{relative_path.as_posix()}",
                    tofile=f"b/{relative_path.as_posix()}",
                )
            )
        return snapshots, "".join(diff_lines)
    except BaseException:
        shutil.rmtree(workspace_root)
        raise


def restore_patch_workspace(workspace_root: Path, snapshots: list[dict]) -> None:
    workspace = workspace_root / "project"
    for snapshot in reversed(snapshots):
        target = workspace / snapshot["path"]
        if snapshot["existed"]:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(snapshot["content"], encoding="utf-8")
        elif target.exists():
            target.unlink()
    if workspace_root.exists():
        shutil.rmtree(workspace_root)


def load_patch_spec(path: Path) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise TypeError("Implementation patch file must contain a JSON object")
    return payload
