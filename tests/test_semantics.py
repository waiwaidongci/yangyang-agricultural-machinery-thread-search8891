from decimal import Decimal
import unittest

from service.domain import semantics


def drawing(identity, **values):
    raw = {'scope': 'field', 'system': 'metric', 'hand': 'right', 'pitch': '1.5', 'diameter': '18',
           'starts': 2, 'lead': '3', 'tolerance': '0.03', 'drawing': 'Plow drawing 33'}
    return dict(semantics.clean(raw | values), id=identity)


class ThreadForms(unittest.TestCase):
    def test_us_pitch_converts_from_threads_per_inch(self):
        self.assertEqual(semantics.pitch_mm('20', 'tpi'), Decimal('1.27'))
        self.assertEqual(semantics.mm('0.5', 'in', 'diameter'), Decimal('12.70'))

    def test_equal_measurements_preserve_differing_thread_standards(self):
        query = semantics.query({'scope': 'field', 'diameter': '18', 'pitch': '1.50'})
        response = semantics.search([drawing('one'), drawing('two', system='whitworth')], query)
        self.assertEqual(response['outcome'], 'thread_system_ambiguous')

    def test_copied_pitch_is_located_with_a_reproducible_residual(self):
        checked, problems = semantics.diagnose([drawing('one', lead='1.5')])
        self.assertEqual(checked, 1)
        self.assertEqual(problems[0]['suspected_cause'], 'lead_copied_as_pitch')
        self.assertEqual(Decimal(problems[0]['residual_mm']), Decimal('1.5'))

    def test_exact_tolerance_boundary_counts_as_consistent(self):
        self.assertEqual(semantics.diagnose([drawing('one', lead='3.03')]), (1, []))

    def test_hand_filters_plausible_but_reverse_thread(self):
        query = semantics.query({'scope': 'field', 'diameter': '18', 'pitch': '1.50', 'hand': 'left'})
        result = semantics.search([drawing('one')], query)
        self.assertEqual(result['outcome'], 'no_thread_within_gauge_error')

    def test_out_of_range_starts_fail_at_ingest(self):
        with self.assertRaisesRegex(ValueError, 'starts'):
            drawing('broken', starts=True)
