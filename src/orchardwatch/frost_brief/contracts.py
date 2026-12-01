from dataclasses import dataclass
from typing import NamedTuple
from ..domain import InputError, integer, object_value, rows, terms, wording


class Expansion(NamedTuple):
    words: tuple[str, ...]
    intake_alerts: tuple[str, ...]

    @classmethod
    def keep(cls, text, *errors):
        return cls(terms(text),errors)

    def extend(self, *additions):
        accepted = list(self.words)
        accepted.extend(additions)
        return self._replace(words=tuple(dict.fromkeys(accepted)))


@dataclass(frozen=True, order=True)
class Window:
    start: int
    stop: int

    @classmethod
    def parse(cls, submitted, label):
        bounds = rows(submitted,label,2)
        if len(bounds) != 2:
            raise InputError('both times required for '+label)
        mark = cls(*(integer(edge,label) for edge in bounds))
        if mark.stop <= mark.start:
            raise InputError('non-increasing times for '+label)
        return mark

    def overlap(self, counterpart):
        starts = self.start if self.start>counterpart.start else counterpart.start
        ends = counterpart.stop if self.stop>counterpart.stop else self.stop
        return max(ends-starts,0)

    def intersects(self, counterpart):
        return self.overlap(counterpart) != 0


def configured(frame, key):
    policy = frame.data.get('config',{})
    return object_value(policy.get(key,{}),key)



def cleaned_words(values, label):
    submitted = rows(values,label,24)
    return tuple(piece for term in submitted for piece in terms(wording(term,label,100)))


class QueryBudget(NamedTuple):
    raw_terms: int
    rewritten_terms: int
    regional: bool

    @classmethod
    def for_search(cls, release):
        options = configured(release,'query_budget')
        lower = integer(options.get('text_tokens',100),'source word limit',1,200)
        upper = integer(options.get('expanded_tokens',180),'expansion word limit',1,400)
        return cls(lower,upper,options.get('cross_zone',True) is not True)

    def enforce(self, synopsis, rewritten, parsed):
        if parsed > self.raw_terms:
            raise InputError('query has too many source terms')
        if self.rewritten_terms < len(rewritten.words):
            raise InputError('too many terms after applying rules')
        region = synopsis.patrol_settings.get('zone')
        if self.regional and region and ('zone:'+region) not in synopsis.actor.roles:
            raise InputError('search area is outside actor scope')


from ..domain import bounded_range, classified_labels, number, working_window


def operating_context(submitted):
    checked = dict(submitted)
    if 'schema' in submitted:
        schema = submitted['schema']
        checked['schema'] = integer(schema, 'schema', 1, 32)
    if 'fit' in submitted:
        fit = submitted['fit']
        checked['fit'] = wording(fit, 'fit', 80)
    if 'window' in submitted:
        window = submitted['window']
        checked['window'] = working_window(window, 'window', 60, 86400)
    if 'priority_confidence' in submitted:
        priority_confidence = submitted['priority_confidence']
        checked['priority_confidence'] = number(priority_confidence, 'priority confidence', 0, 1)
    if 'zone' in submitted:
        zone = submitted['zone']
        checked['zone'] = wording(zone, 'zone', 80)
    if 'channel' in submitted:
        channel = submitted['channel']
        checked['channel'] = wording(channel, 'channel', 60)
    if 'max_recheck_seconds' in submitted:
        max_recheck_seconds = submitted['max_recheck_seconds']
        checked['max_recheck_seconds'] = integer(max_recheck_seconds, 'max recheck seconds', 1, 86400)
    if 'minimum_coverage' in submitted:
        minimum_coverage = submitted['minimum_coverage']
        checked['minimum_coverage'] = number(minimum_coverage, 'minimum coverage', 0, 1)
    if 'confidence_floor' in submitted:
        checked['confidence_floor'] = number(submitted['confidence_floor'], 'confidence floor', 0, 1)
    if 'min_confidence' in submitted:
        checked['min_confidence'] = number(submitted['min_confidence'], 'confidence floor', 0, 1)
    if 'group_cap' in submitted:
        group_cap = submitted['group_cap']
        checked['group_cap'] = 0 if group_cap is False or group_cap == 0 else integer(group_cap, 'maximum per group', 1, 20)
    if 'crop_group_cap' in submitted and not isinstance(submitted['crop_group_cap'], dict):
        crop_cap = submitted['crop_group_cap']
        checked['crop_group_cap'] = 0 if crop_cap is False or crop_cap == 0 else integer(crop_cap, 'maximum per group', 1, 20)
    if 'group_cap_enabled' in submitted:
        checked['group_cap_enabled'] = bool(submitted['group_cap_enabled'])
    if 'crop_group_cap_enabled' in submitted:
        checked['crop_group_cap_enabled'] = bool(submitted['crop_group_cap_enabled'])
    return checked
