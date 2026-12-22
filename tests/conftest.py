"""Shared pytest fixtures for the ipgo2propeller test-suite."""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(scope="session")
def fixture_elf_path() -> Path:
    return FIXTURES / "fixture.elf"


@pytest.fixture(scope="session")
def fixture_cov_json_path(tmp_path_factory) -> Path:
    """Decompress the committed coverage JSON into a temporary file."""
    out = tmp_path_factory.mktemp("cov") / "fixture_cov.json"
    with gzip.open(FIXTURES / "fixture_cov.json.gz", "rb") as src:
        out.write_bytes(src.read())
    return out


@pytest.fixture(scope="session")
def fixture_cov_payload() -> dict:
    with gzip.open(FIXTURES / "fixture_cov.json.gz", "rt", encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture(scope="session")
def fixture_coverage(fixture_cov_payload):
    from ipgo2propeller.coverage import parse_coverage_export

    return parse_coverage_export(fixture_cov_payload)


@pytest.fixture(scope="session")
def fixture_elf(fixture_elf_path):
    from ipgo2propeller.elf import ElfImage

    return ElfImage(str(fixture_elf_path))
