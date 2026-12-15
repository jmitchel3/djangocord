"""Adapt the project's configured DiscoverRunner for the DjangoCord CLI only."""

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test.runner import DiscoverRunner, ParallelTestSuite
from django.test.utils import get_runner

from .runner import FastMixin

if settings.TEST_RUNNER == "djangocord.test.auto.Runner":
    raise ImproperlyConfigured("Use djangocord.test.FastRunner in TEST_RUNNER.")

_project = get_runner(settings)
if not isinstance(_project, type) or not issubclass(_project, DiscoverRunner):
    raise ImproperlyConfigured("DjangoCord requires a DiscoverRunner subclass.")
if issubclass(_project, FastMixin):
    Runner = _project
elif _project.parallel_test_suite is not ParallelTestSuite:
    raise ImproperlyConfigured(
        "DjangoCord cannot replace a custom parallel test suite. "
        "Use the project's regular test command."
    )
else:

    class Runner(FastMixin, _project):
        """Keep the project's discovery, environment, system checks and test database hooks."""
