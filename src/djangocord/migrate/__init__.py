"""Opt-in planning for Django migration tests and fresh test databases."""

from djangocord import __version__ as __version__

from ._engine import accelerated, install, installed, uninstall
from ._stats import Stats

__all__ = ["Stats", "accelerated", "install", "installed", "uninstall"]
