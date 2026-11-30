"""labnote - provenance-tracked lab data vault.

Every raw file is stored immutably (hashed, read-only) and every derived
artifact (processed data, figure, conclusion) records which nodes it came
from, so any final result can be traced back to the original instrument
output.
"""

__version__ = "0.1.0"

from .core import Vault, Node, NODE_TYPES, ASSAYS  # noqa: F401
