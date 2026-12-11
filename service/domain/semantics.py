"""Match thread form candidates using measured pitch, starts, lead and diameter."""
from decimal import Decimal, localcontext
from statistics import median
import re

INVARIANT = 'thread_lead_matches_pitch_times_starts'
SYSTEMS = ('metric', 'unified', 'whitworth')
HANDS = ('left', 'right')


def number(value, field, minimum=Decimal('0.001'), maximum=Decimal('1000')):
    if not isinstance(value, str) or not re.fullmatch(r'\d{1,4}(?:\.\d{1,6})?', value, re.ASCII):
        raise ValueError(f'{field} must use a bounded decimal string')
    parsed = Decimal(value)
    if not minimum <= parsed <= maximum:
        raise ValueError(f'{field} is outside the gauge range')
    return parsed


def mm(value, unit, field):
    parsed = number(value, field)
    if unit == 'in':
        return parsed * Decimal('25.4')
    if unit != 'mm':
        raise ValueError('length unit must be mm or in')
    return parsed


def pitch_mm(value, unit):
    if unit == 'tpi':
        with localcontext() as precision:
            precision.prec = 25
            return Decimal('25.4') / number(value, 'tpi')
    if unit != 'mm':
        raise ValueError('pitch unit must be mm or tpi')
    return number(value, 'pitch')


def scope(data):
    return data['scope']


def prepare(data):
    from .intake import identifier
    nominal = data.get('system')
    if nominal is not None and nominal not in SYSTEMS:
        raise ValueError('unknown thread system')
    hand = data.get('hand')
    if hand not in (None, *HANDS):
        raise ValueError('unknown thread hand')
    unit = data.get('length_unit', 'mm')
    return {'scope': identifier(data.get('scope'), 'parts family'), 'system': nominal, 'hand': hand,
            'diameter': mm(data.get('diameter'), unit, 'diameter'),
            'pitch': pitch_mm(data.get('pitch'), data.get('pitch_unit', 'mm'))}


def clean(data):
    from .intake import integer, text
    row = prepare(data)
    if row['system'] is None or row['hand'] is None:
        raise ValueError('unit system and turning hand are required in a part specification')
    count = integer(data.get('starts'), 'starts', 1, 8)
    lead = mm(data.get('lead'), data.get('length_unit', 'mm'), 'lead')
    tolerance = number(data.get('tolerance', '0.03'), 'tolerance', maximum=Decimal('0.5'))
    return dict(row, diameter=str(row['diameter']), pitch=str(row['pitch']), starts=count, lead=str(lead),
                tolerance=str(tolerance), drawing=text(data.get('drawing'), 'drawing'))


def query(data):
    row = prepare(data)
    error = number(data.get('error', '0.05'), 'error', maximum=Decimal('0.5'))
    lead = data.get('lead')
    return dict(row, error=error, lead=mm(lead, data.get('length_unit', 'mm'), 'lead') if lead is not None else None)


def measure(row):
    ideal = Decimal(row['pitch']) * row['starts']
    return ideal, abs(Decimal(row['lead']) - ideal)


def search(rows, condition):
    possible = []
    for row in rows:
        if any(condition[field] and condition[field] != row[field] for field in ('system', 'hand')):
            continue
        width = abs(Decimal(row['diameter']) - condition['diameter'])
        pitch = abs(Decimal(row['pitch']) - condition['pitch'])
        lead = abs(Decimal(row['lead']) - condition['lead']) if condition['lead'] is not None else Decimal(0)
        if max(width, pitch, lead) > condition['error']:
            continue
        _, discrepancy = measure(row)
        possible.append(dict(row, gauge_error=str(width + pitch + lead), residual_mm=str(discrepancy),
                             specification_valid=discrepancy <= Decimal(row['tolerance'])))
    possible.sort(key=lambda item: (Decimal(item['gauge_error']), item['system'], item['id']))
    forms = {(item['system'], item['hand'], item['starts']) for item in possible}
    invalid = [item['id'] for item in possible if not item['specification_valid']]
    systems = sorted({item['system'] for item in possible})
    if not possible:
        outcome = 'no_thread_within_gauge_error'
    elif invalid:
        outcome = 'drawing_measurements_inconsistent'
    elif len(forms) > 1:
        outcome = 'thread_system_ambiguous'
    else:
        outcome = 'specification_matched'
    return {'outcome': outcome, 'matches': possible, 'gauge_error_mm': str(condition['error']),
            'matching_systems': systems, 'unverified_drawings': invalid}


def diagnose(rows):
    issues = []
    residuals = [measure(row)[1] for row in rows]
    baseline = str(median(residuals)) if residuals else None
    for row, discrepancy in zip(rows, residuals, strict=True):
        if discrepancy <= Decimal(row['tolerance']):
            continue
        ideal, _ = measure(row)
        supplied = Decimal(row['lead'])
        cause = 'lead_copied_as_pitch' if row['starts'] > 1 and abs(supplied - Decimal(row['pitch'])) <= Decimal(row['tolerance']) else 'gauge_calibration_or_unit_error'
        issues.append({'location': f'{row["drawing"]}/{row["id"]}', 'drawing': row['drawing'], 'id': row['id'],
                       'expected_lead_mm': str(ideal), 'observed_lead_mm': row['lead'], 'residual_mm': str(discrepancy),
                       'tolerance_mm': row['tolerance'], 'family_median_residual_mm': baseline,
                       'suspected_cause': cause})
    return len(rows), issues


def gauge_envelope(db, data):
    from .projection import generation, view
    requested = query(data)
    selected = generation(db, data.get('generation'))
    answer = search(view(db, selected, requested['scope']), requested)
    band = [item['gauge_error'] for item in answer['matches']]
    return {'generation': selected, 'range_mm': [str(min(map(Decimal, band))), str(max(map(Decimal, band)))] if band else [],
            'number_of_forms': len(band), 'outcome': answer['outcome']}


def gauge_consistency(db, data):
    criteria = query(data)
    from .projection import generation, view
    version = generation(db, data.get('generation'))
    values = search(view(db, version, criteria['scope']), criteria)['matches']
    measures = []
    for item in values:
        expected, residual = measure(item)
        measures.append({'id': item['id'], 'expected_mm': str(expected), 'residual_mm': str(residual),
                         'within_tolerance': item['specification_valid']})
    return {'generation': version, 'specifications': measures, 'usable': sum(row['within_tolerance'] for row in measures)}
