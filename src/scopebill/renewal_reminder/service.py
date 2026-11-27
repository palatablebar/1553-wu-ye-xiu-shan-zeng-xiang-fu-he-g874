from hashlib import blake2s
from json import dumps

from .contracts import (
    REMINDER_POLICY_VERSION,
    RISK_THRESHOLD,
    STATE_MANUAL,
    STATE_PENDING,
    STATE_RENEWED,
    STATE_URGED,
    ReminderLedger,
    ReminderVoucher,
)
from .risk_model import fit_model, predict_risk
from .windows import build_samples, live_features


def _emit(value):
    return dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                 separators=(',', ':')).encode()


def feature_fingerprint(train, calibration, as_of):
    """特征与样本指纹；样本或窗口变化会改变指纹，使旧模型无法被复用。"""
    payload = {
        'as_of': as_of,
        'train': [(s.key, s.window_close, s.features.as_tuple(), s.label, s.late) for s in train],
        'calibration': [(s.key, s.window_close, s.features.as_tuple(), s.label, s.late)
                        for s in calibration],
    }
    return blake2s(_emit(payload), digest_size=8).hexdigest()


def voucher_identity(case):
    """同份报价（单号 + 有效期）的稳定身份，重跑得到同一凭证号。"""
    return (case.key, case.quote_issue, case.quote_expire, case.survey_day)


def voucher_id(case, policy_version):
    seed = (policy_version,) + voucher_identity(case)
    return 'RMD-' + blake2s(_emit(seed), digest_size=6).hexdigest().upper()


def _make_voucher(case, state, reason, risk, as_of, policy_version, issued_day=None):
    return ReminderVoucher(
        voucher_id=voucher_id(case, policy_version),
        key=case.key,
        cohort=case.cohort,
        quote_issue=case.quote_issue,
        quote_expire=case.quote_expire,
        survey_day=case.survey_day,
        state=state,
        reason=reason,
        risk=None if risk is None else round(risk, 5),
        waited=as_of - case.waiting_start,
        issued_day=issued_day,
        policy_version=policy_version,
    )


def _fit_or_none(train, calibration, stamp):
    try:
        return fit_model(train, calibration, stamp), 'READY'
    except ValueError as problem:
        return None, str(problem)


def run_reminders(cases, as_of, prior=None, *, policy_version=REMINDER_POLICY_VERSION):
    """在 as_of 关账，签发续价催办单并留档。

    规则：
    - 用各窗关账前成熟记录训练/校准到期未获有效报价风险；缺可比样本转人工。
    - 报价有效时尽量留时间给供应商回执；待回执只计已等时长。
    - 风险过线才提前催办；新报价覆盖复量日才可撤销“未发”催办；已发留档。
    - 同份报价重跑不重复签发（凭证号稳定，已发永久保留）。
    """
    train, calibration, live, excluded = build_samples(cases, as_of=as_of)
    stamp = feature_fingerprint(train, calibration, as_of)
    model, model_status = _fit_or_none(train, calibration, stamp)

    prior_by_key = {v.key: v for v in prior.vouchers} if prior is not None else {}
    issued = set(prior.issued_keys) if prior is not None else set()

    vouchers = []
    # 关窗前未成熟的历史件只入人工/隔离清单，不产生当班凭证。
    manual = list(excluded)

    for case in live:
        identity = voucher_identity(case)
        prior_voucher = prior_by_key.get(case.key)

        # 已发催办永久留档：只要仍是同一份报价，重跑直接沿用旧凭证，不重复签发。
        if (prior_voucher is not None and prior_voucher.state == STATE_URGED
                and (prior_voucher.quote_issue, prior_voucher.quote_expire,
                     prior_voucher.survey_day) == identity[1:]):
            vouchers.append(prior_voucher)
            continue

        # 新报价覆盖复量日：仅可撤销尚未发出的催办；已发的在上面已留档。
        if case.renewed_covers_survey():
            vouchers.append(_make_voucher(case, STATE_RENEWED, 'NEW_QUOTE_COVERS_SURVEY',
                                          None, as_of, policy_version))
            continue

        features = live_features(case, as_of)

        # 缺可比样本：不自动签发，转人工判读并保留原因。
        if model is None:
            manual.append((case.key, 'INSUFFICIENT_COMPARABLE_SAMPLE'))
            vouchers.append(_make_voucher(case, STATE_MANUAL, model_status,
                                          None, as_of, policy_version))
            continue

        risk = predict_risk(model, features)

        # 报价仍有效且风险未过线：留时间给供应商回执，仅记录待回执。
        if risk < RISK_THRESHOLD:
            vouchers.append(_make_voucher(case, STATE_PENDING, 'WAITING_VALID_QUOTE',
                                          risk, as_of, policy_version))
            continue

        # 风险过线：提前催办。同份报价只签一次（幂等）；同键已发则沿用旧凭证。
        if case.key in issued:
            if prior_voucher is not None:
                vouchers.append(prior_voucher)
                continue
        else:
            issued.add(case.key)
        voucher = _make_voucher(case, STATE_URGED, 'EXPIRY_RISK_OVER_LINE',
                                risk, as_of, policy_version, issued_day=as_of)
        vouchers.append(voucher)

    def _rank(voucher):
        risk = voucher.risk if voucher.risk is not None else -1.0
        return (voucher.state != STATE_URGED, -risk, voucher.key)

    ordered = sorted(vouchers, key=_rank)
    # 人工原因去重；既包括关窗前未成熟的隔离件，也包括当班转人工件。
    deduped_manual = tuple(sorted(set(manual)))
    ledger = ReminderLedger(
        run_id=blake2s(_emit((stamp, policy_version, as_of,
                              tuple(v.voucher_id for v in ordered))), digest_size=8).hexdigest(),
        feature_stamp=stamp,
        policy_version=policy_version,
        as_of=as_of,
        vouchers=tuple(ordered),
        manual=deduped_manual,
        issued_keys=frozenset(issued),
        model_status=model_status,
    )
    return ledger


def find_voucher(ledger, key):
    """价证登记逐笔回查催办凭证；无凭证返回 None。"""
    return ledger.voucher_for(key)


def reminder_evidence(ledger):
    """供分环节核对与价证登记展示的中文证据行。"""
    state_name = {
        STATE_URGED: '已催办留档',
        STATE_PENDING: '待回执',
        STATE_RENEWED: '新报价覆盖复量日·撤销未发',
        STATE_MANUAL: '转人工判读',
    }
    rows = [
        {'单号': v.key, '作业区': v.cohort, '凭证号': v.voucher_id, '处置': state_name[v.state],
         '原因码': v.reason, '到期风险': v.risk, '已等时长(工日)': v.waited,
         '报价失效工日': v.quote_expire, '复量工日': v.survey_day, '签发工日': v.issued_day}
        for v in ledger.vouchers
    ]
    rows.extend({'单号': key, '作业区': None, '凭证号': None, '处置': '转人工判读',
                 '原因码': reason, '到期风险': None, '已等时长(工日)': None,
                 '报价失效工日': None, '复量工日': None, '签发工日': None}
                for key, reason in ledger.manual if not any(v.key == key for v in ledger.vouchers))
    return rows


def ledger_check(ledger):
    """守恒核对：凭证单号唯一，已发集合与凭证状态一致。"""
    keys = [v.key for v in ledger.vouchers]
    if len(keys) != len(set(keys)):
        raise ArithmeticError('催办凭证单号不唯一')
    urged = {v.key for v in ledger.vouchers if v.state == STATE_URGED}
    if urged != set(ledger.issued_keys):
        raise ArithmeticError('已发催办集合与留档凭证不符')
    if any(v.state == STATE_URGED and v.issued_day is None for v in ledger.vouchers):
        raise ArithmeticError('已发催办缺少签发工日，不能留档')
    return {'凭证数': len(ledger.vouchers), '已催办': len(urged),
            '人工判读': sum(v.state == STATE_MANUAL for v in ledger.vouchers),
            '待回执': sum(v.state == STATE_PENDING for v in ledger.vouchers),
            '已续价撤销': sum(v.state == STATE_RENEWED for v in ledger.vouchers)}
