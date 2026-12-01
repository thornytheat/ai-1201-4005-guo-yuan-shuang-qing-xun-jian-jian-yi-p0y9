from collections import Counter, defaultdict
from dataclasses import replace
from math import sqrt
from ..domain import InputError, finite_unit, number, wording
from .contracts import Selection, sigmoid


def read_features(record, config):
    station_details = record.station_details
    source = 'stable-baseline'
    raw = station_details.get('baseline', config.get('baseline', .4))
    if 'signal' in station_details and station_details.get('signal_compatible', True):
        raw = station_details['signal']
        source = f'schema-{station_details["signal_schema"]}'
    low = number(config.get('supported_min', -10), 'calibration lower')
    high = number(config.get('supported_max', 10), 'calibration upper', low)
    value = number(raw, 'observed signal')
    if not low <= value <= high:
        raise InputError('unseen signal range')
    pivot = number(config.get('pivot', 0), 'calibration intercept')
    temperature = number(config.get('temperature', 1), 'temperature', .001, 1000)
    return sigmoid((value-pivot)/temperature), source


def resolve_dispatch_confidence(hit, fallback=None):
    """Confidence a plot carries into the night dispatch.

    An explicit per-plot ``meta.confidence`` is authoritative when present:
    missing (``None``), NaN/Infinity or out-of-range values disqualify the
    plot. Otherwise the calibrated probability ``fallback`` (the feature
    pipeline's sigmoid estimate) is used.
    """
    details = hit.record.station_details
    if 'confidence' in details:
        confidence = finite_unit(details['confidence'])
        if confidence is None:
            marker = details['confidence']
            label = 'NaN' if isinstance(marker, float) and marker != marker else 'missing'
            raise InputError(f'plot confidence {label}')
        return confidence
    confidence = finite_unit(hit.readings_basis.get('calibrated_probability', fallback))
    if confidence is None:
        raise InputError('calibrated confidence missing or not finite')
    return confidence


def resolve_probe(hit):
    """The bound probe identifier for a plot; empty when no valid probe."""
    sensor = wording(hit.record.station_details.get('sensor', ''), 'sensor', 120)
    return sensor


def request_confidence_floor(query):
    settings = getattr(query, 'patrol_settings', {}) or {}
    for key in ('confidence_floor', 'min_confidence'):
        if key in settings and settings[key] is not None:
            return number(settings[key], 'confidence floor', 0, 1)
    return None


def _cap_value(raw):
    """Validate a per-group ceiling as a positive integer in [1, 20]."""
    if type(raw) is not int or not 1 <= raw <= 20:
        raise InputError('maximum per group: expected integer in [1, 20]')
    return raw


def resolve_group_cap(query, config, tune):
    """Resolve the crop-group ceiling for one duty ticket.

    The release ranking policy carries the validated ``group_cap`` tuning
    (default 2, see ``RankTuning``). A request context may switch the ceiling
    off for an emergency concentration ticket (``group_cap_enabled: false`` or
    ``group_cap: 0``) or supply its own positive cap. The ceiling only bites
    once several crop groups have qualified plots (see ``balance_groups``).
    """
    settings = getattr(query, 'patrol_settings', {}) or {}

    nested = settings.get('group_policy')
    if not isinstance(nested, dict):
        nested = settings.get('crop_group_cap') if isinstance(settings.get('crop_group_cap'), dict) else None
    if nested:
        if nested.get('enabled') is False:
            return {'enabled': False, 'cap': None, 'source': 'request-policy'}
        for key in ('max_per_group', 'group_cap', 'cap', 'limit'):
            if key in nested:
                return {'enabled': True, 'cap': _cap_value(nested[key]), 'source': 'request-policy'}

    if settings.get('group_cap_enabled') is False or settings.get('crop_group_cap_enabled') is False:
        return {'enabled': False, 'cap': None, 'source': 'request'}
    if settings.get('group_cap_enabled') is True or settings.get('crop_group_cap_enabled') is True:
        return {'enabled': True, 'cap': tune.diversity, 'source': 'request-flag'}

    for key in ('group_cap', 'crop_group_cap', 'crop_group_limit', 'max_per_group', 'group_limit'):
        if key in settings:
            raw = settings[key]
            if raw is False or raw == 0:
                return {'enabled': False, 'cap': None, 'source': 'request'}
            return {'enabled': True, 'cap': _cap_value(raw), 'source': 'request'}

    if isinstance(config, dict) and 'group_cap' in config:
        return {'enabled': True, 'cap': tune.diversity, 'source': 'ranking'}
    return {'enabled': True, 'cap': tune.diversity, 'source': 'ranking-default'}


def balance_groups(ordered, limit, plan):
    """Choose up to ``limit`` ranked plots under the crop-group ceiling.

    Concentration is allowed when only one crop group has qualified plots:
    all slots may then go to that (heaviest-hit) group. Once at least two
    groups have qualified plots the per-group cap is a hard ceiling, so a
    single fruit-tree group can never occupy the whole dispatch beyond it.
    Selection stays in global rank order (highest risk first) within quota.
    """
    members = defaultdict(list)
    for hit in ordered:
        members[hit.record.group].append(hit.record.key)
    groups_present = sorted(members)
    cap = plan.get('cap') if plan.get('enabled') else None
    binding = plan.get('enabled') and cap is not None and len(groups_present) >= 2

    if not binding:
        chosen = tuple(ordered[:limit])
        counts = Counter(hit.record.group for hit in chosen)
        evidence = {'enabled': bool(plan.get('enabled')), 'applied': False, 'cap': cap,
                    'mode': 'concentrated' if len(groups_present) <= 1 else 'uncapped',
                    'source': plan.get('source'), 'qualified_groups': groups_present,
                    'group_counts': dict(counts), 'cap_skipped': 0,
                    'reason': 'single-qualified-group' if len(groups_present) == 1 else 'cap-disabled'}
        return chosen, evidence

    per_group = Counter()
    chosen = []
    skipped = 0
    for hit in ordered:
        group = hit.record.group
        if per_group[group] >= cap:
            skipped += 1
            continue
        if len(chosen) >= limit:
            break
        chosen.append(hit)
        per_group[group] += 1
    evidence = {'enabled': True, 'applied': True, 'cap': cap, 'mode': 'balanced',
                'source': plan.get('source'), 'qualified_groups': groups_present,
                'group_counts': dict(per_group),
                'oversubscribed_groups': {group: len(keys) for group, keys in members.items() if len(keys) > cap},
                'cap_skipped': skipped, 'reason': 'group-cap'}
    return tuple(chosen), evidence


def choose(query, offers, source, tune, config):
    floor = number(config.get('probability_floor', .15), 'probability floor', 0, 1)
    context_floor = request_confidence_floor(query)
    if context_floor is not None:
        floor = context_floor
    scored = []
    exclusions = {'out-of-domain': 0, 'below-confidence': 0, 'confidence-invalid': 0,
                  'missing-probe': 0, 'group-cap': 0}
    for hit in offers:
        try:
            estimated, origin = read_features(hit.record, config)
        except InputError:
            exclusions['out-of-domain'] += 1
            continue
        try:
            confidence = resolve_dispatch_confidence(hit, fallback=estimated)
        except InputError:
            exclusions['confidence-invalid'] += 1
            continue
        if confidence < floor:
            exclusions['below-confidence'] += 1
            continue
        try:
            sensor = resolve_probe(hit)
        except InputError:
            sensor = ''
        if not sensor:
            exclusions['missing-probe'] += 1
            continue
        recall, recent = tune.values(hit, query)
        weight = .67*estimated + .23*recall/(1+recall) + .1*recent
        signals = hit.readings_basis | {'calibrated_probability': round(estimated, 6),
                                        'feature_source': origin,
                                        'dispatch_confidence': round(confidence, 6),
                                        'bound_probe': sensor}
        scored.append(replace(hit, score=weight, readings_basis=signals))
    if not scored:
        return Selection.absent('no-reliable-feature', exclusions=exclusions, confidence_floor=floor)
    ordering = sorted(scored, key=lambda option: (-option.score, option.record.key))
    plan = resolve_group_cap(query, config, tune)
    selected, group_evidence = balance_groups(ordering, query.limit, plan)
    exclusions['group-cap'] += group_evidence.get('cap_skipped', 0)
    summary = {'exclusions': exclusions, 'confidence_floor': floor, 'group_policy': group_evidence}
    if not selected:
        return Selection.absent('no-reliable-feature', **summary)
    return Selection(tuple(selected), summary)


def decision_metrics(query, selected, tuning):
    sources = {}
    confidence = []
    for item in selected.nominated_zones:
        origin = item.readings_basis['feature_source']
        probability = item.readings_basis['calibrated_probability']
        confidence.append(probability)
        sources[origin] = sources.get(origin,0)+1
    count = len(confidence)
    return {'source_counts':sources,'average_confidence':round(sum(confidence)/count,6) if count else None,
            'confidence_range':[min(confidence),max(confidence)] if count else [],
            'fallback_used':sources.get('stable-baseline',0)>0}




def final_policy(query, chosen):
    from collections import Counter
    from dataclasses import replace
    from math import sqrt

    routing = Counter()
    calibrated = []
    samples = []
    for forecast in chosen.nominated_zones:
        plot = forecast.record.station_details
        risk = forecast.readings_basis.get('calibrated_probability',0)
        source = forecast.readings_basis.get('feature_source','')
        latest = plot.get('signal_at') if source!='stable-baseline' else None
        duration = plot.get('recheck_seconds',900)
        expiry = min(query.at+duration,forecast.record.until)
        coverage = plot.get('coverage',1)
        uncertainty = sqrt(max(0,risk*(1-risk))) * (1+(1-coverage))
        routing['field' if latest is None else 'sensor'] += 1
        samples.append(expiry)
        review = {'exposure_time':latest,'review_before':expiry,
                  'coverage_weight':round(coverage,3),'uncertainty':round(uncertainty,6)}
        calibrated.append(replace(forecast,readings_basis=forecast.readings_basis | {'field_review':review}))
    return replace(chosen,nominated_zones=tuple(calibrated),risk_summary=chosen.risk_summary | {
        'reading_requirements':dict(routing),'next_zone_deadline':min(samples,default=None)})
