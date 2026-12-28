#!/usr/bin/env python3
"""Install the Ansible collections of ansible/requirements.yml from git sources.

`make bootstrap` installs collections through Ansible Galaxy. When Galaxy is
unreachable (outage, HTTP 503, network restrictions) this fallback installs
the same collections from their GitHub repositories, at the newest release tag
that satisfies the requested version constraint, dependencies included.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None  # type: ignore[assignment]

GITHUB_ORG = "ansible-collections"
SEMVER_TAG_RE = re.compile(r"^refs/tags/(\d+\.\d+\.\d+)$")
VERSION_SUFFIX_RE = re.compile(r"_v\d+$")
CONSTRAINT_RE = re.compile(r"^(>=|>|==)?(\d+(?:\.\d+)*)$")
GIT_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def _parse_scalar(text: str) -> Any:
    """Convert one YAML scalar token (already stripped) into a Python value."""
    value = text.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    if value in ("true", "True"):
        return True
    if value in ("false", "False"):
        return False
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    return value


def parse_simple_yaml(text: str) -> Any:
    """Parse the YAML subset used by requirements.yml and galaxy.yml without PyYAML."""
    lines: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or stripped == "---":
            continue
        lines.append((len(raw) - len(raw.lstrip(" ")), stripped))

    def parse_block(start: int, indent: int) -> tuple[Any, int]:
        if start >= len(lines):
            return {}, start
        if lines[start][1].startswith("- "):
            items: list[Any] = []
            cursor = start
            while cursor < len(lines) and lines[cursor][0] == indent and lines[cursor][1].startswith("- "):
                item_text = lines[cursor][1][2:].strip()
                item_indent = indent + 2
                if ":" in item_text:
                    key, value = item_text.split(":", 1)
                    item: dict[str, Any] = {}
                    if value.strip():
                        item[key.strip()] = _parse_scalar(value)
                    _, cursor = _parse_mapping(cursor + 1, item_indent, item)
                    items.append(item)
                else:
                    items.append(_parse_scalar(item_text))
                    cursor += 1
            return items, cursor
        return _parse_mapping(start, indent, {})

    def _parse_mapping(start: int, indent: int, result: dict[str, Any]) -> tuple[dict[str, Any], int]:
        cursor = start
        while cursor < len(lines) and lines[cursor][0] >= indent:
            line_indent, line = lines[cursor]
            if line_indent != indent:
                raise ValueError(f"unexpected indentation at line: {line!r}")
            if ":" not in line:
                raise ValueError(f"expected 'key: value' at line: {line!r}")
            key, value = line.split(":", 1)
            key = key.strip()
            value = value.strip()
            cursor += 1
            if value:
                result[key] = _parse_scalar(value)
            elif cursor < len(lines) and lines[cursor][0] > indent:
                child, cursor = parse_block(cursor, lines[cursor][0])
                result[key] = child
            else:
                result[key] = {}
        return result, cursor

    parsed, _ = parse_block(0, lines[0][0] if lines else 0)
    return parsed


def load_yaml(path: Path) -> Any:
    """Load a YAML file with PyYAML when available, else the subset parser."""
    text = path.read_text(encoding="utf-8")
    if yaml is not None:
        return yaml.safe_load(text)
    return parse_simple_yaml(text)


def parse_version(text: str) -> tuple[int, ...] | None:
    """Parse a dotted numeric version into a comparable integer tuple."""
    match = re.fullmatch(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", text.strip())
    if not match:
        return None
    return tuple(int(part) for part in match.groups() if part is not None)


def _version_key(text: str) -> tuple[int, ...]:
    version = parse_version(text) or ()
    return version + (0,) * (4 - len(version))


def constraint_satisfied(version: str, constraint: str | None) -> bool:
    """Check a version against a constraint; unparseable constraints accept any version."""
    if constraint is None or not constraint.strip() or constraint.strip() == "*":
        return True
    parsed = parse_version(version)
    if parsed is None:
        return False
    match = CONSTRAINT_RE.fullmatch(constraint.strip())
    if not match:
        return True
    operator, target_text = match.groups()
    target = parse_version(target_text)
    if target is None:
        return True
    width = max(len(parsed), len(target))
    padded = (parsed + (0,) * (width - len(parsed)), target + (0,) * (width - len(target)))
    if operator == ">":
        return padded[0] > padded[1]
    if operator == "==":
        return padded[0] == padded[1]
    return padded[0] >= padded[1]


def select_tag(tags: list[str], constraint: str | None) -> str | None:
    """Return the newest tag satisfying the constraint, or None when none does."""
    for tag in sorted(tags, key=_version_key, reverse=True):
        if constraint_satisfied(tag, constraint):
            return tag
    return None


def repository_urls(fqcn: str) -> list[str]:
    """Candidate GitHub URLs for a collection, newest-name form first."""
    names = [fqcn]
    stripped = VERSION_SUFFIX_RE.sub("", fqcn)
    if stripped != fqcn:
        names.append(stripped)
    return [f"https://github.com/{GITHUB_ORG}/{name}.git" for name in names]


def list_remote_tags(url: str) -> list[str] | None:
    """List semver tags of a remote repository; None when the repository is unreachable."""
    result = subprocess.run(
        ["git", "ls-remote", "--tags", url],
        check=False,
        capture_output=True,
        text=True,
        env=GIT_ENV,
        timeout=60,
    )
    if result.returncode != 0:
        return None
    tags = []
    for line in result.stdout.splitlines():
        match = SEMVER_TAG_RE.fullmatch(line.split("\t")[-1].strip())
        if match:
            tags.append(match.group(1))
    return tags


def resolve_repository(fqcn: str) -> tuple[str, list[str]] | None:
    """First candidate repository that exists, with its semver tags."""
    for url in repository_urls(fqcn):
        tags = list_remote_tags(url)
        if tags is not None:
            return url, tags
    return None


def installed_version(collections_path: Path, fqcn: str) -> str | None:
    """Version of a collection already installed under the collections path, if any."""
    namespace, _, name = fqcn.partition(".")
    manifest = collections_path / "ansible_collections" / namespace / name / "MANIFEST.json"
    if not manifest.exists():
        return None
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        return str(data["collection_info"]["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def clone_repository(url: str, ref: str | None, destination: Path) -> None:
    """Shallow-clone a repository at a tag, or at its default branch when ref is None."""
    command = ["git", "clone", "--depth", "1"]
    if ref:
        command += ["--branch", ref]
    command += [url, str(destination)]
    subprocess.run(command, check=True, capture_output=True, text=True, env=GIT_ENV, timeout=300)


def collection_dependencies(source: Path) -> dict[str, str]:
    """Dependencies declared in a collection source's galaxy.yml."""
    galaxy_yml = source / "galaxy.yml"
    if not galaxy_yml.exists():
        return {}
    data = load_yaml(galaxy_yml)
    dependencies = data.get("dependencies") if isinstance(data, dict) else None
    if not isinstance(dependencies, dict):
        return {}
    return {str(key): str(value) for key, value in dependencies.items()}


def install_collection(source: Path, collections_path: Path, galaxy_bin: str) -> None:
    """Install a collection directory with ansible-galaxy, dependencies excluded."""
    env = {
        **os.environ,
        "ANSIBLE_COLLECTIONS_PATH": str(collections_path),
        "ANSIBLE_COLLECTIONS_SCAN_SYS_PATH": "False",
    }
    subprocess.run(
        [galaxy_bin, "collection", "install", str(source), "-p", str(collections_path), "--no-deps"],
        check=True,
        env=env,
        timeout=300,
    )


def ensure_collection(
    fqcn: str,
    constraint: str | None,
    collections_path: Path,
    galaxy_bin: str,
    seen: set[str],
) -> None:
    """Install one collection and its dependencies from git, skipping satisfied ones."""
    if fqcn in seen:
        return
    seen.add(fqcn)
    current = installed_version(collections_path, fqcn)
    if current is not None and constraint_satisfied(current, constraint):
        print(f"{fqcn}: already installed ({current})")
        return
    resolved = resolve_repository(fqcn)
    if resolved is None:
        tried = ", ".join(repository_urls(fqcn))
        raise RuntimeError(f"no git repository found for {fqcn} (tried: {tried})")
    url, tags = resolved
    tag = select_tag(tags, constraint) if tags else None
    if tags and tag is None:
        newest = max(tags, key=_version_key)
        raise RuntimeError(f"{fqcn}: no release tag satisfies {constraint!r} (newest available: {newest})")
    location = f" at {tag}" if tag else " (default branch)"
    print(f"{fqcn}: installing from {url}{location}")
    with tempfile.TemporaryDirectory(prefix="dev-env-collection-") as workspace:
        source = Path(workspace) / "collection"
        try:
            clone_repository(url, tag, source)
        except subprocess.CalledProcessError as error:
            raise RuntimeError(f"{fqcn}: git clone failed: {(error.stderr or '').strip()}") from error
        for dependency, dependency_constraint in collection_dependencies(source).items():
            ensure_collection(dependency, dependency_constraint, collections_path, galaxy_bin, seen)
        try:
            install_collection(source, collections_path, galaxy_bin)
        except subprocess.CalledProcessError as error:
            raise RuntimeError(f"{fqcn}: ansible-galaxy install failed (exit {error.returncode})") from error


def load_requirements(path: Path) -> list[tuple[str, str | None]]:
    """Collection names and version constraints from a galaxy requirements file."""
    data = load_yaml(path)
    entries = data.get("collections") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise TypeError(f"{path}: missing a 'collections' list: {data!r}")
    requirements: list[tuple[str, str | None]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise TypeError(f"{path}: collection entry must be a mapping: {entry!r}")
        if "name" not in entry:
            raise ValueError(f"{path}: collection entry without a name: {entry!r}")
        version = entry.get("version")
        requirements.append((str(entry["name"]), str(version) if version is not None else None))
    return requirements


def main(argv: list[str] | None = None) -> int:
    """Install every requirement from git sources; 0 on success, 1 on failure."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--requirements", type=Path, required=True, help="galaxy requirements.yml path")
    parser.add_argument("--collections-path", type=Path, required=True, help="ansible collections install path")
    parser.add_argument("--galaxy", required=True, help="path to the ansible-galaxy executable")
    args = parser.parse_args(argv)
    seen: set[str] = set()
    try:
        for fqcn, constraint in load_requirements(args.requirements):
            ensure_collection(fqcn, constraint, args.collections_path, args.galaxy, seen)
    except (RuntimeError, ValueError, TypeError, OSError, subprocess.SubprocessError) as error:
        print(f"git collection fallback failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())