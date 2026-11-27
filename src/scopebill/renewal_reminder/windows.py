from .contracts import (
    CALIBRATION_CLOSE,
    TRAIN_CLOSE,
    MatureSample,
    QuoteCase,
    RiskFeatures,
)

# 当班窗口起点，沿用审批时间回放窗结束后的当班段（回放 [65,84)，当班自 88 起）。
LIVE_START = 88


def features_at(case, observation_day):
    """以观测时点统一构造特征；待回执只计到该时点为止的已等时长。

    历史成熟件以“回执到达/失效”为观测时点，当班件以 as_of 为观测时点，
    剩余有效日与紧迫比都相对报价失效日换算，保证训练与推断同口径。
    """
    waited = observation_day - case.waiting_start
    if waited < 0:
        raise ValueError('观测时点早于等待起算日')
    quote_left = case.quote_expire - observation_day
    vendor_lag_days = case.vendor_lag / 24.0
    # 余日为非正时已无回旋，按最紧迫处理；否则用回应时长对余日的占比刻画等不起的程度。
    urgency = vendor_lag_days if quote_left <= 0 else vendor_lag_days / quote_left
    return RiskFeatures(
        waited=waited,
        quote_left=quote_left,
        urgency=urgency,
        vendor_lag_days=vendor_lag_days,
    )


def mature_label(case):
    """结果成熟后的二元标签：失效前是否取得有效报价。

    晚到（失效后才到）的回执不回填为成功，仍记为到期未获有效报价（label=1），
    并打上 late 留痕，避免用事后回执美化历史风险。
    """
    if case.receipt_day is None:
        return None
    in_time = case.receipt_day < case.quote_expire
    return (0 if in_time else 1), (not in_time)


def _mature_before_close(case, close_day):
    """入站与结果都须早于半开窗口终点。"""
    if case.window_day >= close_day or case.receipt_day is None:
        return False
    return case.receipt_day < close_day


def _observation_day(case):
    """历史件的观测时点：在失效与回执之间取较早者，避免用失效后信息。"""
    return min(case.receipt_day, case.quote_expire)


def _to_sample(case, close_day):
    label, late = mature_label(case)
    return MatureSample(case.key, close_day, features_at(case, _observation_day(case)), label, late)


def build_samples(cases, *, train_close=TRAIN_CLOSE, calibration_close=CALIBRATION_CLOSE,
                  live_start=LIVE_START, as_of=None):
    """按各窗关账前的记录切分训练、校准与当班样本。

    - 训练/校准只收结果在各自关账前成熟的案件；晚到回执不回填改判。
    - 历史窗内结果未成熟的案件入隔离，不进入当班，也不参与拟合。
    - 当班段（window_day >= live_start 且不晚于 as_of）的案件进入 live，
      无论是否待回执或已被新报价覆盖，由服务层决定催办/撤销/人工。
    """
    train, calibration, live, excluded = [], [], [], []
    for case in cases:
        if _mature_before_close(case, train_close):
            train.append(_to_sample(case, train_close))
        elif _mature_before_close(case, calibration_close):
            calibration.append(_to_sample(case, calibration_close))
        elif case.window_day < live_start:
            excluded.append((case.key, 'RESULT_NOT_MATURE'))
        elif as_of is not None and case.window_day <= as_of:
            live.append(case)
        else:
            excluded.append((case.key, 'EMBARGO_OR_FUTURE'))
    return (
        tuple(sorted(train, key=lambda s: s.key)),
        tuple(sorted(calibration, key=lambda s: s.key)),
        tuple(sorted(live, key=lambda c: c.key)),
        tuple(sorted(excluded)),
    )


def live_features(case, as_of):
    return features_at(case, as_of)
