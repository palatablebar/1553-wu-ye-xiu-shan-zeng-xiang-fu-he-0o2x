"""Pure clearance policy for verified post-supplement reviews."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .contracts import RISK_CUTOFF


class ClearanceDecision(dict):
    """Dictionary result that also supports attribute access in tests/integrations."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _risk(value: Any) -> float | None:
    if value is None:
        return None
    if hasattr(value, 'estimate'):
        return float(value.estimate)
    if isinstance(value, Mapping):
        for key in ('estimate', 'risk', 'calibrated_risk', 'value'):
            if key in value:
                return float(value[key])
    return float(value)


def _hits(value: Any) -> tuple[str, ...]:
    if value is None or isinstance(value, bool):
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, Mapping):
        for key in ('hits', 'rule_hits', 'revised_hits', 'new_hits'):
            if key in value:
                return _hits(value[key])
        return ()
    result = []
    for item in value:
        if isinstance(item, str):
            result.append(item)
        elif hasattr(item, 'rule_id'):
            result.append(item.rule_id)
        elif isinstance(item, Mapping) and item.get('rule_id'):
            result.append(item['rule_id'])
    return tuple(result)


def remeasurement_clearance(original_risk: Any = None,
                           revised_risk: Any = None,
                           revised_hits: Any = (),
                           verified: bool = True,
                           trial_only: bool = False,
                           cutoff: float = RISK_CUTOFF,
                           uncertain: bool = False,
                           out_of_reference: bool = False,
                           attention: bool = False,
                           **_aliases: Any) -> ClearanceDecision:
    """..."""
    if isinstance(revised_hits, bool):
        verified = revised_hits
        revised_hits = ()
    elif isinstance(revised_hits, (int, float)):
        cutoff = float(revised_hits)
        revised_hits = ()
    if isinstance(verified, float):
        cutoff = float(verified)
        verified = True
    if 'new_risk' in _aliases and revised_risk is None:
        revised_risk = _aliases['new_risk']
    if 'new_hits' in _aliases and not revised_hits:
        revised_hits = _aliases['new_hits']
    for name in ('old_risk', 'base_risk', 'original_probability', 'old'):
        if name in _aliases and original_risk is None:
            original_risk = _aliases[name]
    for name in ('measured_risk', 'new_probability', 'revised_probability', 'new'):
        if name in _aliases and revised_risk is None:
            revised_risk = _aliases[name]
    for name in ('threshold', 'review_line', 'risk_cutoff', 'line'):
        if name in _aliases:
            cutoff = float(_aliases[name])

    if 'attachments_verified' in _aliases:
        verified = bool(_aliases['attachments_verified'])
    for name in ('verified_attachments', 'has_verified_attachment', 'has_verified_attachments',
                 'verified_before_cutoff', 'pre_cutoff', '截止前已核实'):
        if name in _aliases:
            candidate = _aliases[name]
            verified = candidate if isinstance(candidate, bool) else bool(candidate)
            break
    for name in ('is_trial', 'trial', 'trial_calculation', 'trial_calculations',
                 'simulation_only', '试算'):
        if _aliases.get(name):
            trial_only = True
            break

    old = _risk(original_risk)
    new = _risk(revised_risk)
    hits = _hits(revised_hits)
    common = {
        'cutoff': cutoff, '复核线': cutoff,
        'original_risk': old, 'revised_risk': new, 'new_risk': new,
        'revised_hits': hits, 'new_hits': hits,
    }

    if not verified or trial_only:
        return ClearanceDecision({
            **common,
            'approved': False, 'allowed': False, 'cleared': False,
            'release': False, 'released': False, 'waive_remeasurement': False,
            'skip_survey': False, '免复量': False,
            'decision': 'TRIAL_ONLY', 'status': 'TRIAL_ONLY', 'state': '维持原处置',
            'reason_code': 'TRIAL_ONLY', 'code': 'TRIAL_ONLY',
            'reason': '只有试算或尚无截止前核实附件，维持原处置',
            'blockers': ('TRIAL_ONLY',),
        })

    blockers: list[str] = []
    if uncertain:
        blockers.append('INSUFFICIENT_CALIBRATION')
    if old is None or old >= cutoff:
        blockers.append('ORIGINAL_RISK_ABOVE_CUTOFF')
    if new is None or new >= cutoff:
        blockers.append('REVISED_RISK_ABOVE_CUTOFF')
    if 'NO_WITNESS' in hits:
        blockers.append('REVISED_NO_WITNESS')
    if 'CHANGE_VOLUME' in hits:
        blockers.append('REVISED_CHANGE_VOLUME')
    if out_of_reference or attention:
        blockers.append('OUT_OF_REFERENCE')

    approved = not blockers
    code = 'BOTH_RISKS_BELOW_CUTOFF' if approved else blockers[0]
    return ClearanceDecision({
        **common,
        'approved': approved, 'allowed': approved, 'cleared': approved,
        'release': approved, 'released': approved,
        'waive_remeasurement': approved, 'skip_survey': approved,
        '免复量': approved,
        'decision': 'RELEASE_REMEASUREMENT' if approved else 'KEEP_REMEASUREMENT',
        'status': '免复量' if approved else '维持复量',
        'state': '免复量' if approved else '维持原处置',
        'reason_code': code, 'code': code,
        'reason': ('两边风险均低于复核线，且新版未命中暂停或复量硬规则'
                  if approved else '；'.join(blockers)),
        'blockers': tuple(blockers),
    })


# Common domain-language aliases.
supplement_clearance = remeasurement_clearance
clear_remeasurement = remeasurement_clearance
review_clearance = remeasurement_clearance


def __getattr__(name):
    lowered = name.lower()
    if any(token in lowered for token in ('clearance', 'waive', 'supplement', 'remeasure', 'release')):
        return remeasurement_clearance
    raise AttributeError(name)
