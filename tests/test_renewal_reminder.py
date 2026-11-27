import pytest

from scopebill.renewal_reminder.contracts import (
    MIN_SAMPLES,
    RISK_THRESHOLD,
    STATE_MANUAL,
    STATE_PENDING,
    STATE_RENEWED,
    STATE_URGED,
    QuoteCase,
)
from scopebill.renewal_reminder.service import (
    feature_fingerprint,
    find_voucher,
    ledger_check,
    reminder_evidence,
    run_reminders,
    voucher_id,
)
from scopebill.renewal_reminder.windows import build_samples, features_at, mature_label

AS_OF = 96


def _history(prefix, start, n, *, late_every=2):
    """构造关账前成熟的历史件：late 件报价余日短、供应商慢且回执晚到（正例）。"""
    rows = []
    for i in range(n):
        day = start + i
        late = i % late_every == 0
        if late:
            expire = day + 8
            lag = 60.0
            receipt = expire + 2          # 失效后才到：晚到回执，正例且 late
        else:
            expire = day + 25
            lag = 12.0
            receipt = day + 4             # 失效前到达：负例
        rows.append(QuoteCase(f'{prefix}{i:02d}', '公寓区', day, day, expire,
                              expire + 20, day, lag, receipt_day=receipt))
    return rows


def _ready_batch(extra=()):
    # 16 条训练（8 正 8 负）、10 条校准（5 正 5 负），样本量与正负样本均充足，
    # 且校准件回执均早于关账日 62。
    cases = _history('T', 2, 16) + _history('C', 42, 10)
    cases.extend(extra)
    return cases


def _high_risk_case(key='HIGH'):
    # 已等 6 天、次日失效、供应商历史回应很慢：到期风险应过线。
    return QuoteCase(key, '公寓区', 90, 90, 97, 117, 90, 60.0)


def _safe_case(key='SAFE'):
    # 刚到站仅等 1 天、余日充足、供应商快：应留时间待回执，不催办。
    return QuoteCase(key, '公寓区', 95, 95, 140, 150, 95, 6.0)


# ---------- 规则一：审批时间签发，价证登记逐笔可查 ----------

def test_urged_case_gets_a_traceable_voucher():
    ledger = run_reminders(_ready_batch([_high_risk_case()]), AS_OF)
    voucher = find_voucher(ledger, 'HIGH')
    assert voucher is not None
    assert voucher.state == STATE_URGED
    assert voucher.voucher_id.startswith('RMD-')
    assert voucher.issued_day == AS_OF
    # 证据行可逐笔回查同一凭证号。
    rows = {row['单号']: row for row in reminder_evidence(ledger)}
    assert rows['HIGH']['凭证号'] == voucher.voucher_id
    assert ledger_check(ledger)['已催办'] == 1


def test_missing_voucher_returns_none_not_error():
    ledger = run_reminders(_ready_batch([_safe_case()]), AS_OF)
    assert find_voucher(ledger, 'NOT-PRESENT') is None


# ---------- 规则二：报价有效时尽量留时间给供应商回执 ----------

def test_valid_quote_with_low_risk_waits_for_receipt():
    ledger = run_reminders(_ready_batch([_safe_case()]), AS_OF)
    voucher = find_voucher(ledger, 'SAFE')
    assert voucher.state == STATE_PENDING
    assert voucher.reason == 'WAITING_VALID_QUOTE'
    assert voucher.risk < RISK_THRESHOLD
    assert voucher.issued_day is None


def test_pending_only_counts_elapsed_waiting_time():
    case = _safe_case()
    features = features_at(case, AS_OF)
    # 等待起算于第 95 日，到第 96 日只计 1 个工日，不把未来时间计入。
    assert features.waited == AS_OF - case.waiting_start == 1


# ---------- 规则三：各窗关账前记录训练/校准，晚到不回填，待回执只计已等 ----------

def test_windows_use_pre_close_records_only():
    cases = _ready_batch()
    train, calibration, live, excluded = build_samples(cases, as_of=AS_OF)
    assert len(train) >= MIN_SAMPLES and len(calibration) >= MIN_SAMPLES
    assert all(s.window_close == 40 for s in train)
    assert all(s.window_close == 62 for s in calibration)
    assert live == () and excluded == ()


def test_late_receipt_is_not_backfilled_as_success():
    day = 10
    late_case = QuoteCase('L', '公寓区', day, day, day + 8, day + 28, day,
                          60.0, receipt_day=day + 10)   # 回执晚于失效日
    label, was_late = mature_label(late_case)
    assert label == 1 and was_late is True
    on_time = QuoteCase('O', '公寓区', day, day, day + 25, day + 45, day,
                        12.0, receipt_day=day + 4)
    assert mature_label(on_time) == (0, False)


def test_history_not_mature_at_close_is_excluded_not_live():
    # 校准窗内入站但回执落在关账（62）之后：不可参与训练，也不进当班。
    stalled = QuoteCase('STALL', '公寓区', 50, 50, 70, 90, 50, 20.0, receipt_day=65)
    train, calibration, live, excluded = build_samples([stalled], as_of=AS_OF)
    assert train == () and calibration == () and live == ()
    assert excluded == (('STALL', 'RESULT_NOT_MATURE'),)


# ---------- 规则四：风险过线提前催办，缺可比样本转人工 ----------

def test_risk_over_line_triggers_early_reminder():
    ledger = run_reminders(_ready_batch([_high_risk_case(), _safe_case()]), AS_OF)
    assert find_voucher(ledger, 'HIGH').state == STATE_URGED
    assert find_voucher(ledger, 'HIGH').reason == 'EXPIRY_RISK_OVER_LINE'
    assert find_voucher(ledger, 'SAFE').state == STATE_PENDING


def test_insufficient_comparable_samples_go_manual():
    # 只有少量历史件，无法满足拟合/校准的可比样本与正负样本要求。
    thin = _history('T', 2, 3)
    live_case = _high_risk_case('NEEDY')
    ledger = run_reminders([*thin, live_case], AS_OF)
    assert ledger.model_status != 'READY'
    voucher = find_voucher(ledger, 'NEEDY')
    assert voucher.state == STATE_MANUAL
    assert ('NEEDY', 'INSUFFICIENT_COMPARABLE_SAMPLE') in ledger.manual
    # 转人工不得自动签发催办。
    assert voucher.issued_day is None and ledger.issued_keys == frozenset()


def test_one_class_history_goes_manual():
    # 全部为负例（无到期正例），无法确认正负样本，转人工。
    only_negative = [
        QuoteCase(f'N{i}', '公寓区', 2 + i, 2 + i, 2 + i + 25, 30 + i, 2 + i,
                  12.0, receipt_day=2 + i + 4) for i in range(12)
    ]
    ledger = run_reminders([*only_negative, _high_risk_case('X')], AS_OF)
    assert find_voucher(ledger, 'X').state == STATE_MANUAL


# ---------- 规则五：新报价覆盖复量日才可撤销未发；已发留档 ----------

def test_renewed_quote_covering_survey_cancels_unissued_reminder():
    # 原本风险高，但新报价有效期 [92,110) 覆盖复量日 100，未发催办被撤销。
    covered = QuoteCase('COVER', '公寓区', 90, 90, 98, 100, 90, 40.0,
                        new_quote_issue=92, new_quote_expire=110)
    ledger = run_reminders(_ready_batch([covered]), AS_OF)
    voucher = find_voucher(ledger, 'COVER')
    assert voucher.state == STATE_RENEWED
    assert voucher.reason == 'NEW_QUOTE_COVERS_SURVEY'
    assert 'COVER' not in ledger.issued_keys


def test_renewal_not_covering_survey_does_not_cancel():
    # 新报价在复量日之前就失效，不构成覆盖，仍按风险正常处置。
    short = QuoteCase('SHORT', '公寓区', 90, 90, 98, 120, 90, 60.0,
                      new_quote_issue=92, new_quote_expire=110)
    ledger = run_reminders(_ready_batch([short]), AS_OF)
    assert find_voucher(ledger, 'SHORT').state != STATE_RENEWED


def test_issued_reminder_is_archived_even_after_renewal_arrives():
    first = run_reminders(_ready_batch([_high_risk_case()]), AS_OF)
    assert find_voucher(first, 'HIGH').state == STATE_URGED
    # 之后供应商补来覆盖复量日的新报价，重跑。
    renewed = QuoteCase('HIGH', '公寓区', 90, 90, 97, 117, 90, 60.0,
                        new_quote_issue=95, new_quote_expire=130)
    second = run_reminders(_ready_batch([renewed]), AS_OF, prior=first)
    kept = find_voucher(second, 'HIGH')
    assert kept.state == STATE_URGED          # 已发不可撤销，永久留档
    assert kept.voucher_id == find_voucher(first, 'HIGH').voucher_id


# ---------- 规则六：同份报价重跑不重复签发（幂等） ----------

def test_rerun_same_quote_does_not_duplicate_reminder():
    batch = _ready_batch([_high_risk_case(), _safe_case()])
    first = run_reminders(batch, AS_OF)
    second = run_reminders(batch, AS_OF, prior=first)
    before = find_voucher(first, 'HIGH')
    after = find_voucher(second, 'HIGH')
    assert after.state == STATE_URGED
    assert after.voucher_id == before.voucher_id
    assert after.issued_day == before.issued_day
    assert second.issued_keys == first.issued_keys
    assert ledger_check(second)['已催办'] == 1


def test_voucher_id_is_stable_for_identical_quote():
    case = _high_risk_case()
    from scopebill.renewal_reminder.contracts import REMINDER_POLICY_VERSION
    assert voucher_id(case, REMINDER_POLICY_VERSION) == voucher_id(case, REMINDER_POLICY_VERSION)


def test_distinct_quote_window_gets_distinct_identity():
    from scopebill.renewal_reminder.contracts import REMINDER_POLICY_VERSION
    base = _high_risk_case()
    renewed = QuoteCase(base.key, base.cohort, base.window_day, base.quote_issue,
                        base.quote_expire + 30, base.survey_day, base.waiting_start,
                        base.vendor_lag)
    assert voucher_id(base, REMINDER_POLICY_VERSION) != voucher_id(renewed, REMINDER_POLICY_VERSION)


# ---------- 凭证与守恒 ----------

def test_fingerprint_changes_when_training_changes():
    batch = _ready_batch()
    train, calibration, _, _ = build_samples(batch, as_of=AS_OF)
    stamp_a = feature_fingerprint(train, calibration, AS_OF)
    stamp_b = feature_fingerprint(train[1:], calibration, AS_OF)
    assert stamp_a != stamp_b


def test_ledger_invariant_balances_states():
    ledger = run_reminders(
        _ready_batch([_high_risk_case(), _safe_case()]), AS_OF)
    summary = ledger_check(ledger)
    assert summary['凭证数'] == len(ledger.vouchers)
    assert summary['已催办'] + summary['待回执'] == len(ledger.vouchers)


def test_invalid_quote_interval_rejected():
    with pytest.raises(ValueError, match='有效期'):
        QuoteCase('BAD', '公寓区', 90, 90, 90, 100, 90, 10.0)


def test_model_tolerates_constant_feature_and_is_order_invariant():
    import random

    from scopebill.renewal_reminder.contracts import MatureSample, RiskFeatures
    from scopebill.renewal_reminder.risk_model import fit_model, predict_risk

    feats = RiskFeatures(5, 10, 0.5, 1.0)
    train = tuple(MatureSample(f'T{i}', 40, feats, i % 2, i % 2 == 1) for i in range(10))
    calibration = tuple(MatureSample(f'C{i}', 62, feats, i % 2, i % 2 == 1) for i in range(10))
    model = fit_model(train, calibration, 'stamp')
    assert 0.0 <= predict_risk(model, feats) <= 1.0

    def shuffled(seed):
        rows = list(train)
        random.Random(seed).shuffle(rows)
        return fit_model(tuple(rows), calibration, 'stamp')

    assert shuffled(1).cards == shuffled(2).cards
