"""Tests for staging and committing an upgrade (meta-aws-ci#89)."""

import subprocess
from pathlib import Path

import pytest

from upgrader.updates import _commit_upgrade, _layer_pathspecs


def git(layer: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=layer, capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def layer(tmp_path: Path) -> Path:
    """A minimal layer on branch master-next, without dynamic-layers/."""
    layer = tmp_path / "meta-aws"
    (layer / "recipes-sdk" / "aws-c-common").mkdir(parents=True)
    (layer / "recipes-sdk" / "aws-c-common" / "aws-c-common_1.0.1.bb").write_text(
        'SRCREV = "old"\n'
    )
    (layer / "dynamic-recipes" / "meta-virtualization").mkdir(parents=True)
    (layer / "dynamic-recipes" / "meta-virtualization" / "x.bbappend").write_text("")
    (layer / "conf").mkdir()
    (layer / "conf" / "layer.conf").write_text("")
    git(layer, "init", "-q")
    git(layer, "config", "user.email", "test@test.com")
    git(layer, "config", "user.name", "Test")
    git(layer, "add", "--all")
    git(layer, "commit", "-q", "-m", "initial")
    git(layer, "branch", "-M", "master-next")
    git(layer, "checkout", "-q", "-b", "upgrade")
    return layer


def test_pathspecs_only_existing_dirs(layer: Path) -> None:
    assert _layer_pathspecs(layer) == ["recipes-sdk", "conf", "dynamic-recipes"]


def test_commit_adds_new_recipe(layer: Path) -> None:
    # What "devtool finish" leaves behind: old recipe deleted, new one untracked.
    d = layer / "recipes-sdk" / "aws-c-common"
    (d / "aws-c-common_1.0.1.bb").unlink()
    (d / "aws-c-common_1.0.8.bb").write_text('SRCREV = "new"\n')

    assert _commit_upgrade(layer, "aws-c-common: upgrade 1.0.1 -> 1.0.8", "master-next")

    status = git(layer, "show", "--name-status", "--format=", "HEAD").split()
    assert status == [
        "D",
        "recipes-sdk/aws-c-common/aws-c-common_1.0.1.bb",
        "A",
        "recipes-sdk/aws-c-common/aws-c-common_1.0.8.bb",
    ]


def test_does_not_stage_files_outside_layer_dirs(layer: Path) -> None:
    # e.g. the meta-aws-ci checkout in ci/ (meta-aws#16495)
    (layer / "ci").mkdir()
    (layer / "ci" / "tool.py").write_text("")
    d = layer / "recipes-sdk" / "aws-c-common"
    (d / "aws-c-common_1.0.1.bb").unlink()
    (d / "aws-c-common_1.0.8.bb").write_text('SRCREV = "new"\n')

    assert _commit_upgrade(layer, "aws-c-common: upgrade 1.0.1 -> 1.0.8", "master-next")

    files = git(layer, "show", "--name-only", "--format=", "HEAD").split()
    assert not any(f.startswith("ci/") for f in files)


def test_rejects_delete_without_add(layer: Path) -> None:
    # New recipe written somewhere that is not staged: only the delete is
    # committed, which must be reported as a failure.
    (layer / "recipes-sdk" / "aws-c-common" / "aws-c-common_1.0.1.bb").unlink()
    (layer / "aws-c-common_1.0.8.bb").write_text('SRCREV = "new"\n')

    assert not _commit_upgrade(
        layer, "aws-c-common: upgrade 1.0.1 -> 1.0.8", "master-next"
    )


def test_fails_when_nothing_to_commit(layer: Path) -> None:
    assert not _commit_upgrade(layer, "nothing", "master-next")
