"""Explicit, class-scoped factories backed by Django's own isolation mechanism."""

from django.test import TestCase


class FastTestCase(TestCase):
    """Build each declared factory once per class on transactional databases.

    Factories receive the test class and may refer to earlier declarations.
    TestCase.setUpTestData gives each test isolated copies of these records.
    Keep clients, mocks, mutable external state and login in setUp.
    """

    shared_data = {}

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        for name, factory in cls.shared_data.items():
            if (
                not isinstance(name, str)
                or not name.isidentifier()
                or name.startswith(("_", "test"))
                or name in {"client", "async_client"}
                or hasattr(cls, name)
            ):
                raise TypeError(f"Unsafe or conflicting shared_data attribute: {name!r}")
            if not callable(factory):
                raise TypeError(f"shared_data[{name!r}] must be a factory accepting the class")

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for name, factory in cls.shared_data.items():
            setattr(cls, name, factory(cls))
