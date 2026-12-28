"""Unit tests for the git-source collection fallback (scripts/install_collections_from_git.py).

Covers version parsing, constraint matching, tag selection, repository name
mapping, the PyYAML-free subset parser, requirements loading, and the full
install path against locally created git repositories (no network).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.install_collections_from_git import (
    clone_repository,
    constraint_satisfied,
    ensure_collection,
    installed_version,
    load_requirements,
    parse_simple_yaml,
    parse_version,
    repository_urls,
    select_tag,
)

from .conftest import REPO_ROOT, read

GALAXY_BIN = shutil.which("ansible-galaxy")
requires_galaxy = pytest.mark.skipif(GALAXY_BIN is None, reason="ansible-galaxy not on PATH")


def test_parse_version() -> None:
    assert parse_version("14.1.0") == (14, 1, 0)
    assert parse_version("1.2") == (1, 2)
    assert parse_version("9") == (9,)
    assert parse_version("1.0.0b1") is None
    assert parse_version("") is None


def test_constraint_satisfied() -> None:
    assert constraint_satisfied("14.1.0", ">=9.0.0")
    assert not constraint_satisfied("8.9.9", ">=9.0.0")
    assert constraint_satisfied("9.0.0", ">=9.0.0")
    assert not constraint_satisfied("9.0.0", ">9.0.0")
    assert constraint_satisfied("9.0.0", "9.0.0")
    assert constraint_satisfied("1.2.3", None)
    assert constraint_satisfied("1.2.3", "*")
    assert constraint_satisfied("1.2.3", "latest")
    assert not constraint_satisfied("abc", ">=1.0.0")


def test_select_tag_picks_newest_satisfying() -> None:
    tags = ["0.9.0", "1.0.0", "2.0.0", "14.1.0", "10.2.0"]
    assert select_tag(tags, ">=9.0.0") == "14.1.0"
    assert select_tag(tags, ">=9.0.0") == "14.1.0"
    assert select_tag(tags, None) == "14.1.0"
    assert select_tag(tags, ">=100.0.0") is None
    assert select_tag([], ">=1.0.0") is None


def test_repository_urls_candidates() -> None:
    assert repository_urls("community.general") == [
        "https://github.com/ansible-collections/community.general.git",
    ]
    assert repository_urls("community.library_inventory_filtering_v1") == [
        "https://github.com/ansible-collections/community.library_inventory_filtering_v1.git",
        "https://github.com/ansible-collections/community.library_inventory_filtering.git",
    ]


def test_parse_simple_yaml_requirements_file() -> None:
    parsed = parse_simple_yaml(read(REPO_ROOT / "ansible" / "requirements.yml"))
    assert parsed == {"collections": [{"name": "community.general", "version": ">=9.0.0"}]}


def test_parse_simple_yaml_galaxy_dependencies() -> None:
    parsed = parse_simple_yaml(
        "namespace: community\n"
        "name: fakecoll\n"
        "version: 2.0.0\n"
        "dependencies:\n"
        "  community.libdep: '>=1.0.0'\n"
    )
    assert parsed["dependencies"] == {"community.libdep": ">=1.0.0"}
    assert parsed["version"] == "2.0.0"


def test_load_requirements_from_repo_file() -> None:
    assert load_requirements(REPO_ROOT / "ansible" / "requirements.yml") == [
        ("community.general", ">=9.0.0"),
    ]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _make_collection_repo(
    tmp_path: Path,
    namespace: str,
    name: str,
    latest_version: str,
    dependencies: dict[str, str] | None = None,
) -> Path:
    repo = tmp_path / "repos" / name
    repo.mkdir(parents=True)
    (repo / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    _git(repo, "init", "-q")

    def write_galaxy(version: str) -> None:
        dependency_lines = "".join(f"  {dep}: '{constraint}'\n" for dep, constraint in (dependencies or {}).items())
        (repo / "galaxy.yml").write_text(
            f"namespace: {namespace}\n"
            f"name: {name}\n"
            f"version: {version}\n"
            "readme: README.md\n"
            "authors:\n"
            "  - Test Author\n"
            "description: Test collection\n"
            + (f"dependencies:\n{dependency_lines}" if dependencies else "dependencies: {}\n"),
            encoding="utf-8",
        )

    write_galaxy("1.0.0")
    _git(repo, "add", "README.md", "galaxy.yml")
    _git(repo, "commit", "-q", "-m", "initial")
    _git(repo, "tag", "1.0.0")
    write_galaxy(latest_version)
    _git(repo, "add", "galaxy.yml")
    _git(repo, "commit", "-q", "-m", f"release {latest_version}")
    _git(repo, "tag", latest_version)
    _git(repo, "tag", "99.0.0b1")
    return repo


@requires_galaxy
def test_ensure_collection_installs_newest_satisfying_tag(tmp_path: Path, monkeypatch) -> None:
    import scripts.install_collections_from_git as module

    repo = _make_collection_repo(tmp_path, "community", "fakecoll", "2.0.0")
    monkeypatch.setattr(module, "repository_urls", lambda fqcn: [str(repo)])
    collections_path = tmp_path / "collections"
    ensure_collection("community.fakecoll", ">=1.5.0", collections_path, GALAXY_BIN, set())
    assert installed_version(collections_path, "community.fakecoll") == "2.0.0"


@requires_galaxy
def test_ensure_collection_installs_dependencies_from_git(tmp_path: Path, monkeypatch) -> None:
    import scripts.install_collections_from_git as module

    main_repo = _make_collection_repo(
        tmp_path, "community", "maincoll", "2.0.0", dependencies={"community.libdep": ">=1.0.0"}
    )
    dep_repo = _make_collection_repo(tmp_path, "community", "libdep", "1.2.0")
    repos = {"community.maincoll": [str(main_repo)], "community.libdep": [str(dep_repo)]}
    monkeypatch.setattr(module, "repository_urls", lambda fqcn: repos[fqcn])
    collections_path = tmp_path / "collections"
    ensure_collection("community.maincoll", None, collections_path, GALAXY_BIN, set())
    assert installed_version(collections_path, "community.maincoll") == "2.0.0"
    assert installed_version(collections_path, "community.libdep") == "1.2.0"


@requires_galaxy
def test_ensure_collection_skips_already_satisfied(tmp_path: Path, monkeypatch) -> None:
    import scripts.install_collections_from_git as module

    repo = _make_collection_repo(tmp_path, "community", "fakecoll", "2.0.0")
    monkeypatch.setattr(module, "repository_urls", lambda fqcn: [str(repo)])
    collections_path = tmp_path / "collections"
    ensure_collection("community.fakecoll", None, collections_path, GALAXY_BIN, set())

    def fail_clone(*args, **kwargs):
        raise AssertionError("clone must not run when the installed version satisfies the constraint")

    monkeypatch.setattr(module, "clone_repository", fail_clone)
    ensure_collection("community.fakecoll", None, collections_path, GALAXY_BIN, set())


@requires_galaxy
def test_clone_repository_local_path(tmp_path: Path) -> None:
    repo = _make_collection_repo(tmp_path, "community", "fakecoll", "2.0.0")
    destination = tmp_path / "clone"
    clone_repository(str(repo), "1.0.0", destination)
    assert (destination / "galaxy.yml").exists()
    galaxy_yml = (destination / "galaxy.yml").read_text(encoding="utf-8")
    assert "version: 1.0.0" in galaxy_yml