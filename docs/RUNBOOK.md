# VARIATION BOOK运行手册

更换班次或复算派单时使用。先确认 `/health` 返回 `ok`，再检查以下入口和凭证中的 `run_id`。

| 文档或路由 | 用途 |
|---|---|
| `sample_data/variation_forms_sample.json` | 同时提供拟合、校准、回放和当班的样例 |
| `GET /api/scopebill/overview` | 默认额度和样例处置 |
| `POST /api/scopebill/run` | 用 `capacity` 和 `strategy` 调整派单，也可同时提供 `records` 与 `as_of` |
| `GET /api/scopebill/stages/<环节>` | 样例的分环节核对，可传相同额度、策略 |

导入 JSON 对象时 `records` 为 1–2500 条单据，`as_of` 为整数工日；默认第 96 日。额度接受 1–60，策略接受 `balanced` 或 `focus`。入站异常保留于第一环节。整批缺少成熟窗口时响应 422 并给出原因。

```sh
docker compose exec -T app python -m scopebill.entry evaluate --input sample_data/variation_forms_sample.json --capacity 9
```

在网页筛选单号、作业区或原因，点击结果中的单号查看完整字段与处置证据。下载 JSON 可检视结果、对照原始资料摘要和模型特征版本。

## 续价催办独立核算

续价催办（M9）以报价催办案为输入，不依赖增项签单管线，可在 Python 中直接关账核算：

```python
from scopebill.renewal_reminder import run_reminders, find_voucher, ledger_check, reminder_evidence

ledger = run_reminders(cases, as_of=96)          # cases 为 QuoteCase 列表
find_voucher(ledger, 'SC-1101')                  # 价证登记逐笔回查催办凭证
ledger_check(ledger)                             # 凭证守恒与已发集合核对
reminder_evidence(ledger)                        # 中文核对证据行
```

重跑同一班次时把上一班的 `ledger` 作为 `prior=` 传入：同份报价沿用原凭证号不重复签发，已发催办永久留档；缺可比样本时 `model_status` 非 `READY`，当班件转人工且不自动签发。回归见 `pytest tests/test_renewal_reminder.py`。
