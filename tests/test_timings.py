import unittest

from djangocord._native import rank


class TestTimings(unittest.TestCase):
    def test_groups_and_orders_by_class(self):
        self.assertEqual(
            rank(
                "1.5s test_a (app.X.test_a)\n2.0s test_z (app.Y.test_z)\n1.1s test_b (app.X.test_b)"
            ),
            [("app.X", 2, 2.6), ("app.Y", 1, 2.0)],
        )
