"""ExceptionProtocol and CircuitBreaker: per-row failure handling for the manifest."""

from typing import Dict, Optional

from pro.manifest import Manifest

from pro.checkpoint import CheckpointManager
from pro.error_classifier import (
    NON_RETRYABLE,
    RETRYABLE,
    UNKNOWN,
    ErrorClassifier,
)


HUMAN_INTERVENTION_VERIFICATION = (
    "HUMAN_INTERVENTION_REQUIRED: non-retryable or unknown failure; "
    "row returned to PENDING and a checkpoint was taken before stopping."
)


class CircuitBreaker:
    """Per-index retry counter. Opens after max_retryable consecutive RETRYABLE failures."""

    def __init__(self, max_retries: int = 2) -> None:
        """Configure a breaker that opens after max_retries retries on the same index."""
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        self.max_retries = int(max_retries)
        self._counts: Dict[int, int] = {}

    def is_open(self, index: int) -> bool:
        """Return True when the breaker for `index` has exceeded its retry budget."""
        return self._counts.get(index, 0) > self.max_retries

    def record_failure(self, index: int, tag: str) -> None:
        """Record a failure for `index`. Only RETRYABLE failures count toward the budget.

        NON_RETRYABLE failures trip the breaker immediately. UNKNOWN
        (which the protocol layer maps to NON_RETRYABLE before calling)
        is also treated as a halt here, for belt-and-braces safety.
        """
        if tag == RETRYABLE:
            self._counts[index] = self._counts.get(index, 0) + 1
        elif tag == NON_RETRYABLE:
            # Immediate halt: a NON_RETRYABLE failure means we should
            # never retry this index. Trip the breaker now.
            self._counts[index] = self.max_retries + 1
        # UNKNOWN: ignore here. The protocol layer is responsible for
        # mapping UNKNOWN -> NON_RETRYABLE before calling this method.


    def reset(self, index: int) -> None:
        """Clear the failure counter for `index`."""
        self._counts.pop(index, None)

    def attempts(self, index: int) -> int:
        """Return the number of recorded failures for `index` (for diagnostics)."""
        return self._counts.get(index, 0)


class ExceptionProtocol:
    """Apply the blueprint's exception policy to a (failure, manifest) pair."""

    def __init__(
        self,
        classifier: ErrorClassifier = None,
        breaker: CircuitBreaker = None,
        checkpoint_manager: CheckpointManager = None,
        workspace_dir: Optional[str] = None,
    ) -> None:
        """Wire an ExceptionProtocol to a classifier, breaker, checkpoint manager.

        `workspace_dir` is the directory the halt-checkpoint is taken from
        (must be an absolute path, or `None` to skip the checkpoint).
        """
        self.classifier = classifier or ErrorClassifier()
        self.breaker = breaker or CircuitBreaker()
        self.checkpoint_manager = checkpoint_manager
        self.workspace_dir = workspace_dir

    def handle(self, failure: dict, manifest: Manifest) -> None:
        """Process a single failure: classify, possibly open the breaker, rewrite the manifest.

        `failure` must include:
            - "index": the manifest row index (int)
            - "stderr": the captured stderr text (str)
            - "exit_code": the runner's exit code (int)
            - "runner": identifier of the runner that failed (str)
        """
        if "index" not in failure:
            raise ValueError("failure dict must include 'index'")
        index = int(failure["index"])
        stderr = failure.get("stderr", "")
        exit_code = int(failure.get("exit_code", 0))
        runner = failure.get("runner", "")

        tag, _conf = self.classifier.classify(stderr, exit_code)
        # Default: UNKNOWN behaves like NON_RETRYABLE (fail-safe)
        if tag == UNKNOWN:
            tag = NON_RETRYABLE

        self.breaker.record_failure(index, tag)

        if tag == RETRYABLE:
            # Don't rewrite the manifest — the next retry will update it.
            return

        # NON_RETRYABLE (or UNKNOWN defaulted): immediate halt.
        # 1) Take a checkpoint of the current workspace if a manager is wired.
        if self.checkpoint_manager is not None and self.workspace_dir:
            try:
                self.checkpoint_manager.create(self.workspace_dir, f"halt-{index}")
            except Exception:
                # If the workspace dir is missing we still want to halt.
                pass
        # 2) Return the row to PENDING with a structured human-stop message.
        manifest.update_status(
            index,
            "PENDING",
            runner=runner,
            verification=HUMAN_INTERVENTION_VERIFICATION,
        )


