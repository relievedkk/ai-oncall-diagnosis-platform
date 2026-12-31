# 已复核故障的离线盲测与配对评分

## 使用前提

在故障评测页选择单一业务来源，经发布复盘和另一位成员复核后冻结批次。仅纳入可追溯的自动诊断，未发布、未复核、排除及重复事件由候选池单独统计。冻结批次最多 500 例。线上环境和预生产环境分开建批，合成脚本、演练和 RCAEval 均不可作为生产统计。

| 文件 | 持有人 | 内容 |
| --- | --- | --- |
| `questions.json` | 候选系统维护人 | 批次、环境、匿名案例编号、告警服务、短规则名、级别、已筛选的结构化观测 |
| `submissions.json` | 候选系统维护人 | 空白结果模板或已填写的候选输出，绑定问题集摘要 |
| `answers.json` | 评分管理员 | 复核结论、真实服务与机理、基线和问题集摘要 |
| `baseline.json` | 评分管理员 | 本批故障发生时的已冻结诊断和用时，未使用后来的修订预测 |
| `report.json` | 评分管理员 | 样本统计、门槛、逐例判定和配对变化，包含可推断标签的结果 |

只把问题集和空白模板交给候选系统。不得将答案、基线、评分详情、原始报告、提示词或其他版本的同一故障作为候选输入。按业务权限保管文件。短标签和指标本身仍可能标识业务，复核时须排除敏感、演示和重复记录。匿名编号跨批次可关联，划分调优集与盲测集前请核对相同编号与故障工单。问题集只有筛选后的观测，无法还原完整线上工具上下文，不能直接推断两次运行的因果效果。

## 文件约定

`app.evaluation.field` 的协议版本为 v1。每份文件按 UTF-8 JSON 编码，最多 32 MiB。冻结对象使用规范 JSON 摘要。问题集不含私有答案摘要。文件摘要用于发现损坏和混批，没有签名能力。离线评分建议从可信台账另存 `answers.json` 的 `digest`，用 `--answers-digest` 核对。页面回填直接使用数据库中的冻结原件。

问题集保留观测类型、状态、短服务名和有效的指标最小值与最大值。仅在存在白名单编码时附加 `metric`，包括 up、request_rate、latency_p95、error_rate、cpu、memory。未知指标不能凭数值猜测含义。原始日志、PromQL、主机实例、操作者信息、证据文本、精确时间和非白名单字段不进入问题集。服务与机理标签只接受中英文、数字及 `_ . : -`，以中英文或数字开头，最长 128 字符。程序过滤常见凭据形态，禁止借用标签传递备注。已确认的人工标签不合规时先修订再复核。历史输出标签不合规时清空对应预测并保留样本。

## 执行步骤

1. 在隔离目录放入问题集，使用工作台模板或执行以下命令。CLI 只处理本地文件，不使用数据库、网络或部署凭据。输出路径须为新文件。

```powershell
python -m app.evaluation.field_cli template --questions questions.json --output submissions.json
```

2. 固定候选程序、工具策略与模型版本。将每例结果填入 `cases`，保留模板头和对应的 `case_id`。耗时使用非负整数毫秒，缺测填 null。提交失败、拒答和超时记录。每个编号最多一条，省略的编号和未修改的模板项都按漏交计算。示例仅展示单行格式。

```json
{
  "case_id": "1234567890abcdef1234567890abcdef",
  "status": "completed",
  "outcome": "diagnosed",
  "predicted_service": "orders",
  "predicted_fault": "pool_exhaustion",
  "complete": true,
  "candidates": ["orders", "database"],
  "latency_ms": 7200
}
```

- `status` 使用 completed、failed、interrupted、dead_lettered。未提交保持模板中的 missing 和其余空值。
- 仅 completed、diagnosed、complete 为 true 并具备两个规范标签时计为完整确诊。候选服务最多 16 项。
- 显式认定误报使用 completed 和 false_alarm，complete 为 false，服务、机理均为 null，候选为空。no_active_alerts 只表示当前没有活动告警。
- 其他 outcome 可填 insufficient_evidence、budget_exhausted、dependency_failed、legacy_unverified，complete 为 false。

3. 在评分端上传候选文件或执行离线对照。候选编号重复、越界、标签不合法、字段不符、批次或摘要不一致均拒绝评分。CLI 返回 0 代表命令成功且达到门槛，1 表示未通过，2 表示输入或文件异常，3 表示样本不足。1 和 3 仍会输出报告。

```powershell
python -m app.evaluation.field_cli compare --questions questions.json --answers answers.json --baseline baseline.json --candidate submissions.json --output report.json
```

## 统计与限制

| 字段 | 计算方式 |
| --- | --- |
| coverage / label_coverage | 已提交数 / 冻结总数，已确认根因或误报数 / 冻结总数。提交包含失败与拒答。未复核任务的占比单独看候选池 |
| service_hit / fault_hit | 完整确诊且服务正确、完整确诊且服务和机理都正确，各自除以人工确认故障数。未交、拒答和执行失败仍在分母中。标签仅忽略大小写 |
| candidate_hit | 已完成任务的首选或候选包含正确服务的例数 / 人工确认故障数 |
| wrong_diagnosis | 误报被确诊，或真实服务或机理判断错误的例数 / 有明确人工结论且给出完整诊断的例数 |
| false_alarm_hit | 正确指出误报的例数 / 人工确认的误报数 |
| latency_ms | 已提交且记录耗时的样本量与最近秩 P50、P95、P99。候选用时由提交方报告，历史用时含当时排队和重试 |
| paired | 对同一编号比较服务与机理同时正确或正确识别误报。记录从错到对、从对到错和正确性不变。未知样本不计入配对变化 |

所有比率给出分子 n、分母 d 和 0 至 1 的 rate，分母为 0 时 rate 为 null。未知样本计入覆盖和用量，不计入正确性。v1 门槛用于筛查，确认故障少于 30 例时只显示样本不足。其余批次要求无漏交、人工明确结论占比至少 80%、失败占比至多 10%、服务命中率至少 80%、机理与服务同时命中至少 70%、错误确诊率有有效分母且至多 10%。门槛只对本批次有效，不具备生产发布授权。业务负责人还需核对来源可信性、案例覆盖、误报数量、逐例退化和独立保留集。
