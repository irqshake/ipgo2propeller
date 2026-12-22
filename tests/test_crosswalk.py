"""Unit tests for crosswalk helpers (apportionment, name matching)."""

from __future__ import annotations

import pytest

from ipgo2propeller.coverage import (
    CoverageData,
    ProfileFunction,
    ProfileRegion,
)
from ipgo2propeller.crosswalk import (
    ConversionStats,
    _coverage_name_candidates,
    _hamilton,
    _round_fraction,
    _strip_uniq,
    match_profile_functions,
)


class TestHamilton:
    def test_basic_apportionment(self):
        # Total 10 over three equal weights: one remainder slot goes to the
        # lowest index after the tie-breaks.
        assert _hamilton(10, [1, 1, 1]) == [4, 3, 3]

    def test_exact_proportions(self):
        assert _hamilton(100, [70, 20, 10]) == [70, 20, 10]
        assert _hamilton(10, [3, 7]) == [3, 7]
        assert _hamilton(0, [1, 2]) == [0, 0]

    def test_degenerate_inputs(self):
        assert _hamilton(10, []) == []
        assert _hamilton(10, [0, 0]) == [0, 0]
        assert _hamilton(-5, [1, 2]) == [0, 0]
        assert _hamilton(7, [1, 2]) == [2, 5]

    @pytest.mark.parametrize(
        "total, weights",
        [
            (1, [1, 1, 1]),
            (7, [1, 2, 3]),
            (1000, [1, 1, 998]),
            (12345, [0, 5, 17, 0, 42]),
            (99, [4, 4, 4, 4]),
        ],
    )
    def test_sum_is_preserved(self, total, weights):
        result = _hamilton(total, weights)
        assert len(result) == len(weights)
        assert sum(result) == total
        assert all(isinstance(part, int) and part >= 0 for part in result)
        for part, weight in zip(result, weights):
            if weight == 0:
                assert part == 0


class TestRoundFraction:
    def test_rounding(self):
        assert _round_fraction(10, 1, 3) == 3
        assert _round_fraction(10, 2, 3) == 7
        assert _round_fraction(2, 1, 1) == 2
        assert _round_fraction(0, 1, 2) == 0
        assert _round_fraction(10, 1, 0) == 0

    def test_stays_within_bounds(self):
        for count in range(0, 20):
            for numerator in range(0, 10):
                value = _round_fraction(count, numerator, 9)
                assert 0 <= value <= count


class TestNameMatching:
    def test_strip_uniq(self):
        assert _strip_uniq("foo") == "foo"
        assert _strip_uniq("foo.__uniq.12345") == "foo"
        assert _strip_uniq("_ZL8handle_dj.__uniq.84776516659094658190596874242915387099") == "_ZL8handle_dj"

    def test_coverage_name_candidates(self):
        assert _coverage_name_candidates("run_workload") == ["run_workload"]
        # Local-linkage functions are reported as "<file>:<symbol>".
        assert _coverage_name_candidates("fixture.c:_ZL4fooj") == [
            "fixture.c:_ZL4fooj",
            "_ZL4fooj",
        ]
        # The unique-linkage suffix is stripped as an additional fallback.
        candidates = _coverage_name_candidates("fixture.c:_ZL4fooj.__uniq.42")
        assert candidates == [
            "fixture.c:_ZL4fooj.__uniq.42",
            "_ZL4fooj.__uniq.42",
            "fixture.c:_ZL4fooj",
            "_ZL4fooj",
        ]


class _Row:
    def __init__(self, file_basename: str) -> None:
        self.file_basename = file_basename


class _Func:
    def __init__(self, address: int) -> None:
        self.address = address


class _FakeImage:
    def __init__(self, functions, files):
        self.bb_addr_map = [_Func(address) for address, _ in functions]
        self._names = dict(functions)
        self._files = files

    def function_name_at(self, address):
        return self._names.get(address)

    def row_for_address(self, address):
        basename = self._files.get(address)
        return _Row(basename) if basename else None


def make_profile(name: str, filename: str = "/src/a.c", count: int = 5) -> ProfileFunction:
    return ProfileFunction(
        name=name,
        count=count,
        filenames=[filename],
        regions=[ProfileRegion(1, 0, 10, 1, count, 0, 0, 0)],
    )


def make_fake_image() -> _FakeImage:
    functions = [
        (0x1000, "run_workload"),
        (0x2000, "_ZL3fooi.__uniq.111"),
        (0x3000, "_ZL3fooi.__uniq.222"),
        (0x4000, "orphan"),
    ]
    files = {
        0x1000: "bench.c",
        0x2000: "a.c",
        0x3000: "b.c",
        0x4000: "c.c",
    }
    return _FakeImage(functions, files)


def test_match_profile_functions_variants():
    image = make_fake_image()
    pf_run = make_profile("run_workload", "/src/bench.c")
    pf_a = make_profile("a.c:_ZL3fooi", "/src/a.c")
    pf_b = make_profile("_ZL3fooi.__uniq.222", "/src/unrelated.c")
    pf_missing = make_profile("does_not_exist", "/src/x.c")
    stats = ConversionStats()

    matched = match_profile_functions(
        image,
        CoverageData(functions=[pf_run, pf_a, pf_b, pf_missing]),
        stats,
    )
    assert matched == {0: pf_run, 1: pf_a, 2: pf_b}
    assert stats.profile_functions_unused == 1


def test_match_profile_functions_duplicate_names_use_file_and_remaining_slots():
    image = make_fake_image()
    first = make_profile("_ZL3fooi", "/src/a.c")
    second = make_profile("_ZL3fooi", "/src/b.c")
    stats = ConversionStats()
    matched = match_profile_functions(
        image, CoverageData(functions=[first, second]), stats
    )
    assert matched == {1: first, 2: second}
    assert stats.profile_functions_unused == 0


def test_match_profile_functions_does_not_reuse_one_elf_function():
    image = make_fake_image()
    # The first profile claims 0x3000 via its exact unique name; the second
    # profile can only fall back to the other function with the same stem.
    exact = make_profile("_ZL3fooi.__uniq.222", "/src/b.c")
    fallback = make_profile("b.c:_ZL3fooi", "/src/b.c")
    stats = ConversionStats()
    matched = match_profile_functions(
        image, CoverageData(functions=[exact, fallback]), stats
    )
    assert matched == {2: exact, 1: fallback}
