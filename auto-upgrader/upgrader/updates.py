import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import click

from upgrader.proc import run

logger = logging.getLogger(__name__)

RECIPE_NAME_RE = r"^(?P<name>[^_]+)_(?P<version>.+).bb$"

EXCLUDE: List[str] = []  # TODO: Allow this to be passed as an argument.
# e.g. w/ click https://click.palletsprojects.com/en/8.1.x/options/#multiple-options

BRANCH_FILE = "branches.txt"

# Layer directories that may contain new files from an upgrade. Only the ones
# that exist are passed to "git add": a missing pathspec makes git stage
# nothing at all (meta-aws renamed dynamic-layers/ to dynamic-recipes/ for OE
# master). "recipes-*" is expanded with glob for the same reason.
LAYER_DIRS = [
    "classes",
    "conf",
    "dynamic-layers",
    "dynamic-recipes",
    "images",
    ".github",
]


def _layer_pathspecs(layer_path: Path) -> List[str]:
    """Return the layer directories (relative to layer_path) that exist."""
    root = Path(layer_path)
    dirs = sorted(p.name for p in root.glob("recipes-*") if p.is_dir())
    dirs += [d for d in LAYER_DIRS if (root / d).is_dir()]
    return dirs


def _recipe_changes(layer_path: Path, base: str) -> Dict[str, List[str]]:
    """
    Return the .bb files added and deleted by HEAD relative to base.

    Renames are counted as an add plus a delete.
    """
    out, _, ret = run(
        f"git -C {layer_path} diff --no-renames --name-status {base} HEAD -- '*.bb'"
    )
    changes: Dict[str, List[str]] = {"added": [], "deleted": []}
    if ret != 0:
        return changes
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        status, path = parts
        if status == "A":
            changes["added"].append(path)
        elif status == "D":
            changes["deleted"].append(path)
    return changes


def _commit_upgrade(layer_path: Path, commit_msg: str, base: str) -> bool:
    """
    Stage and commit an upgrade on the current branch.

    Returns False if staging or committing fails, or if the commit deletes a
    recipe without adding one (the new recipe file was not staged).
    """
    # stage modifications/deletions to tracked files
    _, _, ret = run(f"git -C {layer_path} add -u")
    if ret != 0:
        return False

    # stage new files only in known layer directories
    pathspecs = _layer_pathspecs(layer_path)
    if pathspecs:
        _, _, ret = run(f"git -C {layer_path} add -- {' '.join(pathspecs)}")
        if ret != 0:
            return False

    _, _, ret = run(f'git -C {layer_path} commit -m "{commit_msg}"')
    if ret != 0:
        return False

    changes = _recipe_changes(layer_path, base)
    if changes["deleted"] and not changes["added"]:
        logger.error(
            f"commit deletes {changes['deleted']} but adds no recipe: "
            "the new recipe file was not staged"
        )
        return False

    return True


@click.command()
@click.option("--root", type=click.Path(exists=True))
def find_recipes(root: Path) -> List[str]:
    """
    Find recipe bitbake files in a layer.

    Parameters
    ----------
    root : Path
        The path to the root of the layer.

    Returns
    -------
    List[str]
        The list of recipes by PN. e.g. boto3_1.25.66.bb becomes boto3
    """
    return _find_recipes(root)


def _find_recipes(root: Path) -> List[str]:
    recipes = set()
    for top, _, files in os.walk(root):
        for fname in files:
            m = re.search(RECIPE_NAME_RE, fname)
            if m:
                if all([m.group("name").find(x) for x in EXCLUDE]):
                    logger.info(f"selecting recipe {top}/{fname}")
                    recipes.add(m.group("name"))
                else:
                    logger.info(f"excluding recipe {top}/{fname}")
            if not m and fname.endswith(".bb"):
                logger.warn(f"possible recipe did not match: {fname}")
    return list(recipes)


@click.command()
@click.option("--recipe", type=str)
def check_for_updates(recipe: str) -> bool:
    """
    Check for updates for a recipe using devtool.

    Parameters
    ----------
    recipe : str
        The PN of the recipe to check.
    """
    return _check_for_updates(recipe) is not None


def _check_for_updates(recipe: str) -> Optional[dict]:
    stdout, _, _ = run(f"devtool check-upgrade-status {recipe}")
    update_re = recipe + r"\s+([^\s]+)\s+([^\s]+)"
    m = re.search(update_re, stdout)
    if m:
        logger.info(f"Update for {recipe}:\t{m.group(1)}\t->\t{m.group(2)}")
        return {
            "recipe": recipe,
            "previous_version": m.group(1),
            "next_version": m.group(2),
        }
    else:
        logger.info(f"No update found for {recipe}.")
        return None


@click.command()
@click.option("--layer-path", type=click.Path(exists=True))
@click.option("--target-branch", type=str, default="master-next")
def update(layer_path: Path, target_branch: str) -> None:
    """
    Update recipes in a layer with devtool.

    Parameters
    ----------
    layer_path : Path
        The path to the root of the layer.
    target_branch : str
        The branch to check for updates on.
    """
    logger.info("checking for recipe updates...")
    date = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

    Path(BRANCH_FILE).touch()

    # TODO(glimsdal): Convert Any to Union[str, NewType of upgrade]
    result: Dict[str, List[Any]] = {
        "success": list(),
        "fail": list(),
        "no_upgrade": list(),
    }

    run(f"git -C {layer_path} checkout {target_branch}")

    # Find all recipes
    all_recipes = _find_recipes(layer_path)

    # Find just upgradable recipes
    upgradable_recipes = list()
    for recipe in all_recipes:
        upgrade = _check_for_updates(recipe)
        if upgrade:
            upgradable_recipes.append(upgrade)
        else:
            result["no_upgrade"].append(recipe)

    for upgrade in upgradable_recipes:
        # Skip if ref is ^{}
        if upgrade.get("next_version") == "^{}":
            logger.error(f"error getting ref for {upgrade.get('recipe')}")
            result["fail"].append(upgrade)
            continue

        run(f"git -C {layer_path} checkout {target_branch}")

        # Attempt upgrade
        _, _, ret = run(f"devtool upgrade {upgrade.get('recipe')}")
        if ret != 0:
            logger.warn(
                f"upgrading {upgrade.get('recipe')} failed. return code was {ret}"
            )
            result["fail"].append(upgrade)
            continue

        # Create new branch
        new_branch = f"{date}_{target_branch}_{upgrade.get('recipe')}"
        commit_msg = (
            f"{upgrade.get('recipe')}: upgrade {upgrade.get('previous_version')} "
            f"-> {upgrade.get('next_version')}"
        )
        run(f"git -C {layer_path} checkout -b {new_branch} {target_branch}")

        # Finalize recipe
        _, _, ret = run(
            f"devtool finish --force --force-patch-refresh {upgrade.get('recipe')} {layer_path}"
        )
        if ret != 0:
            logger.warn(
                f"finishing {upgrade.get('recipe')} failed. return code was {ret}"
            )
            result["fail"].append(upgrade)
            continue

        # Commit upgrade — stage only layer content, not unrelated checkouts
        # that may appear in the working tree (e.g. CI tool repos). Using
        # pathspecs for known layer directories prevents accidental gitlink
        # staging (see meta-aws#16495).
        if not _commit_upgrade(layer_path, commit_msg, target_branch):
            logger.warning(
                f"committing {upgrade.get('recipe')} failed, dropping branch "
                f"{new_branch}"
            )
            run(f"git -C {layer_path} reset --hard")
            run(f"git -C {layer_path} checkout {target_branch}")
            run(f"git -C {layer_path} branch -D {new_branch}")
            result["fail"].append(upgrade)
            continue

        with open(BRANCH_FILE, "a") as f:
            f.write(new_branch + "\n")
        result["success"].append(upgrade)

    with open("result.json", "w") as f:
        json.dump(result, f)
