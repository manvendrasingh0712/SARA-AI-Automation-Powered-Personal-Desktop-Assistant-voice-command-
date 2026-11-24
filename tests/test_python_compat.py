"""The app's declared Python support range is enforced at startup."""

import pytest

from sara.core.python_compat import ensure_supported_python


@pytest.mark.parametrize("version", [(3, 11, 0), (3, 11, 4)])
def test_rejects_python_311_below_patch_minimum(version):
    with pytest.raises(RuntimeError, match=r"requires Python >=3\.11\.5,<3\.12"):
        ensure_supported_python(version)


@pytest.mark.parametrize("version", [(3, 11, 5), (3, 11, 9)])
def test_accepts_supported_python_311(version):
    ensure_supported_python(version)


@pytest.mark.parametrize("version", [(3, 10, 99), (3, 12, 0), (3, 13, 0)])
def test_rejects_other_python_minor_versions(version):
    with pytest.raises(RuntimeError, match=r"requires Python >=3\.11\.5,<3\.12"):
        ensure_supported_python(version)
