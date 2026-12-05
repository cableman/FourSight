"""Automatic fixes, each producing a reviewable diff.

`fixes` is imported here because `register_fix` only runs when the module that defines a fix is imported.
"""

# ruff: noqa: F401 — imported for the registration side effect, not for use here.
from foursight.fix import fixes
