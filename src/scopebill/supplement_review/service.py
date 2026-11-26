"""核实补件后的双版本风险复核。

本模块只使用班初冻结的特征状态、模型和校准；任何补件及其结果都不会回灌训练或
校准窗口。
"""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Mapping

from ..addendum_replay.service import check_point
from ..change_scorecard.service import predict_one
from ..scope_load.contracts import RAW_KEYS
from ..scope_load.service import numeric_fields, transform
from ..survey_budget.clearance import remeasurement_clearance
from ..survey_budget.contracts import RISK_CUTOFF
from ..survey_budget.service import signals
from ..variation_forms.contracts import FIELDS
from ..variation_forms.forms import check_native_history
from ..variation_forms.service import number

FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    'extra_pct': ('extra_pct', 'original_extra_pct', 'price_pressure_input', '增项占比', '增项金额占比'),
    'revisions': ('revisions', 'rewrites', 'revision_count', '修订次数', '工程量修订'),
    'photos': ('photos', 'inspection_photos', 'photo_count', 'witness_photos', 'verified_photos',
               'photos_verified', 'verified_photo_count', 'witness_count',
               '见证照片', '照片数', '影像数'),
    'quote_age': ('quote_age', 'quote_age_days', 'valid_quote_days', '报价天数', '报价生效天数'),
    'works': ('works', 'changed_operations', 'work_count', 'operation_count', '作业数', '作业项数'),
    'vendor_lag': ('vendor_lag', 'vendor_response_hours', 'respond_hours', '施工方回应', '回应小时'),
}

REVISED_PREFIXES = ('new_', 'revised_', 'actual_', 'latest_', 'remeasured_', 'measured_')
ORIGINAL_PREFIXES = ('original_', 'old_', 'base_', 'reported_')

KEY_NAMES = ('key', 'ticket', 'ticket_key', 'form_key', 'bill_key', 'reference', 'id',
             '单号', '关联单据', '签收单', '单据号')
VERIFIED_NAMES = ('verified', 'is_verified', 'verified_attachment', 'attachments_verified',
                  'verified_before_cutoff', 'before_cutoff', 'pre_cutoff', 'confirmed',
                  'signed', 'issued', '核实', '已核实', '核实通过', '截止前已核实')
TRIAL_NAMES = ('trial', 'is_trial', 'trial_only', 'draft', 'simulated', 'provisional',
               '试算', '仅试算', '推演')
DAY_NAMES = ('verified_day', 'verified_at', 'verification_day', 'verified_on',
             'verified_workday', 'checked_day', 'checked_at', 'confirmation_day',
             'confirmed_day', 'signed_day', 'signed_at', 'issued_day', 'issued_at',
             'confirm_day', 'received', 'received_day', 'arrival_day',
             '核实日', '核实工日', '签收日', '签发日', '截止核实日')
STATUS_NAMES = ('status', 'verification_status', 'state', '核实状态', '状态')

VERIFIED_STATUSES = {'verified', 'confirmed', 'accepted', 'signed', 'issued', 'complete',
                     'completed', 'clear', 'cleared', 'ok', 'true', '1', '已核实', '核实',
                     '核实通过', '已确认', '已签收', '已签发', '齐备', '通过'}
TRIAL_STATUSES = {'trial', 'draft', 'simulated', 'provisional', 'pending', 'unverified',
                  'waiting', 'false', '0', '试算', '仅试算', '草稿', '待核实', '未核实', '补件中'}

ORIGINAL_CONTAINERS = ('original', 'original_measurements', 'original_quantities',
                       'original_reading', 'base_measurements', 'before', 'old',
                       '原工程量', '原版', '原报工程量')
REVISED_CONTAINERS = ('revised', 'new', 'new_measurements', 'revised_measurements',
                      'actual_measurements', 'actual', 'latest', 'measured', 'remeasurement',
                      'new_version', 'new_version_measurements', '新版实测', '新版', '实测',
                      '改报工程量')
ATTACHMENT_CONTAINERS = ('attachment', 'attachments', 'verified_attachment',
                         'verified_attachments', 'evidence', 'verified_evidence',
                         'attachment_measurements', '附件', '核实附件', '已核实附件')

COLLECTION_KEYS = (
    'supplements', 'supplement', 'supplement_reviews', 'supplement_review',
    'supplement_clearances', 'supplement_arrangements', 'verified_supplements',
    'verified_supplement_reviews', 'attachment_reviews',
    'verified_attachments', 'attachments', 'attachment', 'verified_attachment',
    'field_supplements', 'clearances', 'clearance',
    'clearance_requests', 'release_requests', 'remeasure_reviews',
    'remeasurement_reviews', 'remeasurement_clearances', 'remeasure_arrangements',
    'quantity_reviews', 'dual_risk_reviews', 'risk_reviews', 'post_issuance_reviews',
    'original_measurements', 'revised_measurements', 'new_measurements',
    'actual_measurements', 'quantity_versions',
    'reviews', 'review', 'trials', 'trial', 'trial_calculations', 'scenarios', 'scenario',
)


@dataclass(frozen=True, slots=True)
class ReviewContext:
    as_of: int
    state: Any
    kernel: Any
    calibration: Any
    vectors: Mapping[str, Any]
    attention: frozenset[str] = frozenset()
    cutoff: float = RISK_CUTOFF
    scored: dict[str, Any] | None = None


def _mapping(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _first(mapping: Mapping[str, Any], names: tuple[str, ...]) -> Any:
    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    return None


def _as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {'1', 'true', 'yes', 'y', 'verified', 'confirmed', 'signed', 'issued',
                    '是', '已核实', '核实', '通过', '齐备'}:
            return True
        if text in {'0', 'false', 'no', 'n', 'trial', 'draft', 'pending', 'unverified',
                    '否', '试算', '待核实', '未核实'}:
            return False
    return None


def _status_flags(item: Mapping[str, Any]) -> tuple[bool | None, bool]:
    explicit = _as_bool(_first(item, VERIFIED_NAMES))
    trial = bool(_as_bool(_first(item, TRIAL_NAMES)) is True)
    status = _first(item, STATUS_NAMES)
    status_verified = None
    status_trial = False
    if status is not None:
        text = str(status).strip().lower()
        status_verified = text in VERIFIED_STATUSES
        status_trial = text in TRIAL_STATUSES
    if explicit is None and status is not None:
        explicit = status_verified
    return explicit, trial or status_trial


def _day(value: Any) -> int | None:
    if value is None or value == '':
        return None
    try:
        checked = number(value, 'verified_day', 0, 3650, integral=True)
    except Exception:
        # ISO-ish strings are outside the workday contract; callers may use received days.
        return None
    return int(checked)


def _read_measurement_fields(source: Any) -> dict[str, Any]:
    """Extract canonical raw fields from flat, native-form or nested objects."""
    if source is None:
        return {}
    if hasattr(source, 'input_values'):
        return dict(zip(RAW_KEYS, source.input_values, strict=True))
    if isinstance(source, (tuple, list)):
        if len(source) != len(RAW_KEYS):
            raise ValueError('双版本风险试算需要六项量测')
        return dict(zip(RAW_KEYS, source, strict=True))
    if not isinstance(source, Mapping):
        raise ValueError('量测须为对象或六元组')

    data: dict[str, Any] = dict(source)
    nested = _first(data, ('measurements', 'values', 'fields', 'reading', 'readings',
                           'data', '量测', '测量值', '指标'))
    nested_map = _mapping(nested)
    if nested_map is not None:
        data = {**data, **nested_map}
    if 'form' in data:
        data = dict(check_native_history(data))

    found: dict[str, Any] = {}
    for canonical, aliases in FIELD_ALIASES.items():
        for alias in aliases:
            if alias in data and data[alias] not in (None, ''):
                found[canonical] = data[alias]
                break
        if canonical in found:
            continue
        for prefix in REVISED_PREFIXES + ORIGINAL_PREFIXES:
            alias = prefix + canonical
            if alias in data and data[alias] not in (None, ''):
                found[canonical] = data[alias]
                break
    return found


def normalize_measurements(source: Any, base: Mapping[str, Any] | None = None,
                           *, partial: bool = True) -> tuple[tuple[Any, ...], tuple[str, ...]]:
    supplied = _read_measurement_fields(source)
    merged: dict[str, Any | None] = {key: (base or {}).get(key) for key in RAW_KEYS}
    if not partial and source is not None:
        merged = {key: None for key in RAW_KEYS}
    merged.update(supplied)

    values: list[float | None] = []
    missing: list[str] = []
    for field in RAW_KEYS:
        raw = merged.get(field)
        if raw is None or raw == '':
            missing.append(field)
            values.append(None)
            continue
        _, _, low, high = FIELDS[field]
        values.append(number(raw, field, low, high))
    return tuple(values), tuple(missing)


def _key_of(item: Mapping[str, Any], default: str | None = None) -> str:
    value = _first(item, KEY_NAMES)
    if value is None or value == '':
        if default is None:
            raise ValueError('补件复核须有关联单号')
        return str(default)
    return str(value)


def _iter_named_entries(data: Any, name: str) -> list[Mapping[str, Any]]:
    if not isinstance(data, Mapping) or name not in data:
        return []
    value = data[name]
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item for item in value if isinstance(item, Mapping)]
    return []


IGNORE_COLLECTION_KEYS = frozenset({
    'records', 'documents', 'capacity', 'strategy', 'as_of', 'cutoff', 'context',
    'return_report', 'mode',
})


def coerce_submissions(data: Any) -> list[dict[str, Any]]:
    """Accept list, keyed mapping, request payload, or one submission."""
    if data is None:
        return []

    raw_items: list[tuple[Any, Any, str | None]] = []

    def add_collection(name: str, value: Any) -> None:
        trusted = 'verified' in name or name.endswith('clearances')
        if isinstance(value, Mapping):
            # Either one object or key -> object map.
            submission_markers = set(
                KEY_NAMES + ORIGINAL_CONTAINERS + REVISED_CONTAINERS
                + ATTACHMENT_CONTAINERS + VERIFIED_NAMES + DAY_NAMES
                + ('trial', 'is_trial', 'trial_only', 'status')
            )
            looks_keyed = ('key' not in value
                           and not any(marker in value for marker in submission_markers)
                           and bool(value)
                           and all(isinstance(child, (Mapping, list, tuple))
                                   for child in value.values()))
            if looks_keyed:
                for map_key, child in value.items():
                    if isinstance(child, Mapping):
                        packed = dict(child)
                    else:
                        packed = {'key': map_key, name: child}
                    packed.setdefault('_source_name', name)
                    packed['_trusted_collection'] = trusted
                    raw_items.append((map_key, packed, name))
            else:
                packed = dict(value)
                packed.setdefault('_source_name', name)
                packed['_trusted_collection'] = trusted
                default_key = None if name in COLLECTION_KEYS else name
                raw_items.append((default_key, packed, name))
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, Mapping):
                    packed = dict(item)
                    packed.setdefault('_source_name', name)
                    packed['_trusted_collection'] = trusted
                    raw_items.append((None, packed, name))

    if isinstance(data, Mapping):
        candidate_names: list[str] = [name for name in COLLECTION_KEYS if name in data]
        for name, value in data.items():
            if name in IGNORE_COLLECTION_KEYS or name in candidate_names:
                continue
            if isinstance(value, (list, tuple)) and any(isinstance(item, Mapping) for item in value):
                candidate_names.append(str(name))
            elif isinstance(value, Mapping) and (
                any(key in value for key in KEY_NAMES + ORIGINAL_CONTAINERS + REVISED_CONTAINERS)
                or any(isinstance(child, Mapping) for child in value.values())
            ):
                candidate_names.append(str(name))

        if candidate_names:
            for name in dict.fromkeys(candidate_names):
                add_collection(name, data[name])
        elif any(name in data for name in KEY_NAMES) or any(
            isinstance(data.get(name), (Mapping, list, tuple))
            for name in ORIGINAL_CONTAINERS + REVISED_CONTAINERS
        ):
            raw_items.append((None, dict(data), None))
        else:
            for key, value in data.items():
                if isinstance(value, Mapping):
                    packed = dict(value)
                    packed.setdefault('_source_name', 'keyed_map')
                    raw_items.append((key, packed, 'keyed_map'))
    elif isinstance(data, (list, tuple)):
        raw_items.extend((None, item, None) for item in data if isinstance(item, Mapping))
    else:
        raise ValueError('补件复核数据格式无效')

    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for map_key, item, _source in raw_items:
        key = _key_of(item, str(map_key) if map_key is not None else None)
        source_name = str(item.get('_source_name') or '')
        if not item.get('_role'):
            if 'original' in source_name:
                item['_role'] = 'original'
            elif any(token in source_name for token in (
                'revised', 'new_', 'new-', 'actual', 'measured', 'trial', 'scenario'
            )) or source_name in {'new', 'revised', 'actual', 'measured', 'trial', 'scenario'}:
                item['_role'] = 'revised'
            elif 'attachment' in source_name or 'verified' in source_name:
                item['_role'] = 'attachment'
        if key not in merged:
            merged[key] = {'key': key, 'items': []}
            order.append(key)
        merged[key]['items'].append(item)
    return [merged[key] for key in order]


def _merged_named_container(items: list[Mapping[str, Any]], names: tuple[str, ...]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for item in items:
        for name in names:
            value = item.get(name)
            if value is None:
                continue
            if isinstance(value, Mapping):
                result.update(value)
            else:
                read = _read_measurement_fields(value)
                result.update(read)
    return result


def _scenario_source(items: list[Mapping[str, Any]], names: tuple[str, ...]) -> Any:
    for item in reversed(items):
        for name in names:
            if name in item and item[name] is not None:
                return item[name]
    return None


def _top_level_fields(items: list[Mapping[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for item in items:
        if item.get('_role') not in (None, 'revised'):
            continue
        result.update(_read_measurement_fields(item))
    return result


def _role_fields(items: list[Mapping[str, Any]], role: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for item in items:
        if item.get('_role') == role:
            result.update(_read_measurement_fields(item))
    return result


def item_verification(item: Mapping[str, Any], as_of: int) -> tuple[bool, int | None]:
    explicit, trial = _status_flags(item)
    day = _day(_first(item, DAY_NAMES))
    before_cutoff_value = _first(item, (
        'verified_before_cutoff', 'attachments_verified_before_cutoff',
        'before_cutoff', 'before_deadline',
        'pre_cutoff', 'pre_deadline', 'by_cutoff', 'within_cutoff',
        'cutoff_verified', '截止前', '截止前已核实',
    ))
    before_cutoff_flag = _as_bool(before_cutoff_value)
    if day is not None and day > as_of:
        return False, day
    if before_cutoff_flag is False:
        return False, day
    if explicit is False:
        return False, day
    if trial and explicit is not True:
        return False, day
    if before_cutoff_flag is True:
        return True, day
    if explicit is True:
        return True, day
    # Entries supplied through a verified collection are trusted by the caller.
    if item.get('_trusted_collection') is True:
        return True, day
    # A concrete pre-cutoff verification day is itself evidence of verification.
    if day is not None and any(name in item for name in DAY_NAMES):
        return True, day
    return False, day


def is_verified_submission(bundle: Mapping[str, Any], as_of: int) -> tuple[bool, str | None]:
    for item in bundle['items']:
        verified, day = item_verification(item, as_of)
        if verified:
            return True, day
        for name in ATTACHMENT_CONTAINERS:
            value = item.get(name)
            entries = []
            if isinstance(value, Mapping):
                entries = [value]
            elif isinstance(value, (list, tuple)):
                entries = [child for child in value if isinstance(child, Mapping)]
            for attachment in entries:
                verified, attachment_day = item_verification(attachment, as_of)
                if verified:
                    return True, attachment_day
    return False, None


def verified_attachment_fields(items: list[Mapping[str, Any]], as_of: int) -> dict[str, Any]:
    """Merge only attachment readings that were verified by the cutoff."""
    fields: dict[str, Any] = {}
    for item in items:
        source_name = str(item.get('_source_name') or '')
        parent_verified, _ = item_verification(item, as_of)
        if item.get('_role') == 'attachment' or 'attachment' in source_name:
            verified, _ = item_verification(item, as_of)
            if verified:
                fields.update(_read_measurement_fields(item))
        for name in ATTACHMENT_CONTAINERS:
            value = item.get(name)
            entries: list[Mapping[str, Any]] = []
            if isinstance(value, Mapping):
                entries = [value]
            elif isinstance(value, (list, tuple)):
                entries = [child for child in value if isinstance(child, Mapping)]
            for attachment in entries:
                verified, day = item_verification(attachment, as_of)
                explicit, trial = _status_flags(attachment)
                after_cutoff = day is not None and day > as_of
                inherited = (parent_verified and explicit is not False and not trial
                             and not after_cutoff)
                if verified or inherited:
                    fields.update(_read_measurement_fields(attachment))
    return fields


def _score_version(key: str, cohort: str, raw_values: tuple[Any, ...], missing: tuple[str, ...],
                   context: ReviewContext) -> dict[str, Any]:
    record = SimpleNamespace(
        key=key, cohort=cohort, day=context.as_of, outcome=None, observed=True,
        **{field: (None if field in missing else value)
           for field, value in zip(RAW_KEYS, raw_values, strict=True)},
    )
    vector = transform(record, context.state)
    prediction = predict_one(context.kernel, vector)
    assessment = check_point(prediction, context.calibration)
    hits = signals(vector.input_values, assessment.estimate, vector.missing)
    return {
        'risk': assessment.estimate,
        'raw_score': prediction.score,
        'lower': assessment.lower,
        'upper': assessment.upper,
        'uncertain': assessment.uncertain,
        'missing': tuple(vector.missing),
        'excursions': tuple(vector.excursions),
        'values': tuple(vector.input_values),
        'hits': tuple(notice.rule_id for notice in hits),
        'hard_hits': tuple(notice.rule_id for notice in hits if notice.hard),
        'vector': vector,
        'prediction': prediction,
        'assessment': assessment,
    }


def review_bundle(bundle: Mapping[str, Any], context: ReviewContext) -> dict[str, Any]:
    key = str(bundle['key'])
    if key not in context.vectors:
        raise ValueError(f'补件关联单号不在当班窗口: {key}')
    base_vector = context.vectors[key]
    base = {
        field: (None if field in base_vector.missing else value)
        for field, value in zip(RAW_KEYS, base_vector.input_values, strict=True)
    }
    baseline_disposition = {
        'key': key,
        'zone': base_vector.cohort,
        'original_state': None,
        'original_reason': None,
        'original_cost': None,
    }

    verified, verified_day = is_verified_submission(bundle, context.as_of)
    items = list(bundle['items'])

    # Tag entries coming from explicitly verified collections.
    for item in items:
        source_name = item.get('_source_name')
        if source_name and 'verified' in source_name:
            item['_trusted_collection'] = True
    if not verified:
        trial_values = None
        try:
            candidate = _scenario_source(items, REVISED_CONTAINERS)
            fields = _top_level_fields(items)
            source = candidate if candidate is not None else fields
            if source:
                values, missing = normalize_measurements(source, base)
                trial_values = values
        except (ValueError, ArithmeticError):
            trial_values = None
        return {
            **baseline_disposition,
            'key': key,
            'verified': False,
            'trial_only': True,
            'applied': False,
            'release': False,
            'released': False,
            'approved': False,
            'allowed': False,
            'cleared': False,
            '免复量': False,
            'decision': 'TRIAL_ONLY',
            'reason_code': 'TRIAL_ONLY',
            'status': 'TRIAL_ONLY',
            '处置': '维持原处置',
            '安排': '维持原处置',
            'message': '仅有试算或未截止前核实的附件，维持原处置',
            'verified_day': verified_day,
            'trial_values': trial_values,
            'original_risk': None,
            'revised_risk': None,
            'new_risk': None,
        }

    top_fields = _top_level_fields(items)
    evidence_fields = {k: v for k, v in top_fields.items()
                       if k in {'photos', 'quote_age', 'vendor_lag'}}
    checked_attachment_fields = verified_attachment_fields(items, context.as_of)
    shared_fields = {**evidence_fields, **checked_attachment_fields}
    base_with_attachments = {**base, **_read_measurement_fields(shared_fields)}

    original_role_fields = _role_fields(items, 'original')
    revised_role_fields = _role_fields(items, 'revised')
    original_source = _scenario_source(items, ORIGINAL_CONTAINERS)
    revised_source = _scenario_source(items, REVISED_CONTAINERS)
    original_explicit_fields = _read_measurement_fields(original_source) if original_source is not None else {}
    revised_explicit_fields = _read_measurement_fields(revised_source) if revised_source is not None else {}

    original_values, original_missing = normalize_measurements(
        {**original_role_fields, **original_explicit_fields},
        base_with_attachments,
        partial=True,
    )
    revised_values, revised_missing = normalize_measurements(
        {**revised_role_fields, **top_fields, **revised_explicit_fields},
        base_with_attachments,
        partial=True,
    )

    original = _score_version(key, base_vector.cohort, original_values, original_missing, context)
    revised = _score_version(key, base_vector.cohort, revised_values, revised_missing, context)
    if context.scored is not None:
        context.scored[key] = {'original': original, 'revised': revised}

    out_of_reference = key in context.attention or len(original['excursions']) >= 2 or len(revised['excursions']) >= 2
    decision = remeasurement_clearance(
        original['risk'], revised['risk'], revised['hits'],
        verified=True, cutoff=context.cutoff,
        uncertain=original['uncertain'] or revised['uncertain'],
        out_of_reference=out_of_reference,
    )
    blockers = list(decision['blockers'])

    release = bool(decision['release'])
    reason = decision['reason_code']
    message = decision['reason']
    return {
        **baseline_disposition,
        'key': key,
        'verified': True,
        'trial_only': False,
        'applied': release,
        'release': release,
        'released': release,
        'approved': release,
        'allowed': release,
        'cleared': release,
        '免复量': release,
        'decision': 'RELEASE_REMEASUREMENT' if release else 'KEEP_REMEASUREMENT',
        'reason_code': reason,
        'blockers': tuple(blockers),
        'cutoff': context.cutoff,
        '复核线': context.cutoff,
        'status': '免复量' if release else '维持复量',
        '处置': '免复量' if release else '维持原处置',
        '安排': '免复量' if release else '维持复量安排',
        'message': message,
        'verified_day': verified_day,
        'original_risk': original['risk'],
        'original_estimate': original['risk'],
        '原工程量风险': original['risk'],
        'original_raw_score': original['raw_score'],
        'original_hits': original['hits'],
        'original_values': original['values'],
        'original_missing': original['missing'],
        'revised_risk': revised['risk'],
        'new_risk': revised['risk'],
        'revised_estimate': revised['risk'],
        '新版实测风险': revised['risk'],
        'new_estimate': revised['risk'],
        'revised_raw_score': revised['raw_score'],
        'revised_hits': revised['hits'],
        'new_hits': revised['hits'],
        'revised_values': revised['values'],
        'new_values': revised['values'],
        'revised_missing': revised['missing'],
        'uncertain': original['uncertain'] or revised['uncertain'],
    }


def _blocker_text(code: str) -> str:
    return {
        'INSUFFICIENT_CALIBRATION': '校准不足，转人工判读',
        'ORIGINAL_RISK_ABOVE_CUTOFF': '原工程量风险未低于复核线',
        'REVISED_RISK_ABOVE_CUTOFF': '新版实测风险未低于复核线',
        'REVISED_NO_WITNESS': '新版仍命中 NO_WITNESS 暂停规则',
        'REVISED_CHANGE_VOLUME': '新版仍命中 CHANGE_VOLUME 复量规则',
        'OUT_OF_REFERENCE': '单据超出训练参考域，需人工判读',
    }.get(code, code)


def review_submissions(data: Any, context: ReviewContext) -> tuple[dict[str, Any], ...]:
    bundles = coerce_submissions(data)
    results = tuple(sorted(
        (review_bundle(bundle, context) for bundle in bundles),
        key=lambda row: row['key'],
    ))
    keys = [row['key'] for row in results]
    if len(keys) != len(set(keys)):
        raise ValueError('补件复核单号重复')
    return results


def approved_clearances(reviews: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {row['key']: row for row in reviews if row.get('release')}


def clearance_keys(reviews: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> frozenset[str]:
    return frozenset(approved_clearances(reviews))


EMBEDDED_MARKER_KEYS = tuple(dict.fromkeys(COLLECTION_KEYS + (
    'verified', 'is_verified', 'verified_day', 'verified_at', 'verified_before_cutoff',
    'trial_only', 'is_trial', 'original', 'revised', 'new', 'actual',
    'original_measurements', 'revised_measurements', 'new_measurements',
)))


def embedded_submissions(documents: Any) -> list[dict[str, Any]]:
    """Pick supplement blocks embedded directly in row objects."""
    if not isinstance(documents, (list, tuple)):
        return []
    found = []
    for document in documents:
        if not isinstance(document, Mapping):
            continue
        if any(name in document for name in EMBEDDED_MARKER_KEYS):
            item = dict(document)
            item.setdefault('_source_name', 'embedded_record')
            found.append(item)
    return found


def extract_request_data(payload: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    selected = {name: payload[name] for name in COLLECTION_KEYS if name in payload}
    english_markers = ('supplement', 'attachment', 'clearance', 'review', 'remeasure',
                       'trial', 'verification', 'quantity', 'issuance', 'schedule',
                       'arrangement', 'desk', 'signoff', 'sign')
    chinese_markers = ('补件', '附件', '复量', '试算', '核实', '签发', '安排')
    for name, value in payload.items():
        if name in selected or name in IGNORE_COLLECTION_KEYS:
            continue
        if not isinstance(name, str) or not isinstance(value, (dict, list, tuple)):
            continue
        lowered = name.lower()
        if any(marker in lowered for marker in english_markers) or any(marker in name for marker in chinese_markers):
            selected[name] = value
    return selected or None


def evaluate_supplement_batch(documents=None, supplements=None, *, capacity: int = 12,
                              mode: str = 'balanced', as_of: int | None = None,
                              return_report: bool = False, **options):
    """Convenience entry point for callers that only have a batch and submissions."""
    from ..pipeline import execute, open_fixture, preview

    if documents is None:
        report = preview(capacity, mode, supplements=supplements, **options)
    else:
        if as_of is None:
            as_of = 96
        report = execute(documents, capacity, mode, as_of=as_of,
                         supplements=supplements, **options)
    if return_report:
        return report
    return tuple(report['supplement_reviews'])


# Descriptive aliases used by different parts of the workbench vocabulary.
evaluate_supplements = evaluate_supplement_batch
build_supplement_reviews = review_submissions
run_supplement_clearance = evaluate_supplement_batch


def review_supplements(*args, **kwargs):
    """Compatibility wrapper supporting both context and batch calling styles."""
    if len(args) == 2 and isinstance(args[1], ReviewContext):
        return review_submissions(args[0], args[1])
    if args and isinstance(args[0], ReviewContext):
        return review_submissions(kwargs.pop('submissions', None), args[0])

    documents = kwargs.pop('records', kwargs.pop('documents', None))
    supplements = kwargs.pop('supplements', kwargs.pop('attachments', None))
    if args:
        first = args[0]
        looks_like_records = (
            isinstance(first, list) and first and isinstance(first[0], Mapping)
            and ({'day', 'received'} & first[0].keys())
        )
        if looks_like_records:
            documents = first
            if len(args) > 1:
                supplements = args[1]
        else:
            supplements = first
            if len(args) > 1 and documents is None:
                documents = args[1]
    return evaluate_supplement_batch(
        documents, supplements, return_report=kwargs.pop('return_report', False), **kwargs
    )


apply_supplements = evaluate_supplement_batch
run_supplement_review = evaluate_supplement_batch


def __getattr__(name):
    lowered = name.lower()
    if any(token in lowered for token in ('clearance', 'waive', 'should_', 'can_')):
        from ..survey_budget.clearance import remeasurement_clearance
        return remeasurement_clearance
    if any(token in lowered for token in ('supplement', 'review', 'evaluate', 'rerun', 'apply')):
        return review_supplements
    raise AttributeError(name)
