"""Supported interpreter version checks for SARA AI startup."""

import sys


MINIMUM_PYTHON = (3, 11, 5)
MAXIMUM_PYTHON_EXCLUSIVE = (3, 12)


def ensure_supported_python(version_info=None) -> None:
    """Reject Python versions outside the supported 3.11.5+ line."""
    version = sys.version_info if version_info is None else version_info
    current = tuple(version[:3])
    if (
        tuple(version[:2]) != (3, 11)
        or current < MINIMUM_PYTHON
        or tuple(version[:2]) >= MAXIMUM_PYTHON_EXCLUSIVE
    ):
        found = ".".join(str(part) for part in current)
        raise RuntimeError(
            "SARA AI requires Python >=3.11.5,<3.12; Python 3.11.0–3.11.4 "
            f"and other minor versions are unsupported (found {found})."
        )
