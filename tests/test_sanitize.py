"""Tests for the installer sanitize module.

Verify that :program:`install.sh --sanitize` works on a minimal source
tree and that the generated copy contains no personal data leftovers.
"""
import os
import re
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "installer"))
import sanitize  # noqa: E402


@pytest.fixture
def target(tmp_path):
    return str(tmp_path / "public-copy")


@pytest.fixture
def source(tmp_path):
    """A minimal source tree with one text file."""
    root = tmp_path / "source"
    root.mkdir()
    (root / "README.md").write_text(
        "Example domain: example.com\nPrivate IP: 192.168.1.1\n",
        encoding="utf-8",
    )
    return str(root)


def test_sanitize_creates_copy(source, target):
    """Running --sanitize should succeed and produce a clean copy."""
    ret = sanitize.run(source_root=source, target=target)
    assert ret == 0, f"sanitize.run returned {ret}"
    assert os.path.isdir(target)
    assert os.path.isfile(os.path.join(target, "README.md"))
    assert os.path.isfile(os.path.join(target, "SHA256SUMS"))


def test_no_secrets_in_sanitized_copy(source, target):
    """The sanitized copy must not contain private IP ranges."""
    ret = sanitize.run(source_root=source, target=target)
    assert ret == 0

    leak_patterns = [
        r"\b192\.168\.\d+\.\d+\b",
        r"\b10\.\d+\.\d+\.\d+\b",
        r"\b172\.(1[6-9]|2\d|3[01])\.\d+\.\d+\b",
    ]

    for root, _, files in os.walk(target):
        for name in files:
            path = os.path.join(root, name)
            try:
                text = open(path, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            for pattern in leak_patterns:
                m = re.search(pattern, text)
                if m:
                    pytest.fail(
                        f"personal data {m.group()!r} in "
                        f"{os.path.relpath(path, target)} matching {pattern}"
                    )

