from bisect import bisect_left
from math import fsum

from .contracts import RiskModel, MIN_SAMPLES


def monotone_blocks(samples, increasing):
    """合并破坏单调性的相邻箱。increasing=True 时风险随该特征递增。"""
    intervals = []
    for cut, positives, size in samples:
        intervals.append([cut, positives, size])
        while len(intervals) > 1:
            _, right_pos, right_n = intervals[-1]
            _, left_pos, left_n = intervals[-2]
            left_rate = left_pos / left_n
            right_rate = right_pos / right_n
            violates = left_rate > right_rate if increasing else left_rate < right_rate
            if not violates:
                break
            intervals[-2:] = [[cut, left_pos + right_pos, left_n + right_n]]
    return tuple((cut, pos, n) for cut, pos, n in intervals)


def _cutpoints(values):
    unique = sorted(set(values))
    if len(unique) <= 1:
        return tuple(unique)
    return tuple(sorted({unique[min(len(unique) - 1, i * (len(unique) - 1) // 6)] for i in range(1, 7)}))


def bucketize(samples, coordinate, prior, increasing):
    ordered = sorted((sample.features.as_tuple()[coordinate], sample.label) for sample in samples)
    cuts = _cutpoints([value for value, _ in ordered])
    boxes = [[0.0, 0] for _ in cuts]
    for value, label in ordered:
        box = boxes[bisect_left(cuts, value)]
        box[0] += label
        box[1] += 1
    # 向整体先验做三样本平滑，避免空箱或极端箱。
    smoothed = ((marker, positives + 3 * prior, size + 3)
                for marker, (positives, size) in zip(cuts, boxes))
    return monotone_blocks(smoothed, increasing)


# 已等时长、紧迫比、供应商延迟：越久/越紧/越慢风险越高（递增）；
# 报价余日：越短风险越高（递减）。
INCREASING = (True, False, True, True)
WEIGHTS = (0.18, 0.40, 0.26, 0.16)


def fit_risk_kernel(train):
    prior = (sum(s.label for s in train) + 1) / (len(train) + 2)
    cards = tuple(bucketize(train, i, prior, INCREASING[i]) for i in range(4))
    return prior, cards


def score_kernel(prior, cards, feature_values):
    adjustments = []
    for value, band, increasing in zip(feature_values, cards, INCREASING):
        markers = tuple(marker for marker, _, _ in band)
        idx = min(len(band) - 1, bisect_left(markers, value))
        local_rate = band[idx][1] / band[idx][2]
        adjustment = local_rate - prior
        # 递减特征的局部偏离方向取反，使贡献与风险方向一致。
        adjustments.append(adjustment if increasing else -adjustment)
    score = prior + fsum(weight * adj for weight, adj in zip(WEIGHTS, adjustments))
    return min(1 - 1e-12, max(1e-12, score)), tuple(adjustments)


def shrinkage_calibration(prior, cards, calibration):
    """独立校准：向实绩先验收缩，信任度由预测对实绩的解释增益决定。

    校准样本越充足，可给模型越高的下限信任，避免先验把所有个案压向同一侧；
    小样本仍保持强收缩，防止过拟合。
    """
    centre = (sum(s.label for s in calibration) + 1) / (len(calibration) + 2)
    raw = [score_kernel(prior, cards, s.features.as_tuple())[0] for s in calibration]
    spread = fsum((probability - centre) ** 2 for probability in raw)
    margin = fsum((probability - centre) * (s.label - centre)
                  for probability, s in zip(raw, calibration))
    floor = min(0.35, 0.08 + 0.02 * max(0, len(calibration) - MIN_SAMPLES))
    trust = min(1.0, max(floor, margin / (spread + 0.08 * len(calibration))))
    return centre, trust


def calibrate_probability(probability, calibration):
    centre, trust = calibration
    return probability * trust + centre * (1 - trust)


def fit_model(train, calibration, feature_stamp):
    if len(train) < MIN_SAMPLES:
        raise ValueError('拟合可比样本不足，转人工判读')
    train_pos = sum(s.label for s in train)
    if train_pos == 0 or train_pos == len(train):
        raise ValueError('拟合期无法确认正负样本，转人工判读')
    if len(calibration) < MIN_SAMPLES:
        raise ValueError('校准可比样本不足，转人工判读')
    cal_pos = sum(s.label for s in calibration)
    if cal_pos == 0 or cal_pos == len(calibration):
        raise ValueError('校准期无法确认正负样本，转人工判读')
    prior, cards = fit_risk_kernel(train)
    calibration_param = shrinkage_calibration(prior, cards, calibration)
    return RiskModel(feature_stamp, prior, cards, WEIGHTS, calibration_param,
                     len(train), len(calibration))


def predict_risk(model, features):
    raw, _ = score_kernel(model.prior, model.cards, features.as_tuple())
    return calibrate_probability(raw, model.calibration)
