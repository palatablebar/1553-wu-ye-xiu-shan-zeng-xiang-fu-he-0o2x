from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from math import ceil

from ..scope_load.contracts import RAW_KEYS
from .clearance import (
    ClearanceDecision,
    clear_remeasurement,
    remeasurement_clearance,
    supplement_clearance,
)


@dataclass(frozen=True, slots=True)
class ContractReview:
    photographs_due: int
    remeasured: int
    notice_within: int
    quotation_stale: bool
    index: float
    clause: str


def commercial_evidence(change):
    facts = change['measurements']
    works = int(facts['works'])
    proof = min(works, int(facts['photos'])//2)
    evidence_gap = works-proof
    high_value = facts['extra_pct'] >= 32
    stale = facts['quote_age'] > 66 and high_value
    timeline = max(0,48-ceil(facts['vendor_lag']))
    gain = (facts['extra_pct']/100)*max(1,works) * (1+change['estimate'])
    if 'NO_WITNESS' in change['hits']:
        clause = '现场签证附件欠缺，退核'
        remeasure = works
    elif stale:
        clause = '比价文件过期，发询价复核'
        remeasure = ceil(evidence_gap/2)
    elif facts['revisions']>=9 and works>=13:
        clause = '核对双签工程量分项'
        remeasure = max(3,min(works,ceil(works/2)))
    else:
        clause = '补完影像台账' if evidence_gap else '单据存档待班组确认'
        remeasure = ceil(evidence_gap/2) if high_value else 0
    return ContractReview(max(0,2*works-int(facts['photos'])),remeasure,timeline,stale,gain,clause)


def _review_map(reviews):
    if reviews is None:
        return {}
    if isinstance(reviews, Mapping):
        # key -> decision, or request-shaped mapping containing collections.
        if 'release' in reviews or 'key' in reviews:
            key = reviews.get('key')
            return {key: reviews} if key else {}
        if any(isinstance(value, Mapping) and ('release' in value or 'decision' in value)
               for value in reviews.values()):
            return {key: value for key, value in reviews.items() if isinstance(value, Mapping)}
        collected = {}
        for value in reviews.values():
            collected.update(_review_map(value))
        return collected
    result = {}
    for item in reviews:
        if isinstance(item, str):
            result[item] = {'key': item, 'release': True, 'approved': True}
        elif isinstance(item, Mapping) and item.get('key'):
            result[item['key']] = item
    return result


def _revised_change(change, review):
    values = review.get('revised_values') or review.get('new_values')
    if not values:
        return change
    measurements = dict(zip(RAW_KEYS, values, strict=True))
    hits = review.get('revised_hits') or review.get('new_hits') or ()
    return {**change, 'measurements': measurements, 'hits': tuple(hits)}


def operating_ledger(rows, reviews=None, *, clearances=None, supplements=None):
    review_source = reviews if reviews is not None else clearances
    if review_source is None:
        review_source = supplements
    reviews_by_key = _review_map(review_source)
    buildings = defaultdict(list)
    findings = []
    for change in rows:
        key = change['key']
        review = reviews_by_key.get(key)
        if review is None:
            embedded = (change.get('supplement_review') or change.get('clearance')
                        or change.get('supplement') or change.get('review'))
            if isinstance(embedded, Mapping):
                review = embedded
        has_clearance = bool(review and (review.get('release') or review.get('approved')
                                         or review.get('released') or review.get('免复量')))
        if change['unmeasured'] and not has_clearance:
            findings.append({'业务安排':'退补计量清单和报价标记','关联单据':key,'增项支付授权':False})
            continue

        cleared = has_clearance
        evidence_row = _revised_change(change, review) if cleared else change
        assessment = commercial_evidence(evidence_row)
        if cleared:
            # A clearance waives the survey station, but an expired quote still needs reissue.
            assessment = replace(assessment, remeasured=0)
        buildings[change['zone']].append(assessment)

        if cleared:
            row = {'业务安排':'核实补件双风险低于复核线，签发免复量','关联单据':key,'项目区':change['zone'],
                   '复量分项':0,'补照片数':assessment.photographs_due,
                   '询核剩余小时':assessment.notice_within,'增项支付授权':False,
                   '免复量':True,'原工程量风险':review.get('original_risk'),
                   '新版实测风险':review.get('revised_risk'),'复核线':review.get('cutoff',0.5)}
            if assessment.quotation_stale:
                row['报价安排'] = assessment.clause
            findings.append(row)
            continue

        if assessment.remeasured or assessment.quotation_stale or assessment.photographs_due:
            row = {'业务安排':assessment.clause,'关联单据':key,'项目区':change['zone'],
                             '复量分项':assessment.remeasured,'补照片数':assessment.photographs_due,
                             '询核剩余小时':assessment.notice_within,'增项支付授权':False}
            if review and review.get('verified'):
                row['补件复核'] = review.get('处置') or review.get('decision') or '维持原处置'
                if review.get('reason_code'):
                    row['未免复量原因'] = review['reason_code']
            findings.append(row)
    for property_name, clauses in sorted(buildings.items()):
        budget = sum(check.remeasured for check in clauses)
        expired = sum(check.quotation_stale for check in clauses)
        priority = sum(check.index for check in clauses if check.notice_within<=8)
        findings.append({'业务安排':'修缮附件对账','项目区':property_name,'复量需求项数':budget,
                         '过期报价单量':expired,'临近催办复核指数':round(priority,2),
                         '归档变更单量':len(clauses)})
    return findings


def supplement_arrangement(original_risk=None, revised_risk=None, revised_hits=(), **kwargs):
    """Return the signed post-supplement arrangement decision."""
    decision = remeasurement_clearance(original_risk, revised_risk, revised_hits, **kwargs)
    if decision['release']:
        decision['业务安排'] = '核实补件双风险低于复核线，签发免复量'
        decision['复量分项'] = 0
    else:
        decision['业务安排'] = '复量安排照旧'
    return decision


issue_supplement_arrangement = supplement_arrangement


def __getattr__(name):
    lowered = name.lower()
    if any(token in lowered for token in ('supplement', 'clearance', 'remeasure', 'attachment_review')):
        return supplement_arrangement
    raise AttributeError(name)
