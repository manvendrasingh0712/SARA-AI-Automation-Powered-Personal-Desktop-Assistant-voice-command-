"""Security regressions for the PyPI-backed lock hash helper."""

from __future__ import annotations

import io
import json
import sys
import urllib.error

import pytest

from scripts import pin_lock_hashes as helper


HASH_A = "a" * 64
HASH_B = "b" * 64


class FakeResponse(io.BytesIO):
    def __init__(self, payload: object, url: str = "https://pypi.org/pypi/example-pkg/1.0/json"):
        super().__init__(json.dumps(payload).encode("utf-8"))
        self.url = url

    def geturl(self) -> str:
        return self.url


def metadata(
    name: str = "example-pkg",
    version: str = "1.0",
    hashes: tuple[str | None, ...] = (HASH_A,),
) -> dict[str, object]:
    return {
        "info": {"name": name, "version": version},
        "urls": [
            {"packagetype": "bdist_wheel", "digests": {"sha256": digest}}
            for digest in hashes
        ],
    }


def install_response(monkeypatch: pytest.MonkeyPatch, payload: object, *, url: str | None = None) -> list[tuple[str, int]]:
    calls: list[tuple[str, int]] = []

    def fake_urlopen(request: object, timeout: int) -> FakeResponse:
        calls.append((request.full_url, timeout))  # type: ignore[attr-defined]
        return FakeResponse(payload, url or request.full_url)  # type: ignore[attr-defined]

    monkeypatch.setattr(helper.urllib.request, "urlopen", fake_urlopen)
    return calls


def run_helper(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> None:
    monkeypatch.setattr(sys, "argv", ["pin_lock_hashes.py", *arguments])
    helper.main()


def test_name_normalization_and_tls_endpoint_are_canonical(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = install_response(monkeypatch, metadata(name="example_pkg"))
    assert helper.release_hashes("Example.Pkg", "1.0") == [HASH_A]
    assert calls == [("https://pypi.org/pypi/example-pkg/1.0/json", 45)]


@pytest.mark.parametrize(
    "payload",
    [metadata(name="other-project"), metadata(version="2.0")],
    ids=["wrong-project", "wrong-version"],
)
def test_rejects_mismatched_project_or_version(monkeypatch: pytest.MonkeyPatch, payload: object) -> None:
    install_response(monkeypatch, payload)
    with pytest.raises(helper.LockError, match="does not match"):
        helper.release_hashes("example-pkg", "1.0")


def test_missing_pypi_metadata_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_args: object, **_kwargs: object) -> None:
        raise urllib.error.HTTPError("url", 404, "missing", {}, None)

    monkeypatch.setattr(helper.urllib.request, "urlopen", missing)
    with pytest.raises(helper.LockError, match="Cannot retrieve"):
        helper.release_hashes("example-pkg", "1.0")


@pytest.mark.parametrize("payload", [metadata(hashes=()), {"info": {"name": "example-pkg", "version": "1.0"}, "urls": []}])
def test_empty_release_files_fail_closed(monkeypatch: pytest.MonkeyPatch, payload: object) -> None:
    install_response(monkeypatch, payload)
    with pytest.raises(helper.LockError, match="no release files|no wheel or source"):
        helper.release_hashes("example-pkg", "1.0")


@pytest.mark.parametrize("digest", [None, "a" * 63, "z" * 64])
def test_missing_or_invalid_sha256_fails_closed(monkeypatch: pytest.MonkeyPatch, digest: str | None) -> None:
    install_response(monkeypatch, metadata(hashes=(digest,)))
    with pytest.raises(helper.LockError, match="missing or malformed SHA-256"):
        helper.release_hashes("example-pkg", "1.0")


def test_rejects_non_pypi_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    install_response(monkeypatch, metadata(), url="https://attacker.invalid/payload")
    with pytest.raises(helper.LockError, match="Unexpected redirect"):
        helper.release_hashes("example-pkg", "1.0")


@pytest.mark.parametrize(
    "entry",
    ["example-pkg>=1.0", "example-pkg @ https://example.invalid/pkg.whl", "-e ./example-pkg", "../local-package"],
    ids=["unpinned", "direct-url", "vcs-or-editable", "local-path"],
)
def test_unsupported_requirement_syntax_fails_without_rewriting(
    tmp_path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    lock = tmp_path / "lock.txt"
    original = f"{entry}\n"
    lock.write_text(original, encoding="utf-8")
    with pytest.raises(helper.LockError, match="unsupported or unpinned"):
        run_helper(monkeypatch, str(lock))
    assert lock.read_text(encoding="utf-8") == original


def test_malformed_marker_and_wildcard_pin_are_rejected(tmp_path) -> None:
    for entry in ("example-pkg==1.0 ; python_version ???", "example-pkg==1.*"):
        lock = tmp_path / "lock.txt"
        lock.write_text(f"{entry}\n", encoding="utf-8")
        with pytest.raises(helper.LockError):
            helper.parse_lock(lock)


def test_duplicate_normalized_package_names_are_rejected(tmp_path) -> None:
    lock = tmp_path / "lock.txt"
    lock.write_text("example_pkg==1.0\nexample.pkg==1.0\n", encoding="utf-8")
    with pytest.raises(helper.LockError, match="duplicate/conflicting"):
        helper.parse_lock(lock)


def test_existing_hashes_are_retained_and_conflicting_hashes_fail(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    valid = tmp_path / "valid.txt"
    valid.write_text(f"example-pkg==1.0 \\\n    --hash=sha256:{HASH_A}\n", encoding="utf-8")
    install_response(monkeypatch, metadata(hashes=(HASH_A, HASH_B)))
    rendered, _, _ = helper.transform(valid)
    assert f"--hash=sha256:{HASH_A}" in rendered
    assert f"--hash=sha256:{HASH_B}" in rendered

    invalid = tmp_path / "conflict.txt"
    invalid.write_text(f"example-pkg==1.0 \\\n    --hash=sha256:{'c' * 64}\n", encoding="utf-8")
    before = invalid.read_bytes()
    with pytest.raises(helper.LockError, match="existing hash"):
        helper.transform(invalid)
    assert invalid.read_bytes() == before


def test_generation_is_deterministic_and_preserves_extras_markers(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    left = tmp_path / "left.txt"
    right = tmp_path / "right.txt"
    content = "Example_Pkg[voice]==1.0 ; python_version < '3.12'\n"
    left.write_text(content, encoding="utf-8")
    right.write_text(content, encoding="utf-8")
    install_response(monkeypatch, metadata(name="example-pkg", hashes=(HASH_B, HASH_A)))
    left_output, _, _ = helper.transform(left)
    right_output, _, _ = helper.transform(right)
    assert left_output == right_output
    assert "Example_Pkg[voice]==1.0 ; python_version < '3.12' \\" in left_output
    assert f"--hash=sha256:{HASH_A}" in left_output
    assert f"--hash=sha256:{HASH_B}" in left_output


def test_check_rejects_incomplete_hash_coverage_without_rewriting(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = tmp_path / "lock.txt"
    lock.write_text(f"example-pkg==1.0 \\\n    --hash=sha256:{HASH_A}\n", encoding="utf-8")
    before = lock.read_bytes()
    install_response(monkeypatch, metadata(hashes=(HASH_A, HASH_B)))
    with pytest.raises(helper.LockError, match="incomplete or unexpected hash coverage"):
        helper.check(lock)
    assert lock.read_bytes() == before


def test_metadata_failure_does_not_partially_modify_multiple_locks(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("example-pkg==1.0\n", encoding="utf-8")
    second.write_text("missing-pkg==1.0\n", encoding="utf-8")
    originals = (first.read_bytes(), second.read_bytes())

    def fake_release_hashes(name: str, version: str) -> list[str]:
        if name == "missing-pkg":
            raise helper.LockError("mock missing release")
        return [HASH_A]

    monkeypatch.setattr(helper, "release_hashes", fake_release_hashes)
    with pytest.raises(helper.LockError, match="mock missing release"):
        run_helper(monkeypatch, str(first), str(second))
    assert (first.read_bytes(), second.read_bytes()) == originals


def test_atomic_replace_failure_rolls_back_prior_lock(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("example-pkg==1.0\n", encoding="utf-8")
    second.write_text("other-pkg==1.0\n", encoding="utf-8")
    originals = (first.read_bytes(), second.read_bytes())
    monkeypatch.setattr(helper, "release_hashes", lambda *_: [HASH_A])
    real_replace = helper.os.replace
    attempts = 0

    def fail_second_replace(source, destination):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise OSError("mock replacement failure")
        return real_replace(source, destination)

    monkeypatch.setattr(helper.os, "replace", fail_second_replace)
    with pytest.raises(OSError, match="mock replacement failure"):
        run_helper(monkeypatch, str(first), str(second))
    assert (first.read_bytes(), second.read_bytes()) == originals
