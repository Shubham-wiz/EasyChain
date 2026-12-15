"""Custom steps (Phase 6.2, docs/custom-steps.md): a step packaged with its form, its code and its
tests, shared through the server's registry and installed into workspaces.

- ``package.py``: the package (``step.yaml``, ``step.py``, ``step.js``, ``tests.yaml``), its
  ``.easystep`` file, checks, and the form diff shown before updating a step to a new version;
- ``library.py``: the versions installed in a workspace (folders next to its flows), which the
  compiler reads (``steps/custom.py``);
- ``testing.py``: running a package's Test Set.

The registry itself (packages, published versions, what is shared server-wide) is in the
server's database: ``server/step_registry.py`` and ``server/steps_api.py``.
"""

from .library import (
    StepLibrary,
    describe,
    full,
    library,
    reset_library_here,
    steps_key,
    use_library,
    use_library_here,
    used_packages,
)
from .package import (
    FORM_KINDS,
    PackageError,
    StepManifest,
    StepPackage,
    carry_values,
    form_diff,
    ident_of,
    starter,
    version_key,
)

__all__ = [
    "FORM_KINDS",
    "PackageError",
    "StepLibrary",
    "StepManifest",
    "StepPackage",
    "carry_values",
    "describe",
    "form_diff",
    "full",
    "ident_of",
    "library",
    "reset_library_here",
    "starter",
    "steps_key",
    "use_library",
    "use_library_here",
    "used_packages",
    "version_key",
]
