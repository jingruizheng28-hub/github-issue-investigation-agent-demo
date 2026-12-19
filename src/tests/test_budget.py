import unittest
from dataclasses import asdict
from unittest.mock import Mock

from agent import BudgetConfig, BudgetState


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock(return_value=10.0)
        self.budget = BudgetState(clock=self.clock)

    def assert_slots(self, available, reserved, consumed):
        b = self.budget
        actual = (b.available_test_slots, b.reserved_test_slots, b.consumed_test_runs)
        self.assertEqual(actual, (available, reserved, consumed))
        self.assertEqual(sum(actual), b.config.max_test_runs)

    def test_config(self):
        self.assertEqual(asdict(BudgetConfig()), {
            "task_timeout_seconds": 120,
            "finalization_reserve_seconds": 20,
            "test_timeout_seconds": 15,
            "max_test_runs": 2,
            "max_tool_output_chars": 4000,
            "model_timeout_seconds": 30,
            "max_model_calls": 8,
            "input_token_target": 40000,
            "max_output_tokens": 1500,
        })

    def test_deadline(self):
        b = self.budget
        self.assert_slots(2, 0, 0)
        self.assertEqual(b.started_monotonic, 10)
        self.assertEqual(b.remaining_seconds(), 120)
        self.assertEqual(b.usable_seconds(), 100)
        self.assertEqual(b.effective_test_timeout(), 15)
        for now, remaining in [(60, 70), (129, 1), (130, 0), (131, 0)]:
            self.clock.return_value = now
            self.assertEqual(b.remaining_seconds(), remaining)
            self.assertEqual(b.deadline_monotonic, 130)
            self.assertEqual(b.is_expired(), now >= 130)
            self.assertEqual(b.usable_seconds(), max(0, remaining - 20))

    def test_reserve_boundary(self):
        for remaining, expected in [(36, 15), (35, 15), (30, 10), (21, 1),
                                    (20.9, 0), (20, 0), (1, 0)]:
            with self.subTest(remaining=remaining):
                self.clock.return_value = 130 - remaining
                timeout = self.budget.effective_test_timeout()
                self.assertIs(type(timeout), int)
                self.assertEqual(timeout, expected)
                self.assertFalse(self.budget.is_expired())
                self.assertEqual(self.budget.reserve_test_slot(), expected > 0)
                if expected:
                    self.budget.settle_test_slot(started=False)
                self.assert_slots(2, 0, 0)

    def test_sequential_reservation_and_release(self):
        self.assertTrue(self.budget.reserve_test_slot())
        self.assert_slots(1, 1, 0)
        self.assertFalse(self.budget.reserve_test_slot())
        self.assert_slots(1, 1, 0)
        self.budget.settle_test_slot(started=False)
        self.assert_slots(2, 0, 0)

    def test_started_groups_exhaust_quota(self):
        for used in range(2):
            self.assertTrue(self.budget.reserve_test_slot())
            self.assert_slots(1 - used, 1, used)
            self.budget.settle_test_slot(started=True)
            self.assert_slots(1 - used, 0, used + 1)
        self.assertFalse(self.budget.reserve_test_slot())
        self.assert_slots(0, 0, 2)

    def test_invalid_settlement(self):
        with self.assertRaises(RuntimeError):
            self.budget.settle_test_slot(started=True)
        self.assert_slots(2, 0, 0)
        self.assertTrue(self.budget.reserve_test_slot())
        self.budget.settle_test_slot(started=True)
        with self.assertRaises(RuntimeError):
            self.budget.settle_test_slot(started=True)
        self.assert_slots(1, 0, 1)

    def test_late_settlement(self):
        self.assertTrue(self.budget.reserve_test_slot())
        self.clock.return_value = 131
        self.assertTrue(self.budget.is_expired())
        self.assertEqual(self.budget.effective_test_timeout(), 0)
        self.budget.settle_test_slot(started=True)
        self.assert_slots(1, 0, 1)
        self.assertFalse(self.budget.reserve_test_slot())
        self.assert_slots(1, 0, 1)

    def test_isolation(self):
        self.clock.return_value = 50
        other = BudgetState(clock=self.clock)
        self.assertTrue(other.reserve_test_slot())
        self.assert_slots(2, 0, 0)
        other.settle_test_slot(started=True)
        self.assert_slots(2, 0, 0)
        self.assertEqual(other.available_test_slots, 1)
        self.clock.return_value = 130
        self.assertTrue(self.budget.is_expired())
        self.assertEqual(other.remaining_seconds(), 40)
