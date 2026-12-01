from collections import Counter
from dataclasses import dataclass
from ..domain import InputError, finite_unit, integer as parse_integer, number, wording
from .contracts import Instruction, identifier, integral


def resolve_card_confidence(hit):
    """Strict confidence for an issued card.

    The ranking stage records ``dispatch_confidence`` after applying the same
    missing/NaN guard; direct callers may instead carry an explicit
    ``meta.confidence``. A missing or non-finite value raises so the plot is
    skipped rather than issued with an invented probability.
    """
    basis = hit.readings_basis or {}
    if 'dispatch_confidence' in basis:
        confidence = finite_unit(basis['dispatch_confidence'])
        if confidence is None:
            raise InputError('patrol confidence missing or NaN')
        return confidence
    details = hit.record.station_details
    if 'confidence' in details:
        confidence = finite_unit(details['confidence'])
        if confidence is None:
            raise InputError('plot confidence missing or NaN')
        return confidence
    return number(basis['calibrated_probability'], 'patrol confidence', 0, 1)


def schedule_recheck(at, period, deadline, settings=None):
    """Earliest lawful recheck moment.

    The scheduled time is ``at + period`` but never crosses the plot
    ``deadline`` (``record.until``) and never exceeds the ticket's maximum
    recheck interval (``max_recheck_seconds``). The result is always an int.
    """
    delay = period
    settings = settings or {}
    max_interval = settings.get('max_recheck_seconds')
    if max_interval is not None:
        ceiling = parse_integer(max_interval, 'max recheck seconds', 1, 86400)
        delay = min(delay, ceiling)
    scheduled = at + delay
    if scheduled > deadline:
        scheduled = deadline
    return int(scheduled)


@dataclass(frozen=True)
class PatrolCard:
    sensor: str
    action: str
    cycle: int
    confidence: float
    features: str
    group: str = 'general'

    @classmethod
    def from_hit(cls, hit, point, settings=None):
        plot = hit.record
        sensor = identifier(plot, 'sensor')
        if not sensor:
            raise InputError('missing sensor location')
        confidence = resolve_card_confidence(hit)
        source = wording(hit.readings_basis['feature_source'], 'feature source', 80)
        period = integral(plot, 'recheck_seconds', 900, 1, 86400)
        cycle = schedule_recheck(point, period, plot.until, settings)
        action = 'verify-with-handheld' if source == 'stable-baseline' else 'inspect-patrol-zone'
        return cls(sensor, action, cycle, confidence, source, plot.group)


def effective_floor(query, selection):
    settings = query.patrol_settings or {}
    for key in ('confidence_floor', 'min_confidence'):
        if key in settings and settings[key] is not None:
            return number(settings[key], 'confidence floor', 0, 1)
    recorded = (selection.risk_summary or {}).get('confidence_floor')
    if recorded is not None:
        return number(recorded, 'confidence floor', 0, 1)
    return None


def issue(query, selection):
    good = []
    threshold = number(query.patrol_settings.get('priority_confidence', .7), 'priority confidence', 0, 1)
    floor = effective_floor(query, selection)
    for hit in selection.nominated_zones:
        try:
            inspection = PatrolCard.from_hit(hit, query.at, query.patrol_settings)
            if floor is not None and inspection.confidence < floor:
                continue
            # Defensive bound: the scheduler already clamps, but never emit a
            # recheck moment past the plot deadline or the shift interval.
            if inspection.cycle > hit.record.until:
                inspection = PatrolCard(inspection.sensor, inspection.action, hit.record.until,
                                        inspection.confidence, inspection.features, inspection.group)
            max_interval = (query.patrol_settings or {}).get('max_recheck_seconds')
            if max_interval is not None and inspection.cycle > query.at + parse_integer(
                    max_interval, 'max recheck seconds', 1, 86400):
                continue
        except (InputError, KeyError):
            continue
        good.append({'id': hit.record.key, 'group': inspection.group, 'sensor': inspection.sensor,
                     'instruction': inspection.action,
                     'reading_deadline': hit.record.until,
                     'recheck_at': inspection.cycle, 'confidence': inspection.confidence,
                     'source': inspection.features, 'priority': inspection.confidence >= threshold})
    if not good:
        return Instruction.manual('request-orchard-station-readings', selection_cause=selection.cause)
    headline = 'verify-sensor-baseline' if all(item['source'] == 'stable-baseline' for item in good) else 'dispatch-orchard-patrol'
    group_policy = (selection.risk_summary or {}).get('group_policy', {})
    return Instruction(headline, tuple(good), ('record-independent-temperature',),
                       details={'requires_manual_reading': sum(item['instruction'] == 'verify-with-handheld' for item in good),
                                'group_policy': group_policy})


def probe_ledger(items):
    """Per-probe accounting over dispatch rows (several plots may share a probe)."""
    ledger = {}
    for item in items:
        sensor = item['sensor']
        entry = ledger.setdefault(sensor, {'sensor': sensor, 'order_count': 0, 'plot_ids': [],
                                           'recheck_points': []})
        entry['order_count'] += 1
        entry['plot_ids'].append(item['id'])
        entry['recheck_points'].append(item['recheck_at'])
    report = {}
    for sensor, entry in ledger.items():
        points = entry.pop('recheck_points')
        report[sensor] = {'sensor': sensor, 'order_count': entry['order_count'],
                          'plot_ids': tuple(entry['plot_ids']), 'earliest_recheck_at': min(points)}
    return report


def reconcile_probes(items, checklist):
    """Reconcile probe statistics between the dispatch and the recheck list.

    ``items`` are the dispatch orders (one row per plot; a probe can repeat).
    ``checklist`` is ``ops_check``'s deduplicated ``next_inspections`` (one row
    per distinct probe). The two sides must describe exactly the same probes.
    """
    dispatch = probe_ledger(items)
    checklist_rows = {row['location']: row for row in checklist}
    dispatch_probes = set(dispatch)
    checklist_probes = set(checklist_rows)
    shared = [dict(dispatch[s]) for s in sorted(dispatch) if dispatch[s]['order_count'] > 1]
    for entry in shared:
        entry['plot_ids'] = list(entry['plot_ids'])
    return {'dispatch_order_count': len(items),
            'dispatch_probe_count': len(dispatch),
            'checklist_entry_count': len(checklist),
            'checklist_probe_count': len(checklist_rows),
            'probe_order_counts': {sensor: entry['order_count'] for sensor, entry in sorted(dispatch.items())},
            'shared_probe_count': len(shared),
            'shared_probes': shared,
            'probes_only_in_dispatch': sorted(dispatch_probes - checklist_probes),
            'probes_only_in_checklist': sorted(checklist_probes - dispatch_probes),
            'totals_match': (dispatch_probes == checklist_probes
                             and sum(entry['order_count'] for entry in dispatch.values()) == len(items)
                             and len(checklist) == len(checklist_rows))}


def checks_for(instruction):
    queue = {}
    costs = Counter()
    for check in instruction.items:
        name = check['sensor']
        next_point = check['recheck_at']
        queue[name] = min(queue.get(name, next_point), next_point)
        costs.update([check['instruction']])
    ledger = probe_ledger(instruction.items)
    return {'earliest_recheck': min(queue.values(), default=None),
            'checks_by_instruction': dict(costs),
            'priority_stations': sorted({item['sensor'] for item in instruction.items if item['priority']}),
            'probe_count': len(queue),
            'probe_order_counts': {sensor: entry['order_count'] for sensor, entry in sorted(ledger.items())}}


def ops_check(brief, items):
    visited = set()
    by_round = []
    verified_sources = set()
    for task in sorted(items, key=lambda item: (item['recheck_at'], -item['confidence'], item['sensor'])):
        source = task['source']
        verified_sources.add(source)
        if task['sensor'] in visited:
            continue
        visited.add(task['sensor'])
        by_round.append({'at': task['recheck_at'], 'location': task['sensor'],
                         'reading_required': source == 'stable-baseline',
                         'severity': 3 if task['priority'] else 1})
    ledger = probe_ledger(items)
    return {'next_inspections': by_round, 'used_feature_schemas': sorted(verified_sources),
            'manual_measurement_count': sum(order['reading_required'] for order in by_round),
            'probe_count': len(visited),
            'probe_order_counts': {sensor: entry['order_count'] for sensor, entry in sorted(ledger.items())}}
