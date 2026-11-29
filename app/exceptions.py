"""Core exceptions for Shorts Studio pipeline."""


class PipelineError(Exception):
    """Raised when a pipeline step fails, encounters unrecoverable data errors, or invariants are violated."""
    pass
