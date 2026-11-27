from dataclasses import dataclass, field

# 续价催办策略版本，随规则变更而抬升，并进入凭证指纹。
REMINDER_POLICY_VERSION = 'renewal.20261127.v1'
# 到期未获有效报价的风险过线阈值；超过即提前催办。
RISK_THRESHOLD = 0.5
# 拟合/校准所需的最少可比成熟样本，以及正负样本同时存在的要求。
MIN_SAMPLES = 8
# 训练与校准沿用审批时间的半开窗口：入站和结果都须早于窗口终点。
TRAIN_CLOSE = 40
CALIBRATION_CLOSE = 62

# 催办单处置状态。
STATE_URGED = '已催办'          # 已签发并留档，不可撤销
STATE_PENDING = '待回执'        # 仍在等待供应商回执，本窗未到催办线
STATE_RENEWED = '已续价'        # 新报价覆盖复量日，未发催办随之撤销
STATE_MANUAL = '人工判读'       # 缺可比样本等，不自动签发


@dataclass(frozen=True, slots=True)
class QuoteCase:
    """一份报价在一个复量安排上的催办案。

    quote_issue/quote_expire 为报价有效期；survey_day 为已预约的复量日；
    waiting_start 为本次等待供应商回执的起算工日；receipt_day 为空表示尚待回执；
    new_quote_* 描述到本窗关账时已登记的后续报价（可能为空）。
    """

    key: str
    cohort: str
    window_day: int                 # 报价入站（测量）工日
    quote_issue: int                # 报价生效工日
    quote_expire: int               # 报价失效工日（有效期为半开 [issue, expire)）
    survey_day: int                 # 已预约复量工日
    waiting_start: int              # 等待回执起算工日
    vendor_lag: float               # 该供应商历史回应时长（小时）
    receipt_day: int | None = None          # 有效回执到达工日，空=尚待回执
    new_quote_issue: int | None = None      # 后续报价生效工日
    new_quote_expire: int | None = None     # 后续报价失效工日

    def __post_init__(self):
        if not isinstance(self.key, str) or not self.key:
            raise ValueError('催办案必须有单号')
        if not isinstance(self.window_day, int) or not isinstance(self.quote_issue, int):
            raise ValueError('工日必须为整数')
        if self.quote_issue >= self.quote_expire:
            raise ValueError('报价有效期应为递增的半开区间')
        if self.survey_day < self.window_day:
            raise ValueError('复量日不应早于报价入站日')
        if self.waiting_start > self.window_day:
            raise ValueError('等待起算日不应晚于入站日')
        if self.receipt_day is not None and self.receipt_day < self.waiting_start:
            raise ValueError('回执日不应早于等待起算日')
        if (self.new_quote_issue is None) != (self.new_quote_expire is None):
            raise ValueError('后续报价的生效与失效工日须成对填写')
        if self.new_quote_issue is not None and self.new_quote_issue >= self.new_quote_expire:
            raise ValueError('后续报价有效期应为递增的半开区间')
        if not isinstance(self.vendor_lag, (int, float)) or self.vendor_lag < 0:
            raise ValueError('供应商历史回应时长无效')

    @property
    def is_pending(self) -> bool:
        return self.receipt_day is None

    def renewed_covers_survey(self) -> bool:
        """新报价的有效期是否覆盖已预约复量日（半开 [issue, expire) 含 survey）。"""
        if self.new_quote_issue is None or self.new_quote_expire is None:
            return False
        return self.new_quote_issue <= self.survey_day < self.new_quote_expire


@dataclass(frozen=True, slots=True)
class RiskFeatures:
    """到期风险特征，统一以报价失效时点为锚，训练与当班同口径可复算。

    历史成熟件在“回执到达/失效”时点观测，当班件在 as_of 时点观测，
    两者都换算成相对失效日的剩余量，避免训练与推断的时间参照错位。
    """

    waited: int             # 已等时长：观测时点 − 等待起算日（待回执只计已等时长）
    quote_left: int         # 报价剩余有效日：quote_expire − 观测时点（越小越紧迫）
    urgency: float          # 紧迫比：供应商回应时长 / 报价剩余有效日（>1 即等不起）
    vendor_lag_days: float  # 供应商历史回应（天，越慢风险越高）

    def as_tuple(self):
        return (float(self.waited), float(self.quote_left),
                round(self.urgency, 4), round(self.vendor_lag_days, 4))


@dataclass(frozen=True, slots=True)
class MatureSample:
    """关账前结果已成熟的训练/校准样本，含二元到期标签。"""

    key: str
    window_close: int
    features: RiskFeatures
    label: int                 # 1=到期未获有效报价；0=失效前取得有效报价
    late: bool                 # 是否为失效后才到的回执（留痕，不回填改判）


@dataclass(frozen=True, slots=True)
class RiskModel:
    """保序分箱 + 先验收缩的到期风险模型，参数在拟合期冻结。"""

    feature_stamp: str
    prior: float
    cards: tuple[tuple[tuple[float, float, int], ...], ...]
    weights: tuple[float, ...]
    calibration: tuple[float, float]   # (实绩先验中心, 收缩信任度)
    train_size: int
    calibration_size: int

    def __post_init__(self):
        if not self.feature_stamp:
            raise ValueError('风险模型缺少特征版本')
        if self.calibration_size < MIN_SAMPLES:
            raise ValueError('校准可比样本不足，不能冻结到期风险模型')


@dataclass(frozen=True, slots=True)
class ReminderVoucher:
    """逐笔可查的催办凭证；同份报价重跑产生同一凭证号，不重复签发。"""

    voucher_id: str
    key: str
    cohort: str
    quote_issue: int
    quote_expire: int
    survey_day: int
    state: str
    reason: str
    risk: float | None
    waited: int
    issued_day: int | None
    policy_version: str


@dataclass(frozen=True, slots=True)
class ReminderLedger:
    """一次关账的催办留档，已发催办永久留档，未发的可被新报价撤销。"""

    run_id: str
    feature_stamp: str
    policy_version: str
    as_of: int
    vouchers: tuple[ReminderVoucher, ...]
    manual: tuple[tuple[str, str], ...]          # (单号, 原因)
    issued_keys: frozenset[str] = field(default=frozenset())
    model_status: str = 'READY'

    def voucher_for(self, key):
        """价证登记逐笔回查催办凭证。"""
        for voucher in self.vouchers:
            if voucher.key == key:
                return voucher
        return None
