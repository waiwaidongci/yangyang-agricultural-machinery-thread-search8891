"""Plan seed-metering plate feed orders for the two-leadscrew drill shop.

Each drilling step picks one of two leadscrews (slow or fast gear) and turns it
one full turn, so the plate advances by that screw's lead.  Leads are derived
from the mounted drawing as pitch times the number of starts; a distance marked
on the drawing is only cross-checked and never overrides that calculation.
Travel arithmetic uses exact rational numbers so that a seam must be reached
exactly and tolerances carry no floating-point noise.  Millimetres and inches
describe the same travel after conversion.
"""
from decimal import Decimal
from fractions import Fraction
import json

from ..codec import encode
from ..errors import ServiceError
from . import intake, semantics

HOLE_COUNT = 24
GEARS = ('slow', 'fast')
PLANNED = 'planned'
REWORK = 'rework'
COMPLETE = 'complete'
CANNOT_MACHINE = 'cannot_machine'


def parse_fraction(value, field, minimum=Fraction(1, 1000), maximum=Fraction(10000)):
    """Parse a bounded decimal string into an exact rational distance in mm."""
    if not isinstance(value, str):
        raise ValueError(f'{field} must use a decimal string')
    semantics.number(value, field, Decimal('0.001'), Decimal('10000'))
    amount = Fraction(value)
    if not minimum <= amount <= maximum:
        raise ValueError(f'{field} is outside the feed travel range')
    return amount


def to_mm(amount, unit, field):
    if unit == 'in':
        return amount * Fraction(254, 10)
    if unit != 'mm':
        raise ValueError('length unit must be mm or in')
    return amount


def travel_text(value, unit, field):
    return to_mm(parse_fraction(value, field), unit, field)


def parse_rendered(text, field):
    """Inverse of render(): read an exact decimal or a 20-digit ``~`` bounded value."""
    if not isinstance(text, str) or not text:
        raise ValueError(f'{field} must use a rendered decimal string')
    return Fraction(text[:-1] if text.endswith('~') else text)


def measured_position(value, field='measured_mm'):
    """Accept a finite decimal or a service-rendered bounded (``~``) position."""
    if not isinstance(value, str) or not value:
        raise ValueError(f'{field} must use a decimal string')
    amount = parse_rendered(value, field)
    if not Fraction(1, 1000) <= amount <= Fraction(10000):
        raise ValueError(f'{field} is outside the feed travel range')
    return amount, value.endswith('~')


def screw_lead_mm(screw, length_unit):
    if not isinstance(screw, dict):
        raise ValueError('each leadscrew needs pitch and starts')
    pitch_unit = screw.get('pitch_unit', 'mm')
    if pitch_unit == 'tpi':
        # Threads per inch already encodes an inch measurement; convert once.
        tpi = semantics.number(screw.get('pitch'), 'pitch')
        pitch = Fraction(254, 10) / Fraction(tpi)
    elif pitch_unit == 'mm':
        pitch = to_mm(parse_fraction(screw.get('pitch'), 'pitch'), length_unit, 'pitch')
    else:
        raise ValueError('pitch unit must be mm or tpi')
    starts = intake.integer(screw.get('starts'), 'starts', 1, 8)
    return pitch * starts


def gear_spec(machine):
    if not isinstance(machine, dict):
        raise ValueError('machine must describe the two mounted leadscrews')
    unit = machine.get('length_unit', 'mm')
    if unit not in ('mm', 'in'):
        raise ValueError('length unit must be mm or in')
    slow = screw_lead_mm(machine.get('slow_screw'), unit)
    fast = screw_lead_mm(machine.get('fast_screw'), unit)
    if not slow < fast:
        raise ValueError('the fast leadscrew must advance farther per turn than the slow one')
    marked = []
    for label, lead in (('slow', slow), ('fast', fast)):
        drawing = machine.get(f'{label}_marked_lead')
        if drawing is None:
            continue
        noted = travel_text(drawing, unit, f'{label}_marked_lead')
        residual = abs(noted - lead)
        marked.append({'gear': label, 'marked_lead_mm': render(noted),
                       'computed_lead_mm': render(lead), 'residual_mm': render(residual),
                       'matches_drawing': residual == 0})
    return {'slow': slow, 'fast': fast, 'unit': unit, 'marked': marked}


def render(amount):
    """Canonical decimal text; exact for finite decimals, a 20-digit bound otherwise."""
    if not isinstance(amount, Fraction):
        raise TypeError('render requires a rational distance')
    denominator = amount.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        twos += 1
        denominator //= 2
    while denominator % 5 == 0:
        fives += 1
        denominator //= 5
    if denominator != 1:
        scaled = abs(amount.numerator) * 10 ** 20 // amount.denominator
        digits = str(scaled).rjust(21, '0')
        sign = '-' if amount < 0 else ''
        return f'{sign}{digits[:-20]}.{digits[-20:]}~'
    digits_count = max(twos, fives)
    if digits_count == 0:
        return str(amount.numerator)
    scaled = amount.numerator * 10 ** digits_count // amount.denominator
    text = str(scaled).rjust(digits_count + 1, '0')
    whole, frac = text[:-digits_count], text[-digits_count:].rstrip('0')
    return whole if not frac else f'{whole}.{frac}'


def build_ticket(data):
    plate = intake.identifier(data.get('plate'), 'plate')
    machine = gear_spec(data.get('machine'))
    work = data.get('work_ticket')
    if not isinstance(work, dict):
        raise ValueError('work_ticket must describe the seam and every hole')
    unit = work.get('length_unit', machine['unit'])
    if unit not in ('mm', 'in'):
        raise ValueError('length unit must be mm or in')
    seam = travel_text(work.get('seam'), unit, 'seam')
    holes = work.get('holes')
    if not isinstance(holes, list) or len(holes) != HOLE_COUNT:
        raise ValueError(f'each plate carries exactly {HOLE_COUNT} holes')
    parsed = []
    for index, hole in enumerate(holes, 1):
        if not isinstance(hole, dict):
            raise ValueError('each hole needs a target distance and a tolerance')
        target = travel_text(hole.get('target'), unit, 'target')
        tolerance = travel_text(hole.get('tolerance'), unit, 'tolerance')
        before_seam = index < HOLE_COUNT
        if not 0 < target <= seam or (before_seam and target >= seam):
            raise ValueError('hole targets must run from the start toward the seam, '
                             'with the final hole landing exactly on it')
        parsed.append({'hole': index, 'target': target, 'tolerance': tolerance})
    if any(parsed[i]['target'] <= parsed[i - 1]['target'] for i in range(1, len(parsed))):
        raise ValueError('hole targets must be ordered away from the start')
    return {'plate': plate, 'machine': machine, 'unit': unit, 'seam': seam, 'holes': parsed}


def dump_ticket(spec):
    """JSON-safe ticket. Finite decimals round-trip exactly; repeating decimals
    are persisted as 20-digit bounded (``~``) values and compared within that bound."""
    return {'plate': spec['plate'], 'unit': spec['unit'], 'seam': render(spec['seam']),
            'machine': {'slow': render(spec['machine']['slow']),
                        'fast': render(spec['machine']['fast']),
                        'unit': spec['machine']['unit'], 'marked': spec['machine']['marked']},
            'holes': [{'hole': item['hole'], 'target': render(item['target']),
                       'tolerance': render(item['tolerance'])} for item in spec['holes']]}


def load_ticket(stored):
    machine = stored['machine']
    holes = [{'hole': item['hole'], 'target': parse_rendered(item['target'], 'target'),
              'tolerance': parse_rendered(item['tolerance'], 'tolerance')}
             for item in stored['holes']]
    return {'plate': stored['plate'], 'unit': stored['unit'],
            'seam': parse_rendered(stored['seam'], 'seam'),
            'machine': {'slow': parse_rendered(machine['slow'], 'slow'),
                        'fast': parse_rendered(machine['fast'], 'fast'),
                        'unit': machine['unit'], 'marked': machine['marked']},
            'holes': holes}


def _dominates(better, worse):
    if better['position'] != worse['position'] or better['gear'] != worse['gear']:
        return False
    if better['worst'] > worse['worst'] or better['shifts'] > worse['shifts']:
        return False
    return (better['worst'], better['shifts']) != (worse['worst'], worse['shifts'])


def prune(entries):
    """Keep Pareto-nondominated prefixes at the same position and gear."""
    survivors = []
    for candidate in entries:
        if any(_dominates(other, candidate) for other in entries if other is not candidate):
            continue
        survivors.append(candidate)
    survivors.sort(key=lambda entry: (entry['worst'], entry['shifts'], entry['gear'],
                                      tuple(entry['path'])))
    return survivors


def _front_summary(entries):
    front = [{'gears': [GEARS[code] for code in entry['path']], 'shifts': entry['shifts'],
              'worst_deviation_mm': render(entry['worst'])} for entry in prune(entries)]
    front.sort(key=lambda item: (Fraction(item['worst_deviation_mm'].rstrip('~')),
                                 item['shifts'], item['gears']))
    return front


def solve(spec, prefix=None):
    """Find the lex-first Pareto-optimal feed sequence.

    ``prefix`` holds measured, already drilled holes with fixed gears.  Planning
    continues from the last drilled hole; every metric still covers the plate.
    """
    prefix = prefix or []
    leads = (spec['machine']['slow'], spec['machine']['fast'])
    seam = spec['seam']
    holes = spec['holes']
    drilled = len(prefix)
    if drilled:
        if [item['hole'] for item in prefix] != list(range(1, drilled + 1)):
            raise ValueError('drilled holes must be a prefix numbered from one')
        position = Fraction(0)
        previous = None
        shifts = 0
        worst = Fraction(0)
        path = []
        for item in prefix:
            code = item['gear_code']
            position = item['measured']
            deviation = abs(position - holes[item['hole'] - 1]['target'])
            worst = max(worst, deviation)
            if previous is not None and code != previous:
                shifts += 1
            previous = code
            path.append(code)
        entries = [{'position': position, 'gear': previous, 'worst': worst,
                    'shifts': shifts, 'path': path}]
    else:
        entries = [{'position': Fraction(0), 'gear': None, 'worst': Fraction(0),
                    'shifts': 0, 'path': []}]

    for hole in holes[drilled:]:
        candidates = []
        for state in entries:
            for code, lead in enumerate(leads):
                position = state['position'] + lead
                deviation = abs(position - hole['target'])
                if deviation > hole['tolerance']:
                    continue
                changed = 1 if state['gear'] is not None and code != state['gear'] else 0
                candidates.append({'position': position, 'gear': code,
                                   'worst': max(state['worst'], deviation),
                                   'shifts': state['shifts'] + changed,
                                   'path': [*state['path'], code]})
        if not candidates:
            return None
        entries = prune(candidates)

    finishing = [entry for entry in entries if entry['position'] == seam]
    if not finishing:
        return None
    chosen = prune(finishing)[0]
    rows = []
    position = Fraction(0)
    for index, code in enumerate(chosen['path']):
        if index < drilled:
            position = prefix[index]['measured']
            measured = True
        else:
            position += leads[code]
            measured = False
        deviation = abs(position - holes[index]['target'])
        rows.append({'hole': index + 1, 'gear': GEARS[code], 'position_mm': render(position),
                     'target_mm': render(holes[index]['target']),
                     'tolerance_mm': render(holes[index]['tolerance']),
                     'deviation_mm': render(deviation),
                     'within_tolerance': deviation <= holes[index]['tolerance'],
                     'measured': measured})
    counted = sum(earlier != later for earlier, later in zip(chosen['path'], chosen['path'][1:]))
    assert counted == chosen['shifts']
    return {
        'status': PLANNED,
        'plate': spec['plate'],
        'seam_mm': render(seam),
        'starting_gear': GEARS[chosen['path'][0]],
        'gear_changes': chosen['shifts'],
        'worst_deviation_mm': render(chosen['worst']),
        'lead_mm': {'slow': render(leads[0]), 'fast': render(leads[1])},
        'marked_lead_checks': spec['machine']['marked'],
        'selection_rule': 'minimize the worst hole deviation first, then the number of gear changes',
        'pareto_front': _front_summary(finishing),
        'holes': rows,
    }


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS feed_plan(
        plate TEXT PRIMARY KEY, ticket TEXT NOT NULL, status TEXT NOT NULL,
        plan TEXT, reason TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS drilled_hole(
        plate TEXT NOT NULL REFERENCES feed_plan(plate), hole INTEGER NOT NULL,
        gear TEXT NOT NULL, measured_mm TEXT NOT NULL,
        PRIMARY KEY(plate,hole)
    ) WITHOUT ROWID''')


def _load(db, plate):
    row = db.execute('SELECT * FROM feed_plan WHERE plate=?', (plate,)).fetchone()
    if row is None:
        raise ServiceError(404, 'feed_plan_not_found', 'No feed order exists for this plate')
    return row


def _seam_reachable(spec):
    """Whether 24 turns can land exactly on the seam, ignoring tolerances."""
    slow, fast = spec['machine']['slow'], spec['machine']['fast']
    remaining = spec['seam'] - slow * HOLE_COUNT
    if remaining % (fast - slow) != 0:
        return False
    fast_turns = remaining / (fast - slow)
    return 0 <= fast_turns <= HOLE_COUNT


BOUND_TOLERANCE = Fraction(1, 10 ** 18)


def _close(left, right):
    return abs(left - right) <= BOUND_TOLERANCE


def same_ticket(stored, fresh):
    """Compare a reloaded ticket with a freshly built one.

    Repeating decimals are persisted as 20-digit bounded values, so equality is
    checked within that rounding bound rather than as exact rationals.
    """
    if (stored['plate'], stored['unit']) != (fresh['plate'], fresh['unit']):
        return False
    if not all(_close(stored[key], fresh[key]) for key in ('seam',)):
        return False
    if not all(_close(stored['machine'][key], fresh['machine'][key])
               for key in ('slow', 'fast')):
        return False
    if len(stored['holes']) != len(fresh['holes']):
        return False
    return all(old['hole'] == new['hole']
               and _close(old['target'], new['target'])
               and _close(old['tolerance'], new['tolerance'])
               for old, new in zip(stored['holes'], fresh['holes']))


def plan_order(db, data):
    spec = build_ticket(data)
    previous = db.execute('SELECT ticket,status,plan,reason FROM feed_plan WHERE plate=?',
                          (spec['plate'],)).fetchone()
    if previous:
        if not same_ticket(load_ticket(json.loads(previous['ticket'])), spec):
            raise ServiceError(409, 'feed_ticket_conflict',
                               'This plate already carries a different work ticket')
        if previous['plan'] is not None:
            return {**json.loads(previous['plan']), 'created': False}
        return {'plate': spec['plate'], 'status': previous['status'],
                'reason': previous['reason'], 'created': False}
    result = solve(spec)
    if result is None:
        reason = ('no_gear_sequence_reaches_the_seam' if not _seam_reachable(spec)
                  else 'no_gear_sequence_keeps_every_hole_in_tolerance')
        db.execute('INSERT INTO feed_plan(plate,ticket,status,plan,reason) VALUES(?,?,?,?,?)',
                   (spec['plate'], encode(dump_ticket(spec)), CANNOT_MACHINE, None, reason))
        return {'plate': spec['plate'], 'status': CANNOT_MACHINE, 'reason': reason,
                'created': True}
    db.execute('INSERT INTO feed_plan(plate,ticket,status,plan,reason) VALUES(?,?,?,?,?)',
               (spec['plate'], encode(dump_ticket(spec)), PLANNED, encode(result), None))
    return {**result, 'created': True}


def _recorded_prefix(db, plate):
    rows = db.execute('''SELECT hole,gear,measured_mm FROM drilled_hole
        WHERE plate=? ORDER BY hole''', (plate,)).fetchall()
    prefix = []
    last_position = Fraction(0)
    for row in rows:
        if row['gear'] not in GEARS:
            raise ValueError('gear must be slow or fast')
        measured = parse_rendered(row['measured_mm'], 'measured_mm')
        if measured <= last_position:
            raise ValueError('measured hole positions must advance toward the seam')
        last_position = measured
        prefix.append({'hole': row['hole'], 'gear_code': GEARS.index(row['gear']),
                       'measured': measured})
    if [item['hole'] for item in prefix] != list(range(1, len(prefix) + 1)):
        raise ValueError('drilled holes must be a prefix numbered from one')
    return prefix


def record_drilling(db, data):
    plate = intake.identifier(data.get('plate'), 'plate')
    row = _load(db, plate)
    if row['status'] == REWORK:
        raise ServiceError(409, 'feed_plan_reworked', 'A reworked plate cannot keep drilling')
    incoming = data.get('drilled')
    if not isinstance(incoming, list) or not 1 <= len(incoming) <= HOLE_COUNT:
        raise ValueError(f'drilled must contain 1–{HOLE_COUNT} measured holes')
    parsed = []
    for item in incoming:
        if not isinstance(item, dict):
            raise ValueError('each drilled hole needs a sequence, gear and measured position')
        hole = intake.integer(item.get('hole'), 'hole', 1, HOLE_COUNT)
        gear = item.get('gear')
        if gear not in GEARS:
            raise ValueError('gear must be slow or fast')
        measured_text = item.get('measured_mm')
        measured, _ = measured_position(measured_text)
        parsed.append((hole, gear, measured_text, measured))
    parsed.sort()
    if [item[0] for item in parsed] != list(range(1, len(parsed) + 1)):
        raise ValueError('drilled holes must be a prefix numbered from one')
    existing = {item['hole']: (item['gear'], item['measured_mm'])
                for item in db.execute(
                    'SELECT hole,gear,measured_mm FROM drilled_hole WHERE plate=?', (plate,))}
    for hole, gear, measured_text, measured in parsed:
        if hole in existing:
            if existing[hole] != (gear, measured_text):
                raise ServiceError(409, 'drilled_record_conflict',
                                   'A drilled hole already keeps another measured position')
            continue
        prior = parsed[hole - 2][3] if hole > 1 else Fraction(0)
        if measured <= prior:
            raise ValueError('measured hole positions must advance toward the seam')
        db.execute('INSERT INTO drilled_hole VALUES(?,?,?,?)',
                   (plate, hole, gear, measured_text))
    spec = load_ticket(json.loads(row['ticket']))
    prefix = _recorded_prefix(db, plate)
    worst = max((abs(item['measured'] - spec['holes'][item['hole'] - 1]['target'])
                 for item in prefix), default=Fraction(0))
    within = all(abs(item['measured'] - spec['holes'][item['hole'] - 1]['target'])
                 <= spec['holes'][item['hole'] - 1]['tolerance'] for item in prefix)
    db.execute('UPDATE feed_plan SET updated_at=CURRENT_TIMESTAMP WHERE plate=?', (plate,))
    return {'plate': plate, 'drilled_holes': len(prefix),
            'worst_measured_deviation_mm': render(worst),
            'prefix_within_tolerance': within}


def continue_order(db, data):
    plate = intake.identifier(data.get('plate'), 'plate')
    row = _load(db, plate)
    if row['status'] == REWORK:
        raise ServiceError(409, 'feed_plan_reworked', 'This plate was already sent to rework')
    spec = load_ticket(json.loads(row['ticket']))
    prefix = _recorded_prefix(db, plate)
    if not prefix:
        raise ValueError('record measured holes before continuing the feed order')
    prefix_within = all(abs(item['measured'] - spec['holes'][item['hole'] - 1]['target'])
                        <= spec['holes'][item['hole'] - 1]['tolerance'] for item in prefix)
    result = solve(spec, prefix)
    if not prefix_within or result is None:
        reason = ('drilled_hole_outside_tolerance' if not prefix_within
                  else 'remaining_travel_misses_seam')
        db.execute('UPDATE feed_plan SET status=?,reason=?,updated_at=CURRENT_TIMESTAMP WHERE plate=?',
                   (REWORK, reason, plate))
        return {'plate': plate, 'status': REWORK, 'reason': reason,
                'drilled_holes': len(prefix), 'prefix_within_tolerance': prefix_within}
    status = COMPLETE if len(prefix) == HOLE_COUNT else PLANNED
    db.execute('UPDATE feed_plan SET status=?,plan=?,reason=NULL,updated_at=CURRENT_TIMESTAMP WHERE plate=?',
               (status, encode(result), plate))
    return {**result, 'status': status, 'drilled_holes': len(prefix)}


def read_order(db, data):
    plate = intake.identifier(data.get('plate'), 'plate')
    row = _load(db, plate)
    prefix = [dict(item) for item in db.execute(
        'SELECT hole,gear,measured_mm FROM drilled_hole WHERE plate=? ORDER BY hole', (plate,))]
    body = {'plate': plate, 'status': row['status'], 'reason': row['reason'],
            'drilled_holes': prefix}
    if row['plan'] is not None:
        body['plan'] = json.loads(row['plan'])
    return body
