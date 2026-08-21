"""Playwright imports with a lightweight fallback for pure-model tests."""

from __future__ import annotations

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
except ImportError:  # pragma: no cover - exercised only without Playwright
    PlaywrightError = Exception  # type: ignore[assignment,misc]
    PlaywrightTimeoutError = TimeoutError  # type: ignore[assignment,misc]

__all__ = ["PlaywrightError", "PlaywrightTimeoutError"]
