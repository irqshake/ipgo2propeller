"""Ingest LLVM instrumentation profile data through ``llvm-cov export``.

``llvm-cov export -instr-profile=<merged.profdata> <instrumented-binary>``
produces JSON that maps every frontend instrumentation counter back to source
regions and branches.  That source-level view is the bridge between the
compiler-space i-PGO counters and the machine basic blocks of the target ELF.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Optional

from .model import basename_of


class CoverageError(RuntimeError):
    pass


@dataclass(frozen=True)
class ProfileRegion:
    line_start: int
    col_start: int
    line_end: int
    col_end: int
    count: int
    file_id: int
    expanded_file_id: int
    kind: int

    @property
    def line_span(self) -> int:
        return self.line_end - self.line_start

    @property
    def col_span(self) -> int:
        if self.line_end == self.line_start:
            return max(0, self.col_end - self.col_start)
        return self.col_end

    def contains(self, line: int, col: int, wildcard_col: bool = False) -> bool:
        """Whether source position ``(line, col)`` lies inside this region."""
        if line <= 0:
            return False
        if line < self.line_start or line > self.line_end:
            return False
        if col == 0 or wildcard_col:
            return True
        if line == self.line_start and col < self.col_start:
            return False
        if line == self.line_end and col > self.col_end:
            return False
        return True

    def contains_line(self, line: int) -> bool:
        return self.line_start <= line <= self.line_end


@dataclass(frozen=True)
class ProfileBranch:
    line_start: int
    col_start: int
    line_end: int
    col_end: int
    true_count: int
    false_count: int
    file_id: int
    expanded_file_id: int
    kind: int

    @property
    def total(self) -> int:
        return self.true_count + self.false_count

    def contains(self, line: int, col: int, wildcard_col: bool = False) -> bool:
        if line <= 0:
            return False
        if line < self.line_start or line > self.line_end:
            return False
        if col == 0 or wildcard_col:
            return True
        if line == self.line_start and col < self.col_start:
            return False
        if line == self.line_end and col > self.col_end:
            return False
        return True


@dataclass
class ProfileFunction:
    name: str
    count: int
    filenames: list[str]
    regions: list[ProfileRegion] = field(default_factory=list)
    branches: list[ProfileBranch] = field(default_factory=list)

    @property
    def primary_file_basename(self) -> str:
        """Basename of the file holding the function's body region."""
        if not self.filenames:
            return ""
        # The outermost region (largest line span) starts at the function
        # signature and points at the real source file.
        code_regions = [r for r in self.regions if r.kind == 0]
        candidates = code_regions or self.regions
        if candidates:
            outer = max(
                candidates,
                key=lambda r: (r.line_span, r.line_end - r.line_start, r.line_end),
            )
            if 0 <= outer.file_id < len(self.filenames):
                return basename_of(self.filenames[outer.file_id])
        return basename_of(self.filenames[0])

    def innermost_region(
        self,
        line: int,
        col: int,
        *,
        code_only: bool = True,
        wildcard_col: bool = False,
    ) -> Optional[ProfileRegion]:
        """Smallest region containing ``(line, col)``.

        ``col == 0`` (or ``wildcard_col=True``) treats the column as unknown
        and matches any region covering the line.
        """
        best: Optional[ProfileRegion] = None
        best_key = None
        for region in self.regions:
            if code_only and region.kind != 0:
                continue
            if not region.contains(line, col, wildcard_col=wildcard_col):
                continue
            # Prefer smaller spans, then regions that start on the line
            # itself (more specific), then lower kind ids.
            key = (
                region.line_span,
                region.col_span,
                region.line_start != line,
                region.kind,
                -region.col_start,
            )
            if best_key is None or key < best_key:
                best = region
                best_key = key
        return best

    def region_at(self, line: int, col: int) -> Optional[ProfileRegion]:
        return self.innermost_region(line, col, code_only=True)

    def branches_on_line(self, line: int, file_basename: Optional[str] = None) -> list[ProfileBranch]:
        result = []
        for branch in self.branches:
            if branch.line_start <= line <= branch.line_end:
                result.append(branch)
        return result

    def matched_branch(
        self, line: int, col: int, file_basename: Optional[str] = None
    ) -> Optional[ProfileBranch]:
        """Best branch record for a machine conditional branch location."""
        if line <= 0:
            return None
        same_line = [b for b in self.branches if b.line_start == line]
        if not same_line:
            same_line = [
                b for b in self.branches if b.line_start <= line <= b.line_end
            ]
        if not same_line:
            return None
        if len(same_line) == 1:
            return same_line[0]

        # Multiple branches on one line: prefer one whose source span contains
        # the machine column, then the nearest one.
        if col > 0:
            containing = [b for b in same_line if b.contains(line, col)]
            if containing:
                return min(containing, key=lambda b: (b.col_end - b.col_start))
            return min(
                same_line,
                key=lambda b: (
                    abs(b.col_start - col),
                    -b.total,
                    b.col_start,
                ),
            )
        # Column unknown (often 0): prefer the branch with the largest total
        # count, then the leftmost one.
        return max(same_line, key=lambda b: (b.total, -b.col_start))


@dataclass
class CoverageData:
    functions: list[ProfileFunction] = field(default_factory=list)

    def by_name(self) -> dict[str, list[ProfileFunction]]:
        result: dict[str, list[ProfileFunction]] = {}
        for func in self.functions:
            result.setdefault(func.name, []).append(func)
        return result


def parse_coverage_export(payload: dict) -> CoverageData:
    """Parse the JSON object emitted by ``llvm-cov export``."""
    data = payload.get("data")
    if not isinstance(data, list):
        raise CoverageError("llvm-cov export JSON has no 'data' array")
    functions: list[ProfileFunction] = []
    for entry in data:
        for raw in entry.get("functions", []):
            regions = [ProfileRegion(*r[:8]) for r in raw.get("regions", [])]
            # Branch records carry 9 fields: start/end line+column, true and
            # false counts, file id, expanded file id, and kind.
            branches = [ProfileBranch(*b[:9]) for b in raw.get("branches", [])]
            functions.append(
                ProfileFunction(
                    name=str(raw.get("name", "")),
                    count=int(raw.get("count", 0)),
                    filenames=[str(f) for f in raw.get("filenames", [])],
                    regions=regions,
                    branches=branches,
                )
            )
    return CoverageData(functions=functions)


def load_coverage_json_file(path: str) -> CoverageData:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise CoverageError(f"cannot read coverage JSON {path}: {exc}") from exc
    return parse_coverage_export(payload)


def export_coverage_json(
    profile: str,
    cov_binary: str,
    llvm_cov: Optional[str] = None,
    extra_args: Optional[list[str]] = None,
) -> dict:
    """Run ``llvm-cov export`` and return the parsed JSON object."""
    exe = llvm_cov or shutil.which("llvm-cov")
    if not exe:
        raise CoverageError(
            "llvm-cov not found; pass --llvm-cov /path/to/llvm-cov or --cov-json"
        )
    cmd = [
        exe,
        "export",
        f"-instr-profile={profile}",
        *([] if not extra_args else extra_args),
        cov_binary,
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
    except OSError as exc:
        raise CoverageError(f"failed to run {exe}: {exc}") from exc
    if proc.returncode != 0:
        raise CoverageError(
            "llvm-cov export failed "
            f"(exit {proc.returncode}):\n{proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise CoverageError(f"llvm-cov export produced invalid JSON: {exc}") from exc


def export_coverage(
    profile: str,
    cov_binary: str,
    llvm_cov: Optional[str] = None,
    extra_args: Optional[list[str]] = None,
) -> CoverageData:
    return parse_coverage_export(
        export_coverage_json(profile, cov_binary, llvm_cov, extra_args)
    )
