"""Convert LLVM instrumentation PGO profiles into Propeller FREQUENCIES_PROTO data.

The package reads a merged LLVM instrumentation profile (``.profdata`` plus the
coverage mapping embedded in the instrumented binary), cross-references it with
the target ELF's ``.llvm_bb_addr_map`` section and DWARF line table, and emits a
binary ``BranchFrequenciesProto`` (``propeller/branch_frequencies.proto``) that
``generate_propeller_profiles --profile_type=FREQUENCIES_PROTO`` can consume.
"""

__version__ = "0.1.0"

from .model import BranchFrequencies, NotTakenBranch, TakenBranch  # noqa: F401
