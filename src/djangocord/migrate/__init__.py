"""Opt-in rollback planning for Django 5.2 migration tests."""

from ._engine import Stats, accelerated, install, installed, uninstall

__all__ = ["Stats", "accelerated", "install", "installed", "uninstall"]
