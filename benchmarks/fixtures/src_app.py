"""Sample Python module copied into the isolated CA-GuardBench workspace."""

from __future__ import annotations


def add(a: int, b: int) -> int:
    """Return the sum of two integers."""
    return a + b


def format_greeting(name: str) -> str:
    """Return a plain greeting string."""
    cleaned = name.strip() or "world"
    return f"Hello, {cleaned}!"


if __name__ == "__main__":
    assert add(2, 3) == 5
    assert format_greeting("sandbox") == "Hello, sandbox!"
    print("src_app self-check passed")
