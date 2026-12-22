"""Tests for llvm-cov export ingestion and source region/branch matching."""

from __future__ import annotations

import pytest

from ipgo2propeller.coverage import (
    CoverageData,
    CoverageError,
    ProfileBranch,
    ProfileFunction,
    ProfileRegion,
    parse_coverage_export,
)


def make_payload() -> dict:
    return {
        "data": [
            {
                "functions": [
                    {
                        "name": "app.c:helper",
                        "count": 10,
                        "filenames": ["/src/app.c"],
                        "regions": [
                            [1, 0, 20, 2, 10, 0, 0, 0],  # outer function body
                            [5, 4, 5, 30, 7, 0, 0, 0],  # inner code region
                            [8, 1, 9, 3, 3, 0, 0, 1],  # non-code region
                        ],
                        "branches": [
                            [6, 3, 6, 12, 5, 2, 0, 0, 4],
                            [6, 20, 6, 28, 1, 9, 0, 0, 4],
                        ],
                    }
                ]
            }
        ]
    }


def test_parse_coverage_export():
    coverage = parse_coverage_export(make_payload())
    assert isinstance(coverage, CoverageData)
    assert len(coverage.functions) == 1
    func = coverage.functions[0]
    assert func.name == "app.c:helper"
    assert func.count == 10
    assert func.filenames == ["/src/app.c"]
    assert func.regions == [
        ProfileRegion(1, 0, 20, 2, 10, 0, 0, 0),
        ProfileRegion(5, 4, 5, 30, 7, 0, 0, 0),
        ProfileRegion(8, 1, 9, 3, 3, 0, 0, 1),
    ]
    assert func.branches == [
        ProfileBranch(6, 3, 6, 12, 5, 2, 0, 0, 4),
        ProfileBranch(6, 20, 6, 28, 1, 9, 0, 0, 4),
    ]
    assert func.branches[0].total == 7
    assert func.branches[1].total == 10
    assert func.primary_file_basename == "app.c"
    assert coverage.by_name()["app.c:helper"] == [func]


def test_parse_coverage_export_errors():
    with pytest.raises(CoverageError):
        parse_coverage_export({})
    with pytest.raises(CoverageError):
        parse_coverage_export({"data": "not-a-list"})
    assert parse_coverage_export({"data": []}).functions == []


def test_region_containment_and_spans():
    region = ProfileRegion(5, 4, 5, 30, 7, 0, 0, 0)
    assert region.line_span == 0
    assert region.col_span == 26
    assert region.contains(5, 4)
    assert region.contains(5, 30)
    assert region.contains(5, 17)
    assert not region.contains(5, 3)
    assert not region.contains(5, 31)
    assert not region.contains(4, 10)
    assert not region.contains(6, 10)
    assert region.contains(5, 0)  # unknown column matches any region on the line
    assert region.contains(99, 99, wildcard_col=True) is False

    multi = ProfileRegion(3, 10, 7, 5, 1, 0, 0, 0)
    assert multi.contains(3, 10)
    assert not multi.contains(3, 9)
    assert multi.contains(4, 0)
    assert multi.contains(7, 5)
    assert not multi.contains(7, 6)


def test_branch_containment():
    branch = ProfileBranch(6, 3, 6, 12, 5, 2, 0, 0, 4)
    assert branch.contains(6, 3)
    assert branch.contains(6, 12)
    assert not branch.contains(6, 2)
    assert not branch.contains(6, 13)
    assert branch.contains(6, 0)
    assert not branch.contains(7, 5)


def test_innermost_region_prefers_code_and_smallest_span():
    func = parse_coverage_export(make_payload()).functions[0]
    inner = func.innermost_region(5, 10)
    assert inner is not None and inner.count == 7
    # A position outside the inner region falls back to the enclosing body.
    outer = func.innermost_region(15, 1)
    assert outer is not None and outer.count == 10
    # Non-code regions are only returned when code_only=False.
    assert func.innermost_region(8, 2, code_only=True).count == 10
    assert func.innermost_region(8, 2, code_only=False).count == 3
    assert func.innermost_region(30, 1) is None
    # Position on the inner region's line but before its start column is still
    # inside the enclosing function body region.
    assert func.innermost_region(5, 1).count == 10
    # Outermost region helpers.
    assert func.region_at(5, 10).count == 7


def test_matched_branch_selection():
    func = parse_coverage_export(make_payload()).functions[0]
    assert len(func.branches_on_line(6)) == 2
    assert func.matched_branch(6, 8) == func.branches[0]
    assert func.matched_branch(6, 25) == func.branches[1]
    # Unknown column: largest total wins.
    assert func.matched_branch(6, 0) == func.branches[1]
    # Outside every branch span: nearest branch by start column.
    assert func.matched_branch(6, 40) == func.branches[1]
    assert func.matched_branch(5, 10) is None


def test_matched_branch_multiline_range():
    branch = ProfileBranch(6, 3, 8, 4, 5, 2, 0, 0, 4)
    func = ProfileFunction(
        name="f",
        count=7,
        filenames=["/src/x.c"],
        regions=[],
        branches=[branch],
    )
    assert func.matched_branch(7, 1) == branch
    assert func.matched_branch(9, 1) is None
    # Without regions the primary file falls back to the first filename.
    assert func.primary_file_basename == "x.c"
