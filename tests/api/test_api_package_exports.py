"""Tests for the lazy `basic_memory.api` package export."""

import sys

import pytest
from fastapi import FastAPI

import basic_memory.api


def test_app_export_imports_and_caches_the_fastapi_application(monkeypatch):
    """`from basic_memory.api import app` builds the app on first access, then reuses it."""
    # Trigger: the test session already imported basic_memory.api.app, binding the name.
    # Why: without dropping it, the lazy branch would never run and stay uncovered.
    # Outcome: the package attribute is resolved again through __getattr__.
    monkeypatch.delattr(basic_memory.api, "app", raising=False)

    from basic_memory.api import app

    assert isinstance(app, FastAPI)
    assert basic_memory.api.app is app
    assert "basic_memory.api.v2.routers" in sys.modules


def test_package_rejects_unknown_attributes():
    with pytest.raises(AttributeError):
        basic_memory.api.not_a_name
