from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from http.client import HTTPConnection
from itertools import combinations
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest

from service.application import Application
from service.domain import feed, workflow
from service.domain.feed import render
from service.errors import ServiceError
from service.http_api import ApiServer

MM = Fraction(254, 10)


def machine(slow='2', fast='3', slow_starts=1, fast_starts=1, unit='mm',
            slow_pitch_unit='mm', fast_pitch_unit='mm', **marked):
    data = {'length_unit': unit,
            'slow_screw': {'pitch': slow, 'starts': slow_starts,
                           'pitch_unit': slow_pitch_unit},
            'fast_screw': {'pitch': fast, 'starts': fast_starts,
                           'pitch_unit': fast_pitch_unit}}
    data.update(marked)
    return data


def make_ticket(plate, turns, slow, fast, tolerance, targets=None, unit='mm',
                last_on_seam=False):
    slow, fast = Fraction(slow), Fraction(fast)
    position = Fraction(0)
    positions = []
    for gear in turns:
        position += slow if gear == 'slow' else fast
        positions.append(position)
    seam = positions[-1]
    if targets is None:
        targets = positions[:-1] + [seam if last_on_seam
                                    else seam - min(Fraction(tolerance), Fraction('0.1'))]
    holes = [{'target': render(target), 'tolerance': str(tolerance)} for target in targets]
    # Screw pitch follows the drawing service grammar (mm or tpi); the work
    # ticket independently chooses mm or inch travel.
    return {'plate': plate,
            'machine': machine(render(slow), render(fast), unit=unit),
            'work_ticket': {'length_unit': unit, 'seam': render(seam), 'holes': holes}}, positions

class FeedPlanning(unittest.TestCase):
    def test_lead_is_pitch_times_starts_while_marked_travel_only_warns(self):
        # Three threads per inch, one start: lead = 25.4/3 mm per turn (fast gear).
        spec = feed.gear_spec({'length_unit': 'mm',
                               'slow_screw': {'pitch': '1.5', 'starts': 2, 'pitch_unit': 'mm'},
                               'fast_screw': {'pitch': '3', 'starts': 1, 'pitch_unit': 'tpi'},
                               'fast_marked_lead': '22.86'})
        self.assertEqual(spec['fast'], MM / 3)
        self.assertEqual(spec['slow'], Fraction('3'))
        check = spec['marked'][0]
        self.assertEqual(check['gear'], 'fast')
        self.assertFalse(check['matches_drawing'])
        # 22.86 mm marked against a computed lead of 25.4/3 mm; the residual is
        # repeating and therefore exposed as a bounded value.
        expected = abs(MM / 3 - Fraction('22.86'))
        self.assertLess(abs(Fraction(check['residual_mm'].rstrip('~')) - expected),
                        Fraction(1, 10 ** 18))

    def test_tpi_multi_start_screw_uses_lead_not_pitch_for_travel(self):
        # 10 TPI, triple start -> pitch 25.4/10 = 2.54 mm, lead 7.62 mm per turn.
        spec = feed.gear_spec(machine('10', '8', slow_starts=3, fast_starts=1,
                                      slow_pitch_unit='tpi'))
        self.assertEqual(spec['slow'], Fraction('7.62'))
        self.assertEqual(spec['fast'], Fraction('8'))
        with self.assertRaisesRegex(ValueError, 'fast leadscrew'):
            feed.gear_spec(machine('10', '2', slow_starts=1, fast_starts=1,
                                   slow_pitch_unit='tpi'))

    def test_fast_screw_must_outrun_slow_screw(self):
        with self.assertRaisesRegex(ValueError, 'fast leadscrew'):
            feed.gear_spec(machine('3', '2'))

    def test_dominance_prefers_worst_deviation_then_shift_count(self):
        # First four holes trade precision against a gear change; the remaining
        # twenty holes keep a fixed slow run so they cannot disturb the choice.
        slow, fast = Fraction(2), Fraction(3)
        head_position = fast + 3 * slow  # every feasible head ends on 9 mm
        tail_positions = [head_position + slow * index for index in range(1, 21)]
        seam = tail_positions[-1]
        targets = [Fraction('2'), Fraction('4'), Fraction('6.5'), Fraction('9.5')]
        targets.extend(tail_positions[:-1])
        targets.append(seam - Fraction('0.1'))
        tolerance = Fraction('0.5')
        spec = feed.build_ticket({'plate': 'dom', 'machine': machine('2', '3'),
                                  'work_ticket': {'seam': render(seam), 'holes': [
                                      {'target': render(t), 'tolerance': render(tolerance)}
                                      for t in targets]}})
        result = feed.solve(spec)
        self.assertEqual(result['status'], 'planned')
        worst = max(Fraction(row['deviation_mm']) for row in result['holes'])
        self.assertEqual(worst, Fraction(result['worst_deviation_mm']))
        # No reported alternative can beat the chosen plan on either objective.
        for alternative in result['pareto_front']:
            self.assertGreaterEqual(Fraction(alternative['worst_deviation_mm'].rstrip('~')),
                                    Fraction(result['worst_deviation_mm']))
            if alternative['worst_deviation_mm'] == result['worst_deviation_mm']:
                self.assertGreaterEqual(alternative['shifts'], result['gear_changes'])
        # Deterministic rebuild gives the identical gear sequence.
        self.assertEqual([row['gear'] for row in feed.solve(spec)['holes']],
                         [row['gear'] for row in result['holes']])

    def test_starting_gear_is_free_but_later_gear_changes_count(self):
        turns = ['fast', 'fast', 'slow'] + ['slow'] * 21
        ticket, _ = make_ticket('free-start', turns, 2, 3, '0.05')
        result = feed.solve(feed.build_ticket(ticket))
        self.assertEqual(result['starting_gear'], 'fast')
        # Only the fast->slow transition after the second hole counts once.
        self.assertEqual(result['gear_changes'], 1)

    def test_inclusive_tolerance_boundary_still_counts_as_within_limit(self):
        # Every hole lands exactly on its target; shift hole one's target out by
        # exactly the tolerance so it sits on the inclusive boundary.
        ticket, positions = make_ticket('edge', ['slow'] * 24, 2, 3, '0.5')
        ticket['work_ticket']['holes'][0]['target'] = '2.5'
        result = feed.solve(feed.build_ticket(ticket))
        self.assertTrue(result['holes'][0]['within_tolerance'])
        self.assertEqual(result['holes'][0]['deviation_mm'], '0.5')

    def test_seam_must_be_reached_exactly(self):
        # 24 turns of a 0.125 inch lead lands exactly on a 3 inch seam; a seam of
        # 3.1 inches is not expressible as whole 0.125/1.125 inch turns.
        lead_inch = Fraction(1, 8)
        turns = ['slow'] * 24
        ticket, reachable = make_ticket('exact-seam', turns, lead_inch, lead_inch + 1,
                                        '0.5', unit='in')
        # Targets coincide with the reachable step positions, ending on the seam.
        ticket['work_ticket']['holes'] = [
            {'target': render(point), 'tolerance': '0.5'} for point in reachable]
        planned = feed.solve(feed.build_ticket(ticket))
        self.assertEqual(planned['seam_mm'], render(MM * 3))
        self.assertEqual(planned['holes'][-1]['position_mm'], render(MM * 3))
        unreachable = json.loads(json.dumps(ticket))
        unreachable['work_ticket']['seam'] = '3.1'
        unreachable['work_ticket']['holes'][-1]['target'] = '3.05'
        self.assertIsNone(feed.solve(feed.build_ticket(unreachable)))

    def test_every_plate_carries_twenty_four_holes(self):
        ticket, _ = make_ticket('short', ['slow'] * 24, 2, 3, '0.1')
        ticket['work_ticket']['holes'].pop()
        with self.assertRaisesRegex(ValueError, 'exactly 24 holes'):
            feed.build_ticket(ticket)

    def test_render_marks_repeating_decimals_with_a_bounded_value(self):
        self.assertEqual(render(Fraction(1, 8)), '0.125')
        bounded = render(MM / 3)
        self.assertTrue(bounded.endswith('~'))
        self.assertLess(abs(Fraction(bounded.rstrip('~')) - MM / 3), Fraction(1, 10 ** 19))

    def test_planner_matches_an_exhaustive_brute_force_oracle(self):
        # The seam fixes the number of fast turns; enumerate every placement and
        # independently find the lex-optimal (worst deviation, shifts) sequence.
        slow, fast = Fraction(2), Fraction(3)
        fast_turns = 4
        seam = slow * 24 + (fast - slow) * fast_turns
        reference = [fast] * fast_turns + [slow] * (24 - fast_turns)
        position = Fraction(0)
        targets = []
        for lead in reference:
            position += lead
            targets.append(position)
        tolerance = Fraction('1.1')
        spec = feed.build_ticket({
            'plate': 'oracle', 'machine': machine('2', '3'),
            'work_ticket': {'seam': render(seam), 'holes': [
                {'target': render(target), 'tolerance': render(tolerance)}
                for target in targets]}})
        planned = feed.solve(spec)
        feasible = []
        for placement in combinations(range(24), fast_turns):
            gears = set(placement)
            position = Fraction(0)
            worst = Fraction(0)
            shifts = 0
            previous = None
            ok = True
            for index in range(24):
                lead = fast if index in gears else slow
                position += lead
                deviation = abs(position - targets[index])
                if deviation > tolerance:
                    ok = False
                    break
                if previous is not None and lead != previous:
                    shifts += 1
                previous = lead
                worst = max(worst, deviation)
            if ok and position == seam:
                feasible.append((worst, shifts))
        self.assertTrue(feasible)
        oracle_worst, oracle_shifts = min(feasible, key=lambda item: (item[0], item[1]))
        self.assertEqual(Fraction(planned['worst_deviation_mm']), oracle_worst)
        self.assertEqual(planned['gear_changes'], oracle_shifts)

    def test_continuation_keeps_the_measured_prefix_and_stays_oracle_optimal(self):
        slow, fast = Fraction(2), Fraction(3)
        reference = [slow, slow, fast, fast, fast] + [slow] * 19
        fast_turns = sum(1 for lead in reference if lead == fast)
        position = Fraction(0)
        targets = []
        for lead in reference:
            position += lead
            targets.append(position)
        seam = position
        tolerance = Fraction('1.2')
        spec = feed.build_ticket({
            'plate': 'oracle-prefix', 'machine': machine('2', '3'),
            'work_ticket': {'seam': render(seam), 'holes': [
                {'target': render(target), 'tolerance': render(tolerance)}
                for target in targets]}})
        drilled = 4
        prefix = [{'hole': index + 1,
                   'gear_code': 1 if reference[index] == fast else 0,
                   'measured': sum(reference[:index + 1], Fraction(0))}
                  for index in range(drilled)]
        continued = feed.solve(spec, prefix)
        self.assertEqual([row['gear'] for row in continued['holes'][:drilled]],
                         [feed.GEARS[item['gear_code']] for item in prefix])
        self.assertTrue(all(row['measured'] for row in continued['holes'][:drilled]))
        # Full-plate worst deviation and shifts include the fixed drilled segment.
        prefix_worst = max(abs(item['measured'] - targets[item['hole'] - 1])
                           for item in prefix)
        self.assertGreaterEqual(Fraction(continued['worst_deviation_mm']), prefix_worst)
        self.assertEqual(continued['holes'][-1]['position_mm'], render(seam))
        remaining_fast = fast_turns - sum(1 for item in prefix if item['gear_code'] == 1)
        feasible = []
        for placement in combinations(range(24 - drilled), remaining_fast):
            gears = set(placement)
            position = prefix[-1]['measured']
            worst = prefix_worst
            shifts = sum(1 for earlier, later in zip(
                [item['gear_code'] for item in prefix],
                [item['gear_code'] for item in prefix][1:]) if earlier != later)
            previous = prefix[-1]['gear_code']
            ok = True
            for offset in range(24 - drilled):
                code = 1 if offset in gears else 0
                position += fast if code else slow
                if code != previous:
                    shifts += 1
                previous = code
                worst = max(worst, abs(position - targets[drilled + offset]))
                if worst > tolerance:
                    ok = False
                    break
            if ok and position == seam:
                feasible.append((worst, shifts))
        self.assertTrue(feasible)
        oracle_worst, oracle_shifts = min(feasible, key=lambda item: (item[0], item[1]))
        self.assertEqual(Fraction(continued['worst_deviation_mm']), oracle_worst)
        self.assertEqual(continued['gear_changes'], oracle_shifts)

    def test_rendered_bounded_values_round_trip_through_the_parser(self):
        repeating = MM / 3
        rendered = render(repeating)
        parsed, bounded = feed.measured_position(rendered)
        self.assertTrue(bounded)
        self.assertLess(abs(parsed - repeating), Fraction(1, 10 ** 18))
        # Finite decimals parse without the bounded flag.
        parsed, bounded = feed.measured_position('12.7')
        self.assertFalse(bounded)
        self.assertEqual(parsed, Fraction('12.7'))


class FeedOrderWorkflow(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'feed.db'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def ticket(self, plate='plate-1', turns=None, tolerance='0.2'):
        turns = turns or (['slow', 'slow', 'fast', 'fast'] + ['slow'] * 20)
        data, _ = make_ticket(plate, turns, 2, 3, tolerance)
        return data

    def test_plan_is_stored_idempotent_and_read_back(self):
        ticket = self.ticket()
        first = self.app.dispatch('plan-seed-plate-feed', ticket)[0]
        self.assertTrue(first['created'])
        second = self.app.dispatch('plan-seed-plate-feed', ticket)[0]
        self.assertFalse(second['created'])
        self.assertEqual(second['holes'], first['holes'])
        read = self.app.dispatch('read-seed-plate-feed', {'plate': 'plate-1'})[0]
        self.assertEqual(read['status'], 'planned')
        self.assertEqual(read['plan']['gear_changes'], first['gear_changes'])

    def test_changed_ticket_for_same_plate_conflicts(self):
        ticket = self.ticket()
        self.app.dispatch('plan-seed-plate-feed', ticket)
        changed = json.loads(json.dumps(ticket))
        changed['work_ticket']['seam'] = '53'
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('plan-seed-plate-feed', changed)
        self.assertEqual(caught.exception.code, 'feed_ticket_conflict')

    def test_unreachable_seam_is_reported_as_cannot_machine_not_failure(self):
        ticket = self.ticket()
        ticket['plate'] = 'dead-end'
        # With 2/3 mm leads the reachable seams over 24 turns are integers 48..72.
        # Move every target below 48.5 and demand the unreachable 48.5 mm seam.
        ticket['work_ticket']['seam'] = '48.5'
        for index, hole in enumerate(ticket['work_ticket']['holes'], 1):
            hole['target'] = f'{1.9 * index:.1f}'
        result = self.app.dispatch('plan-seed-plate-feed', ticket)[0]
        self.assertEqual(result['status'], 'cannot_machine')
        self.assertEqual(result['reason'], 'no_gear_sequence_reaches_the_seam')
        read = self.app.dispatch('read-seed-plate-feed', {'plate': 'dead-end'})[0]
        self.assertEqual(read['status'], 'cannot_machine')

    def test_tolerance_block_uses_the_dedicated_reason(self):
        # Seam 48 = 24 slow turns is reachable, but demanding a fast-only region
        # around the middle makes no sequence satisfy every hole.
        ticket = self.ticket()
        ticket['plate'] = 'tight'
        for hole in ticket['work_ticket']['holes']:
            hole['tolerance'] = '0.001'
        result = self.app.dispatch('plan-seed-plate-feed', ticket)[0]
        self.assertEqual(result['status'], 'cannot_machine')
        self.assertEqual(result['reason'], 'no_gear_sequence_keeps_every_hole_in_tolerance')

    def test_repeating_tpi_lead_reopens_idempotently_from_storage(self):
        # 3 TPI single-start lead 25.4/3 is a repeating decimal; the stored ticket
        # uses a bounded value and must still compare equal to the fresh ticket.
        lead = MM / 3
        seam = lead * 24  # 203.2 mm, itself finite
        targets = [Fraction(round(float(lead * index))) for index in range(1, 24)]
        targets.append(seam)
        ticket = {
            'plate': 'tpi-plate',
            'machine': {'length_unit': 'mm',
                        'slow_screw': {'pitch': '3', 'starts': 1, 'pitch_unit': 'tpi'},
                        'fast_screw': {'pitch': '9', 'starts': 1, 'pitch_unit': 'mm'}},
            'work_ticket': {'length_unit': 'mm', 'seam': render(seam),
                            'holes': [{'target': render(target), 'tolerance': '0.6'}
                                      for target in targets]}}
        first = self.app.dispatch('plan-seed-plate-feed', ticket)[0]
        self.assertTrue(first['lead_mm']['slow'].endswith('~'))
        second = self.app.dispatch('plan-seed-plate-feed', ticket)[0]
        self.assertFalse(second['created'])
        changed = json.loads(json.dumps(ticket))
        changed['work_ticket']['seam'] = render(seam + 1)
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('plan-seed-plate-feed', changed)
        self.assertEqual(caught.exception.code, 'feed_ticket_conflict')

    def test_repeating_lead_measured_prefix_that_misses_seam_goes_to_rework(self):
        lead = MM / 3
        seam = lead * 24
        targets = [Fraction(round(float(lead * index))) for index in range(1, 24)]
        targets.append(seam)
        ticket = {
            'plate': 'tpi-rework',
            'machine': {'length_unit': 'mm',
                        'slow_screw': {'pitch': '3', 'starts': 1, 'pitch_unit': 'tpi'},
                        'fast_screw': {'pitch': '9', 'starts': 1, 'pitch_unit': 'mm'}},
            'work_ticket': {'length_unit': 'mm', 'seam': render(seam),
                            'holes': [{'target': render(target), 'tolerance': '0.6'}
                                      for target in targets]}}
        plan = self.app.dispatch('plan-seed-plate-feed', ticket)[0]
        # The plan's own positions carry the bounded repeating value; replaying them
        # is accepted, but they cannot combine into the exact finite seam.
        self.app.dispatch('record-drilled-holes', {
            'plate': 'tpi-rework',
            'drilled': [{'hole': 1, 'gear': 'slow',
                         'measured_mm': plan['holes'][0]['position_mm']}]})
        result = self.app.dispatch('continue-seed-plate-feed',
                                   {'plate': 'tpi-rework'})[0]
        self.assertEqual(result['status'], 'rework')
        self.assertEqual(result['reason'], 'remaining_travel_misses_seam')

    def test_measured_prefix_drives_continuation_and_full_plate_metrics(self):
        ticket = self.ticket(tolerance='0.3')
        plan = self.app.dispatch('plan-seed-plate-feed', ticket)[0]
        first_three = [{'hole': index + 1, 'gear': plan['holes'][index]['gear'],
                        'measured_mm': plan['holes'][index]['position_mm']}
                       for index in range(3)]
        recorded = self.app.dispatch('record-drilled-holes',
                                     {'plate': 'plate-1', 'drilled': first_three})[0]
        self.assertEqual(recorded['drilled_holes'], 3)
        continued = self.app.dispatch('continue-seed-plate-feed',
                                      {'plate': 'plate-1'})[0]
        self.assertEqual(continued['status'], 'planned')
        self.assertEqual(continued['drilled_holes'], 3)
        self.assertEqual([row['gear'] for row in continued['holes'][:3]],
                         [row['gear'] for row in plan['holes'][:3]])
        self.assertTrue(all(row['measured'] for row in continued['holes'][:3]))
        self.assertFalse(any(row['measured'] for row in continued['holes'][3:]))
        self.assertEqual(continued['holes'][-1]['position_mm'], plan['seam_mm'])
        self.assertEqual(continued['gear_changes'],
                         sum(a != b for a, b in zip([row['gear'] for row in continued['holes']],
                                                    [row['gear'] for row in continued['holes']][1:])))

    def test_out_of_tolerance_measured_hole_sends_plate_to_rework(self):
        ticket = self.ticket()
        self.app.dispatch('plan-seed-plate-feed', ticket)
        self.app.dispatch('record-drilled-holes', {
            'plate': 'plate-1',
            'drilled': [{'hole': 1, 'gear': 'slow', 'measured_mm': '2.8'}]})
        result = self.app.dispatch('continue-seed-plate-feed', {'plate': 'plate-1'})[0]
        self.assertEqual(result['status'], 'rework')
        self.assertEqual(result['reason'], 'drilled_hole_outside_tolerance')
        read = self.app.dispatch('read-seed-plate-feed', {'plate': 'plate-1'})[0]
        self.assertEqual(read['status'], 'rework')
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('record-drilled-holes', {
                'plate': 'plate-1',
                'drilled': [{'hole': 2, 'gear': 'slow', 'measured_mm': '4.8'}]})
        self.assertEqual(caught.exception.code, 'feed_plan_reworked')

    def test_remaining_travel_missing_seam_sends_plate_to_rework(self):
        ticket = self.ticket()
        self.app.dispatch('plan-seed-plate-feed', ticket)
        # First target is 2 mm; 2.1 stays within 0.2 mm but breaks every exact
        # combination of 23 remaining 2/3 mm steps reaching the seam.
        self.app.dispatch('record-drilled-holes', {
            'plate': 'plate-1',
            'drilled': [{'hole': 1, 'gear': 'slow', 'measured_mm': '2.1'}]})
        result = self.app.dispatch('continue-seed-plate-feed', {'plate': 'plate-1'})[0]
        self.assertEqual(result['status'], 'rework')
        self.assertEqual(result['reason'], 'remaining_travel_misses_seam')

    def test_drilled_record_rejects_conflicting_corrections_and_gaps(self):
        ticket = self.ticket()
        self.app.dispatch('plan-seed-plate-feed', ticket)
        payload = [{'hole': 1, 'gear': 'slow', 'measured_mm': '2'}]
        first = self.app.dispatch('record-drilled-holes',
                                  {'plate': 'plate-1', 'drilled': payload})[0]
        # Replaying the identical measured record is accepted without duplicating.
        again = self.app.dispatch('record-drilled-holes',
                                  {'plate': 'plate-1', 'drilled': payload})[0]
        self.assertEqual(again['drilled_holes'], first['drilled_holes'])
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('record-drilled-holes', {
                'plate': 'plate-1',
                'drilled': [{'hole': 1, 'gear': 'fast', 'measured_mm': '2'}]})
        self.assertEqual(caught.exception.code, 'drilled_record_conflict')
        with self.assertRaises(ServiceError) as gap:
            self.app.dispatch('record-drilled-holes', {
                'plate': 'plate-1',
                'drilled': [
                    {'hole': 1, 'gear': 'slow', 'measured_mm': '2'},
                    {'hole': 3, 'gear': 'slow', 'measured_mm': '7'}]})
        self.assertEqual(gap.exception.status, 422)
        self.assertIn('prefix', str(gap.exception))

    def test_completing_all_holes_marks_the_order_complete(self):
        ticket = self.ticket(tolerance='0.3')
        plan = self.app.dispatch('plan-seed-plate-feed', ticket)[0]
        drilled = [{'hole': index + 1, 'gear': row['gear'],
                    'measured_mm': row['position_mm']}
                   for index, row in enumerate(plan['holes'])]
        self.app.dispatch('record-drilled-holes', {'plate': 'plate-1', 'drilled': drilled})
        result = self.app.dispatch('continue-seed-plate-feed', {'plate': 'plate-1'})[0]
        self.assertEqual(result['status'], 'complete')
        self.assertEqual(result['drilled_holes'], 24)

    def test_millimetre_and_inch_tickets_produce_the_same_feed_sequence(self):
        # Half-inch and inch leads: every reachable position is a multiple of
        # half an inch, so the same geometry is a terminating decimal in both units.
        turns = ['slow', 'slow', 'fast', 'slow', 'fast', 'fast'] + ['slow'] * 18
        metric, _ = make_ticket('metric-plate', turns, '12.7', '25.4', '2.54',
                                last_on_seam=True)
        inch = json.loads(json.dumps(metric))
        inch['plate'] = 'inch-plate'
        inch['machine']['length_unit'] = 'in'
        inch['machine']['slow_screw']['pitch'] = '0.5'
        inch['machine']['fast_screw']['pitch'] = '1'
        inch['work_ticket']['length_unit'] = 'in'
        inch['work_ticket']['seam'] = render(Fraction(metric['work_ticket']['seam']) / MM)
        for hole, source in zip(inch['work_ticket']['holes'],
                                metric['work_ticket']['holes']):
            hole['target'] = render(Fraction(source['target']) / MM)
            hole['tolerance'] = render(Fraction(source['tolerance']) / MM)
        metric_plan = self.app.dispatch('plan-seed-plate-feed', metric)[0]
        inch_plan = self.app.dispatch('plan-seed-plate-feed', inch)[0]
        self.assertEqual([row['gear'] for row in metric_plan['holes']],
                         [row['gear'] for row in inch_plan['holes']])
        self.assertEqual(metric_plan['gear_changes'], inch_plan['gear_changes'])
        self.assertEqual(Fraction(inch_plan['worst_deviation_mm']) * MM,
                         Fraction(metric_plan['worst_deviation_mm']))

    def test_concurrent_read_orders_meet_the_latency_target(self):
        for number in range(8):
            self.app.dispatch('plan-seed-plate-feed', self.ticket(f'plate-{number}'))
        timings = []

        def read(_):
            start = time.perf_counter()
            answer = self.app.dispatch('read-seed-plate-feed', {'plate': 'plate-3'})[0]
            timings.append((time.perf_counter() - start) * 1000)
            return answer['status']

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(read, range(200)))
        self.assertEqual(set(statuses), {'planned'})
        ordered = sorted(timings)
        p95 = ordered[int(len(ordered) * 0.95) - 1]
        self.assertLess(p95, 100)

    def test_feed_actions_are_registered_and_served_over_http(self):
        server = ApiServer(('127.0.0.1', 0), self.app)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        conn = HTTPConnection(*server.server_address, timeout=3)
        self.addCleanup(conn.close)
        body = json.dumps({'plate': 'http-plate'}).encode()
        conn.request('POST', '/v1/actions/read-seed-plate-feed', body,
                     {'Content-Type': 'application/json'})
        self.assertEqual(conn.getresponse().status, 404)
        conn.request('POST', '/v1/actions/plan-seed-plate-feed',
                     json.dumps(self.ticket('http-plate')).encode(),
                     {'Content-Type': 'application/json'})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.read())['result']['status'], 'planned')


if __name__ == '__main__':
    unittest.main()
