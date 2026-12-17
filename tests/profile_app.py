"""Synthetic SQLite workload for process-level tests. No project settings required."""

import gc
import os
import unittest
import weakref

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        SECRET_KEY="isolated-example",
        TEST_RUNNER="djangocord.test.ProfileRunner",
        USE_TZ=True,
    )
django.setup()

from django.contrib.contenttypes.models import ContentType  # noqa: E402
from django.core.management import execute_from_command_line  # noqa: E402
from django.test import SimpleTestCase, TestCase, TransactionTestCase  # noqa: E402

from djangocord.test import FastTestCase  # noqa: E402


def _create(cls):
    return ContentType.objects.create(app_label="unique", model="do-not-print-fixture")


class Repeated(FastTestCase):
    if os.getenv("USE_SHARED"):
        shared_data = {"row": _create, "objects": lambda cls: [cls.row]}
    else:

        def setUp(self):
            self.row = _create(type(self))
            self.objects = [self.row]

    def test_read(self):
        self.assertEqual(self.row.model, "do-not-print-fixture")
        self.assertIs(self.objects[0], self.row)
        self.assertTrue(ContentType.objects.filter(pk=self.row.pk).exists())

    def test_delete(self):
        self.row.delete()

    def test_mutate(self):
        self.row.model = "changed"
        self.row.save()


class Shared(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.row = ContentType.objects.create(app_label="unique", model="do-not-print-fixture")

    def test_read(self):
        self.assertEqual(self.row.model, "do-not-print-fixture")

    def test_delete(self):
        self.row.delete()


class Plain(SimpleTestCase):
    def test_ok(self):
        pass

    @unittest.skip("intentional")
    def test_skipped(self):
        pass


class Transactional(TransactionTestCase):
    def setUp(self):
        self.row = ContentType.objects.create(app_label="unique", model="do-not-print-fixture")

    def test_read(self):
        self.assertEqual(self.row.model, "do-not-print-fixture")

    def test_delete(self):
        self.row.delete()


class Broken(TestCase):
    def test_failure(self):
        self.fail("deliberate fixture failure")


class Lifetime(unittest.TestCase):
    previous = []

    def check_previous(self):
        gc.collect()
        for ref in self.previous:
            self.assertIsNone(ref(), "a completed test is still live")
        self.previous.append(weakref.ref(self))

    test_first = test_second = test_third = check_previous


class Cleanup(unittest.TestCase):
    def run(self, result=None):
        try:
            return super().run(result)
        finally:
            self.assertNotIn("_callSetUp", vars(self))

    def setUp(self):
        if self._testMethodName == "test_setup_failure":
            self.fail("setup failed")

    def test_success(self):
        pass

    @unittest.skip("no setup")
    def test_skip(self):
        pass

    def test_setup_failure(self):
        self.fail("should not run")

    def test_exception(self):
        raise RuntimeError("body error")


class PlainSubtest(unittest.TestCase):
    def test_failure(self):
        with self.subTest(n=1):
            self.fail("subtest assertion")


class DjangoSubtest(SimpleTestCase):
    def test_failure(self):
        with self.subTest(n=1):
            self.fail("subtest assertion")


if __name__ == "__main__":
    execute_from_command_line()
