"""Add or verify complete PyPI SHA-256 hashes in exact pip-tools lock files.

pip-tools resolves package versions. This helper obtains artifact digests for
those exact releases from PyPI's JSON API. It fails closed for unrecognized
requirements, missing metadata, conflicting hashes, or incomplete coverage.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from pip._vendor.packaging.requirements import InvalidRequirement, Requirement

PIN = re.compile(
    r"^(?P<indent>\s*)(?P<requirement>"
    r"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)"
    r"(?P<extras>\[[^]]+\])?==(?P<version>[^\s\\;]+)"
    r"(?:\s*;\s*[^\\]+?)?)\s*(?:\\)?\s*$"
)
HASH = re.compile(r"^\s+--hash=sha256:(?P<digest>[0-9a-f]{64})\s*(?:\\)?\s*$", re.IGNORECASE)
MAX_WORKERS = 8
REQUEST_TIMEOUT_SECONDS = 45


class LockError(RuntimeError):
    """Raised when lock input or upstream metadata cannot be verified."""


@dataclass(frozen=True)
class Entry:
    line: int
    name: str
    normalized_name: str
    version: str
    requirement: str
    old_hashes: frozenset[str]


def normalize_name(name: str) -> str:
    """Apply the PEP 503 project-name normalization rule."""
    return re.sub(r"[-_.]+", "-", name).lower()


def release_hashes(name: str, version: str) -> list[str]:
    project = normalize_name(name)
    url = f"https://pypi.org/pypi/{urllib.parse.quote(project, safe='')}/{urllib.parse.quote(version, safe='')}/json"
    request = urllib.request.Request(url, headers={"User-Agent": "SARA-AI-lock-hash-generator/1"})
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            final_url = urllib.parse.urlsplit(response.geturl())
            if final_url.scheme != "https" or final_url.hostname != "pypi.org":
                raise LockError(f"Unexpected redirect while retrieving PyPI metadata for {name}=={version}")
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        raise LockError(f"Cannot retrieve PyPI release metadata for {name}=={version}: {error}") from error

    if not isinstance(payload, dict) or not isinstance(payload.get("info"), dict):
        raise LockError(f"PyPI returned malformed project metadata for {name}=={version}")
    info = payload["info"]
    if not isinstance(info.get("name"), str) or normalize_name(info["name"]) != project:
        raise LockError(f"PyPI project name does not match {name!r}")
    if info.get("version") != version:
        raise LockError(
            f"PyPI version does not match {name}=={version}: returned {info.get('version')!r}"
        )

    artifacts = payload.get("urls")
    if not isinstance(artifacts, list) or not artifacts:
        raise LockError(f"PyPI reports no release files for {name}=={version}")
    digests: set[str] = set()
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise LockError(f"PyPI returned a malformed artifact for {name}=={version}")
        if artifact.get("packagetype") not in {"bdist_wheel", "sdist"}:
            continue
        digest = artifact.get("digests", {}).get("sha256") if isinstance(artifact.get("digests"), dict) else None
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise LockError(f"PyPI returned a missing or malformed SHA-256 for {name}=={version}")
        digests.add(digest.lower())
    if not digests:
        raise LockError(f"PyPI reports no wheel or source artifact for {name}=={version}")
    return sorted(digests)


def parse_lock(path: Path) -> tuple[list[str], list[Entry]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    entries: list[Entry] = []
    names: dict[str, Entry] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        match = PIN.match(line)
        if not match:
            raise LockError(f"{path}:{index + 1}: unsupported or unpinned lock entry: {stripped}")
        try:
            parsed = Requirement(match["requirement"])
        except InvalidRequirement as error:
            raise LockError(f"{path}:{index + 1}: malformed requirement: {stripped}") from error
        specifiers = list(parsed.specifier)
        if (
            parsed.url
            or normalize_name(parsed.name) != normalize_name(match["name"])
            or len(specifiers) != 1
            or specifiers[0].operator != "=="
            or specifiers[0].version != match["version"]
            or specifiers[0].version.endswith(".*")
        ):
            raise LockError(f"{path}:{index + 1}: requirement is not an exact version pin: {stripped}")
        name = match["name"]
        normalized = normalize_name(name)
        entry = Entry(
            line=index,
            name=name,
            normalized_name=normalized,
            version=match["version"],
            requirement=match["requirement"].rstrip(),
            old_hashes=frozenset(),
        )
        previous = names.get(normalized)
        if previous is not None:
            raise LockError(
                f"{path}:{index + 1}: duplicate/conflicting package {name!r}; "
                f"also present at line {previous.line + 1}"
            )
        names[normalized] = entry
        hashes: set[str] = set()
        cursor = index + 1
        while cursor < len(lines) and lines[cursor].lstrip().startswith("--hash="):
            hash_match = HASH.match(lines[cursor])
            if not hash_match:
                raise LockError(f"{path}:{cursor + 1}: malformed SHA-256 hash entry")
            hashes.add(hash_match["digest"].lower())
            cursor += 1
        entries.append(
            Entry(
                line=entry.line,
                name=entry.name,
                normalized_name=entry.normalized_name,
                version=entry.version,
                requirement=entry.requirement,
                old_hashes=frozenset(hashes),
            )
        )
        index = cursor
    if not entries:
        raise LockError(f"{path}: no exact package pins found")
    return lines, entries


def _fetch_entries(entries: list[Entry]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(release_hashes, entry.name, entry.version): entry
            for entry in entries
        }
        for future in concurrent.futures.as_completed(futures):
            entry = futures[future]
            result[entry.normalized_name] = future.result()
    return result


def transform(path: Path) -> tuple[str, int, int]:
    lines, entries = parse_lock(path)
    hashes_by_name = _fetch_entries(entries)
    entry_by_line = {entry.line: entry for entry in entries}
    output: list[str] = []
    index = 0
    while index < len(lines):
        entry = entry_by_line.get(index)
        if entry is None:
            output.append(lines[index])
            index += 1
            continue
        hashes = hashes_by_name[entry.normalized_name]
        published = set(hashes)
        if not entry.old_hashes.issubset(published):
            raise LockError(
                f"{path}:{entry.line + 1}: existing hash for {entry.name}=={entry.version} "
                "does not match PyPI's published artifacts"
            )
        output.append(f"    {entry.requirement} \\")
        for hash_index, digest in enumerate(hashes):
            suffix = " \\" if hash_index < len(hashes) - 1 else ""
            output.append(f"    --hash=sha256:{digest}{suffix}")
        index += 1
        while index < len(lines) and lines[index].lstrip().startswith("--hash="):
            index += 1

    rendered = "\n".join(output).rstrip() + "\n"
    return rendered, len(entries), sum(len(value) for value in hashes_by_name.values())


def check(path: Path) -> tuple[int, int]:
    _, entries = parse_lock(path)
    hashes_by_name = _fetch_entries(entries)
    total_hashes = 0
    for entry in entries:
        expected = set(hashes_by_name[entry.normalized_name])
        if entry.old_hashes != expected:
            missing = len(expected - entry.old_hashes)
            extra = len(entry.old_hashes - expected)
            raise LockError(
                f"{path}:{entry.line + 1}: incomplete or unexpected hash coverage for "
                f"{entry.name}=={entry.version} (missing={missing}, extra={extra})"
            )
        total_hashes += len(entry.old_hashes)
    return len(entries), total_hashes


def _atomic_write_bytes(path: Path, contents: bytes) -> None:
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify exact version pins and complete PyPI SHA-256 coverage without modifying files",
    )
    parser.add_argument("lockfiles", nargs="+", type=Path)
    arguments = parser.parse_args()
    if arguments.check:
        for path in arguments.lockfiles:
            packages, hashes = check(path)
            print(f"{path}: PASS ({packages} exact pins, {hashes} complete SHA-256 hashes)")
        return 0

    # Finish parsing and fetching every lock before staging or replacing any file.
    normalized_paths = [path.resolve() for path in arguments.lockfiles]
    if len(set(normalized_paths)) != len(normalized_paths):
        raise LockError("The same lockfile was supplied more than once")
    prepared = []
    for path in arguments.lockfiles:
        rendered, packages, hashes = transform(path)
        prepared.append((path, rendered, packages, hashes))

    staged: list[tuple[Path, Path, bytes]] = []
    try:
        for path, rendered, _, _ in prepared:
            original = path.read_bytes()
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
            )
            temporary = Path(temporary_name)
            staged.append((path, temporary, original))
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                stream.write(rendered)
                stream.flush()
                os.fsync(stream.fileno())
        replaced: list[tuple[Path, bytes]] = []
        try:
            for path, temporary, original in staged:
                os.replace(temporary, path)
                replaced.append((path, original))
        except BaseException:
            for path, original in reversed(replaced):
                _atomic_write_bytes(path, original)
            raise
    finally:
        for _, temporary, _ in staged:
            temporary.unlink(missing_ok=True)

    for path, _, packages, hashes in prepared:
        print(f"{path}: {packages} exact pins, {hashes} complete PyPI SHA-256 hashes")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, LockError) as error:
        print(f"lock hash operation failed: {error}", file=sys.stderr)
        raise SystemExit(1)
