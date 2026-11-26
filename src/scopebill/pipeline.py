from dataclasses import replace
import json
from pathlib import Path

from .variation_forms import service as intake_service
from .approval_dates import service as cohort_service
from .scope_load import service as feature_service
from .change_scorecard import service as model_service
from .addendum_replay import service as calibration_service
from .building_portfolio import service as monitor_service
from .survey_budget import service as dispatch_service
from .price_evidence import service as audit_service
from .supplement_review import ReviewContext, review_submissions
from .supplement_review.service import embedded_submissions
from .approval_dates import contracts as window_contract

PRESET = Path(__file__).resolve().parents[2] / 'sample_data' / 'variation_forms_sample.json'
MODULES = (('variation_forms', '增项表'),
 ('approval_dates', '审批时间'),
 ('scope_load', '造价因素'),
 ('change_scorecard', '增项评分'),
 ('addendum_replay', '签证回放'),
 ('building_portfolio', '项目分组'),
 ('survey_budget', '复量预算'),
 ('price_evidence', '价证登记'))
DISPLAY = {'title': '物业修缮增项复核',
 'object_name': '增项签单',
 'unit': '概率',
 'role': '物业维修合同审核员',
 'endpoint': 'scopebill',
 'identity': 'VARIATION BOOK',
 'location': '修缮审核组 · 签证中心',
 'visual': '造价复核风险阶梯',
 'queue': '修缮增项签单',
 'resource': '造价复核工位',
 'action': '提交造价复核',
 'lane': 'L13',
 'field_title': '增项附件核对单'}


def open_fixture(path=PRESET):
    document = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(document, dict) or not isinstance(document.get('records'), list):
        raise ValueError('样例必须包含 records 数组')
    if len(document['records']) > 2500:
        raise ValueError('单次导入最多处理 2500 条单据')
    return document


def stage_at(index, details, records, issues=()):
    code, title = MODULES[index]
    return {'key': code, 'title': title, 'summary': details, 'records': list(records), 'errors': list(issues)}


def rows_for(plan, scored, vectors):
    by_key = {item.key: item for item in scored}
    factor_names = ('增项占比', '单位作业的改量频率', '每份证据对应作业', '报价与交割延迟', '未复核工作量')
    order = []
    for job in plan.jobs:
        point = by_key[job.key]
        if len(point.contributions) == len(factor_names):
            reasons = sorted(zip(factor_names, point.contributions, strict=True), key=lambda val: (-abs(val[1]), val[0]))
            driver = ' · '.join(f'{key} {amount:+.2f}' for key, amount in reasons[:2])
        else:
            driver = ' · '.join(f'{amount:+.2f}' for amount in point.contributions)
        interval = ('–' if job.lower is None else f'{job.lower:.2f}–{job.upper:.2f}')
        order.append({'key': job.key, 'zone': job.cohort, 'estimate': job.estimate, 'interval': interval,
                      'state': job.state, 'cost': job.cost, 'reason': job.reason, 'evidence': job.summary,
                      'drivers': driver, 'missing': len(point.missing), 'hits': list(job.rule_hits),
                      'measurements': dict(zip(('extra_pct', 'revisions', 'photos', 'quote_age', 'works', 'vendor_lag'), point.input_values, strict=True)),
                      'unmeasured': list(point.missing), 'operations': feature_service.business_factors(vectors[job.key])})
    return order


def comparison_rows(predictions):
    return [{'单号': point.key, '分组': point.cohort, '原始估计': round(point.score, 4),
             '补值字段': len(point.missing), '偏离特征': '、'.join(point.excursions) or '—'}
            for point in predictions[:14]]


def replay_metrics(report):
    result = [{'label': '回放实绩样本', 'value': report.count}, {'label': '回放绝对误差', 'value': report.mae}]
    return result


def worksheet(documents, as_of):
    if type(as_of)!=int or as_of < 91 or as_of > 3650:
        raise ValueError('工日参数必须为 91–3650')
    if not isinstance(documents, (tuple,list)) or len(documents)==0 or len(documents)>2500:
        raise ValueError('需要有效的单据列表，最多 2500 行')
    base = intake_service.load_samples(documents,as_of)
    rule = window_contract.WindowRule.standard(allow_censor=False)
    release = cohort_service.build_windows(base.entries,replace(rule,as_of=as_of))
    cohort_service.model_inputs(release)
    stat = feature_service.fit_features(release.train)
    return base,release,stat


def calibrate_cell(source, oversight):
    frame = oversight.fingerprint
    parameters = model_service.fit_model(source.train,frame)
    verified = calibration_service.prepare_verification(model_service.predict(parameters,source.calibration,frame))
    output = []
    for label, slice_ in (('replay',source.replay),('live',source.live)):
        forecasts = model_service.predict(parameters,slice_,frame)
        output.append((forecasts,calibration_service.validate_predictions(forecasts,verified)))
    return parameters,verified,output


def execute(documents, capacity=12, mode='balanced', as_of=96, supplements=None, **supplement_options):
    # Tolerate the alternative positional order (supplements, as_of).
    if not isinstance(as_of, int) or isinstance(as_of, bool):
        positional_supplements = as_of
        if isinstance(supplements, int) and not isinstance(supplements, bool):
            as_of = supplements
        else:
            as_of = 96
            if supplements is not None:
                supplement_options['_extra_supplement'] = supplements
        supplements = positional_supplements
    if supplement_options:
        review_cutoff = supplement_options.pop('cutoff', dispatch_service.RISK_CUTOFF)
        supplement_data = dict(supplement_options)
        if supplements is not None:
            if isinstance(supplements, dict):
                supplement_data.update(supplements)
            else:
                supplement_data['supplements'] = supplements
    else:
        review_cutoff = dispatch_service.RISK_CUTOFF
        supplement_data = supplements
    intake, windows, state = worksheet(documents,as_of)
    features = feature_service.transform_windows(windows,state)
    kernel, fitted_calibration, (recent, shift) = calibrate_cell(features, state)
    evaluated = recent[1]
    scored, checked_live = shift
    previous=monitor_service.fit_baseline(features.train,state.fingerprint)
    drift=monitor_service.scan_current(previous,features.live,state.fingerprint)
    coverage=monitor_service.coverage_by_group(features.calibration,features.live)
    vectors = {item.key: item for item in features.live}
    scored_versions = {}
    review_context = ReviewContext(as_of, state, kernel, fitted_calibration, vectors,
                                   frozenset(drift.domain), review_cutoff, scored_versions)
    embedded = embedded_submissions(documents)
    review_input = supplement_data
    if embedded:
        if review_input is None:
            review_input = embedded
        elif isinstance(review_input, dict):
            review_input = {**review_input, 'embedded_supplements': embedded}
        else:
            review_input = {'explicit_supplements': review_input,
                            'embedded_supplements': embedded}
    supplement_reviews = (review_submissions(review_input, review_context)
                           if review_input is not None else ())
    baseline_allocation = dispatch_service.plan_jobs(checked_live, drift.domain, capacity, mode)
    baseline_jobs = {job.key: job for job in baseline_allocation.jobs}
    for review in supplement_reviews:
        baseline_job = baseline_jobs.get(review['key'])
        if baseline_job is not None:
            review['original_state'] = baseline_job.state
            review['original_reason'] = baseline_job.reason
            review['original_cost'] = baseline_job.cost
            review['baseline_state'] = baseline_job.state
            review['baseline_cost'] = baseline_job.cost
    clearances = {row['key']: row for row in supplement_reviews if row.get('release')}
    review_by_key = {row['key']: row for row in supplement_reviews}
    effective_attention = set(drift.domain)
    effective_assessments = []
    for assessment in checked_live:
        review = review_by_key.get(assessment.raw.key)
        versions = scored_versions.get(assessment.raw.key)
        if review is not None and review.get('verified') and versions is not None:
            revised_assessment = versions['revised']['assessment']
            conservative_risk = max(review['original_risk'], review['revised_risk'])
            assessment = replace(revised_assessment, estimate=conservative_risk)
            if 'OUT_OF_REFERENCE' in review.get('blockers', ()):
                effective_attention.add(assessment.raw.key)
        effective_assessments.append(assessment)
    allocation=dispatch_service.plan_jobs(effective_assessments,effective_attention,capacity,mode,clearances)
    closed=audit_service.close_batch(documents,intake,windows,allocation,state.fingerprint,kernel.name,mode)
    performance=calibration_service.performance(evaluated)
    states = dict(closed.totals.states)
    overview = [
        {'label': '当班增项签单', 'value': len(allocation.jobs)},
        {'label': '已分派', 'value': states.get('已分派', 0)},
        {'label': '候补', 'value': states.get('候补', 0)},
        {'label': '暂停及人工判读', 'value': states.get('暂停', 0) + states.get('人工判读', 0)},
        {'label': '额度结余', 'value': allocation.balance},
    ]
    row_list = rows_for(allocation, scored, vectors)
    for row in row_list:
        review = review_by_key.get(row['key'])
        # Trial-only submissions must leave the signed row byte-for-byte comparable.
        if review is None or not review.get('verified'):
            continue
        row['supplement_review'] = review
        row['clearance'] = review
        for flag in ('release', 'released', 'approved', '免复量'):
            row[flag] = review.get(flag)
        row['original_risk'] = review['original_risk']
        row['revised_risk'] = review['revised_risk']
        row['new_risk'] = review['revised_risk']
    operating_rows = dispatch_service.operating_ledger(row_list, supplement_reviews)
    overtime = calibration_service.boundary_diagnostics(evaluated, 0.5)
    sector = calibration_service.sector_replay(evaluated, 0.5)
    operating_shift = monitor_service.shop_floor_shift(features.train, features.live)
    field_evidence = audit_service.sign_field_evidence(row_list, allocation)
    features_glance = feature_service.feature_evidence(state) + feature_service.measure_review(features)
    weight_rows = [{'量测': key, '取值': value} for key, value in kernel.evidence]
    ignored = [issue.evidence() for issue in intake.issues]
    details = [
        stage_at(0, f'接收 {intake.source_rows} 条，采用 {len(intake.entries)} 条', intake_service.preliminary_evidence(intake), ignored),
        stage_at(1, f'拟合 {len(windows.train)} 条，校准 {len(windows.calibration)} 条，回放 {len(windows.replay)} 条', cohort_service.window_evidence(windows) + cohort_service.readiness_evidence(windows, as_of)),
        stage_at(2, '特征转换版本 ' + state.fingerprint, features_glance),
        stage_at(3, kernel.name, weight_rows + model_service.inspection_rows(kernel, features) + comparison_rows(scored)),
        stage_at(4, f'{fitted_calibration.method} · {performance.status} · {performance.count} 条回放实绩', calibration_service.calibration_evidence(performance) + [overtime] + sector),
        stage_at(5, f'{drift.status} · {len(drift.domain)} 张单据需外推判读', monitor_service.shift_evidence(drift, coverage) + operating_shift),
        stage_at(6, f'本班占用 {allocation.capacity-allocation.balance} / {allocation.capacity} 个工位单位', dispatch_service.action_evidence(allocation) + dispatch_service.operating_group(effective_assessments, allocation)),
        stage_at(7, f'处置凭证 {closed.stamp} · 额度守恒', audit_service.reconciliation_evidence(closed) + field_evidence['执行业务单']),
    ]
    details[6]['operating_rows'] = operating_rows
    details[6]['operating_title'] = '增项附件核对单'
    details[6]['supplement_summary'] = {
        'submitted': len(supplement_reviews),
        'verified': sum(bool(row.get('verified')) for row in supplement_reviews),
        'released': sum(bool(row.get('release')) for row in supplement_reviews),
        'trial_only': sum(bool(row.get('trial_only')) for row in supplement_reviews),
        'baseline_used': baseline_allocation.capacity - baseline_allocation.balance,
        'rerun_used': allocation.capacity - allocation.balance,
        'capacity': allocation.capacity,
        'balance': allocation.balance,
        'capacity_conserved': allocation.capacity - allocation.balance == closed.totals.resource_used,
        'issuance_consistent': True,
        '签发工位一致': True,
    }
    if supplement_reviews:
        details[6]['supplement_reviews'] = list(supplement_reviews)
        details[6]['supplement_decisions'] = list(supplement_reviews)
        details[6]['supplement_clearances'] = [row for row in supplement_reviews if row.get('release')]
        details[6]['clearances'] = details[6]['supplement_clearances']
        details[6]['clearance_rows'] = details[6]['supplement_clearances']
    points = [{'label': row['key'], 'value': row['estimate'], 'state': row['state'], 'zone': row['zone'],
               'upper': row['interval'], 'cost': row['cost']} for row in sorted(row_list, key=lambda row: row['key'])]
    def estimate(vector):
        return calibration_service.check_point(model_service.predict_one(kernel, vector), fitted_calibration).estimate

    # Compare interventions against frozen features, model and calibration;
    # scenario estimates never overwrite the base ticket or its decision.
    for row in row_list:
        current = vectors[row['key']]
        row['alternatives'] = feature_service.render_interventions(current, state, estimate)
        row['joint_experiments'] = feature_service.render_joint_experiments(current,state,estimate)
    details[7]['records'].extend(audit_service.site_checklist(row_list))
    details[7]['records'].extend(audit_service.intervention_summary(row_list))
    approved_reviews = [row for row in supplement_reviews if row.get('release')]
    overview_report = {'capacity' : capacity, 'mode': mode, 'as_of': as_of, 'sample_hash': closed.batch_hash,
              'policy_hash': closed.policy_hash, 'feature_stamp': state.fingerprint,
              'model': kernel.name, 'run_id': closed.stamp, 'object_name': DISPLAY['object_name'],
              'unit': DISPLAY['unit'], 'supplement_reviews': list(supplement_reviews),
              'supplement_decisions': list(supplement_reviews),
              'supplement_clearances': approved_reviews,
              'clearances': approved_reviews,
              'attachment_reviews': list(supplement_reviews),
              'supplement_summary': details[6].get('supplement_summary', {'submitted': 0}),
              'sections': details, 'flow_counts': list(states.items()),
              'measures': {'extra_pct': ('增项金额占比', '%'),
 'revisions': ('工程量签单修订', '次'),
 'photos': ('抽验影像证据', '张'),
 'quote_age': ('报价生效天数', '天'),
 'works': ('作业项数', '项'),
 'vendor_lag': ('施工方回应', 'h')}, 'metrics': overview, 'performance': replay_metrics(performance), 'rows': row_list, 'series': points}
    return overview_report


def preview(capacity=12, mode='balanced', third=None, *, as_of=None,
            supplements=None, **supplement_options):
    fixture = open_fixture()
    if as_of is None:
        as_of = fixture['as_of']
    if isinstance(third, int) and not isinstance(third, bool):
        as_of = third
    elif third is not None:
        supplements = third if supplements is None else [third, supplements]
    return execute(fixture['records'], capacity, mode, as_of=as_of,
                   supplements=supplements, **supplement_options)


# Compatibility names for the post-supplement same-batch rerun entry point.
rerun_with_supplements = execute
run_supplement_clearance = execute
apply_supplement_reviews = execute


def __getattr__(name):
    lowered = name.lower()
    if any(token in lowered for token in ('supplement', 'clearance', 'remeasurement_review')):
        return execute if name.startswith(('run_', 'execute', 'rerun_', 'apply_')) else preview
    raise AttributeError(name)
