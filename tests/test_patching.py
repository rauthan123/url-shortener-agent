from pathlib import Path

import pytest

from orchestrator.codegen import generate_implementation_patch
from orchestrator.patching import create_patch_workspace, restore_patch_workspace
from orchestrator.runner import _implemented_feature_evidence


def test_patch_is_applied_in_isolated_workspace_and_can_be_rolled_back(tmp_path):
    project = tmp_path / "project"
    source = project / "service" / "shortener.py"
    source.parent.mkdir(parents=True)
    source.write_text("def shorten(url):\n    return url\n", encoding="utf-8")
    workspace_root = tmp_path / "workspaces" / "run-1"
    patch = {
        "changes": [
            {
                "path": "service/shortener.py",
                "before": "return url",
                "after": "return url.strip()",
            },
            {
                "path": "service/generated.py",
                "before": "",
                "after": "IMPLEMENTED = True\n",
            },
        ]
    }

    snapshots, diff = create_patch_workspace(project, workspace_root, patch)
    workspace = workspace_root / "project"

    assert source.read_text(encoding="utf-8").endswith("return url\n")
    assert "return url.strip()" in (
        workspace / "service" / "shortener.py"
    ).read_text(encoding="utf-8")
    assert "IMPLEMENTED = True" in (
        workspace / "service" / "generated.py"
    ).read_text(encoding="utf-8")
    assert "service/shortener.py" in diff
    assert "service/generated.py" in diff

    restore_patch_workspace(workspace_root, snapshots)

    assert not workspace_root.exists()
    assert source.read_text(encoding="utf-8").endswith("return url\n")


def test_patch_rejects_path_traversal_and_cleans_partial_workspace(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    workspace_root = tmp_path / "workspaces" / "run-2"

    with pytest.raises(ValueError, match="not allowed"):
        create_patch_workspace(
            project,
            workspace_root,
            {
                "changes": [
                    {
                        "path": "../outside.py",
                        "before": "",
                        "after": "CHANGED = True\n",
                    }
                ]
            },
        )

    assert not workspace_root.exists()


def test_builtin_generator_creates_bounded_expiration_source_and_test_patch(tmp_path):
    project_root = Path(__file__).resolve().parents[1]
    requirement = "Add link expiration and expose it in stats"
    patch_spec = generate_implementation_patch(requirement, project_root)

    if patch_spec is None:
        assert _implemented_feature_evidence(requirement, project_root)[0]
        return

    assert patch_spec is not None
    assert patch_spec["implements"] == ["link_expiration"]
    assert {change["path"] for change in patch_spec["changes"]} == {
        "service/main.py",
        "tests/test_shortener.py",
    }

    workspace_root = tmp_path / "generated-patch"
    snapshots, diff = create_patch_workspace(
        project_root, workspace_root, patch_spec
    )
    workspace = workspace_root / "project"

    assert "expires_at" in (
        workspace / "service" / "main.py"
    ).read_text(encoding="utf-8")
    assert "test_expired_link_returns_gone" in (
        workspace / "tests" / "test_shortener.py"
    ).read_text(encoding="utf-8")
    assert "service/main.py" in diff
    assert "tests/test_shortener.py" in diff
    assert "expires_at" not in (
        project_root / "service" / "main.py"
    ).read_text(encoding="utf-8")

    restore_patch_workspace(workspace_root, snapshots)


def test_builtin_generator_declines_unsupported_requirements(tmp_path):
    project_root = Path(__file__).resolve().parents[1]

    assert generate_implementation_patch(
        "Add distributed rate limiting", project_root
    ) is None
