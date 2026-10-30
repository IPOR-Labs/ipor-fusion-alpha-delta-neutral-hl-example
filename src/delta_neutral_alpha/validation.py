"""Argument checks shared by the EVM and the Core side; no project imports."""


def require_plain_int(name: str, value: object) -> None:
    """Reject a float (or a bool) where an integer is meant.

    Neither fails on its own: a float `3.0` passes every range check, and a
    bool is an `int` to `isinstance`, so either would travel on as a
    plausible integer."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{name} must be a plain int; got {value!r}")
