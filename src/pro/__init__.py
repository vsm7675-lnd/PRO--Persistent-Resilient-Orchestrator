"""PRO: crash-proof, manifest-driven orchestration for sandboxed tasks.

Top-level re-exports — everything the public API guarantees is importable
from `pro` (or `pro.X`) without reaching into a submodule. The rule of
thumb: if a class/function is part of the user-facing contract (CLI
commands, library embedding, public docs), it lives here. Internal
helpers (file locks, telemetry backends, etc.) stay in their own
modules and are NOT re-exported.

A handful of submodules are imported LAZILY (see `_LAZY_EXPORTS`
below): they pull in third-party packages (e.g. `tiktoken`) that the
test suite monkey-patches at runtime. Eagerly importing them at
package-load time would defeat the monkey-patch, so we use the
PEP 562 module-level `__getattr__` to defer the import to first use.
"""

from typing import Any

# ---------------------------------------------------------------- version
__version__ = "0.1.0"


# ----------------------------------------------------------- configuration
# -------------------------------------------------------------- checkpoints
from pro.checkpoint import CheckpointError, CheckpointManager
from pro.config import (
    LLMConfig,
    ProConfig,
    SandboxConfig,
    TokenConfig,
    load_config,
)

# ---------------------------------------------------------- state + recovery
from pro.database import SQLiteStateStore
from pro.error_classifier import (
    NON_RETRYABLE,
    RETRYABLE,
    UNKNOWN,
    ErrorClassifier,
)

# --------------------------------------------------- exception + classifier
from pro.exceptions import (
    HUMAN_INTERVENTION_VERIFICATION,
    CircuitBreaker,
    ExceptionProtocol,
)

# --------------------------------------------------------------- core types
from pro.manifest import Manifest
from pro.referee_recovery import HumanInterventionRequired, RefereeRecovery

# ----------------------------------------------------------------- runner
from pro.runner import RunnerError, RunnerManager

# --------------------------------------------------------------- secrets
from pro.secrets import SecretsError, scrub_dict
from pro.secrets import load as load_secret

# -------------------------------------------------------------- security
from pro.security import DEFAULT as DEFAULT_SECURITY_PROFILE
from pro.security import SecurityProfile
from pro.state_store import StateStore

# ----------------------------------------------------------------- cli (lazy)
_cli_main = None


def cli_main():
    """Lazy import wrapper so importing `pro` does not pull in argparse/asyncio."""
    global _cli_main
    if _cli_main is None:
        from pro.cli import main as _main

        _cli_main = _main
    return _cli_main


# -------------------------------------------------------- process reaping
# ----------------------------------------------------------------- atomic
from pro.atomic_fs import atomic_append, atomic_write, safe_read  # noqa: E402

# ----------------------------------------------------------------- plan
from pro.blueprint import Blueprint  # noqa: E402
from pro.reaper import ProcessReaper  # noqa: E402

# -------------------------------------------------------------- telemetry
from pro.telemetry import Telemetry, get_default, log_event  # noqa: E402

# ---------------------------------------------------------- lazy re-exports
# These modules pull in heavy third-party packages. We expose them
# via module-level `__getattr__` so that *referencing* `pro.TokenClamp`
# (for example) triggers the import — but merely IMPORTING `pro`
# does not. This preserves the test suite's ability to monkey-patch
# `sys.modules['tiktoken']` before any test body runs.
_LAZY_EXPORTS = {
    # attribute name : (module path, attribute name in that module)
    "TokenBudgetExceeded": ("pro.token_clamp", "TokenBudgetExceeded"),
    "TokenClamp": ("pro.token_clamp", "TokenClamp"),
}


def __getattr__(name: str) -> Any:
    """PEP 562 lazy attribute access for heavy/optional submodules."""
    if name in _LAZY_EXPORTS:
        import importlib

        mod_path, attr = _LAZY_EXPORTS[name]
        mod = importlib.import_module(mod_path)
        value = getattr(mod, attr)
        # Cache it so subsequent attribute lookups skip the import.
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    """Make `dir(pro)` show the lazy exports too."""
    return sorted(list(globals().keys()) + list(_LAZY_EXPORTS.keys()))


__all__ = [
    # version
    "__version__",
    # config
    "LLMConfig",
    "ProConfig",
    "SandboxConfig",
    "TokenConfig",
    "load_config",
    # core
    "Manifest",
    # runner
    "RunnerError",
    "RunnerManager",
    # security
    "DEFAULT_SECURITY_PROFILE",
    "SecurityProfile",
    # state
    "SQLiteStateStore",
    "StateStore",
    "HumanInterventionRequired",
    "RefereeRecovery",
    # exception protocol
    "HUMAN_INTERVENTION_VERIFICATION",
    "CircuitBreaker",
    "ExceptionProtocol",
    "NON_RETRYABLE",
    "RETRYABLE",
    "UNKNOWN",
    "ErrorClassifier",
    # checkpoints
    "CheckpointError",
    "CheckpointManager",
    # tokens (lazy)
    "TokenBudgetExceeded",
    "TokenClamp",
    # secrets
    "SecretsError",
    "load_secret",
    "scrub_dict",
    # cli
    "cli_main",
    # reaper
    "ProcessReaper",
    # telemetry
    "Telemetry",
    "get_default",
    "log_event",
    # atomic fs
    "atomic_append",
    "atomic_write",
    "safe_read",
    # plan
    "Blueprint",
]
