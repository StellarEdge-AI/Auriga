# Atom 置信度门控：harness 侧使用说明

Judge 对每次 Atom 推理给出一个分数 `q_l2`，含义是“当前 L2 子任务由 Atom 自主完成的概率”。harness 可以只记录这个分数，也可以在分数低于阈值时不执行该候选动作、结束本次委托，把控制权交回规划模型。

本文只讲 harness 侧怎么开、怎么读结果。Judge 的模型结构、数据采集、训练和服务端接入见 [services/atom_confidence/README.md](../../services/atom_confidence/README.md)。

该功能默认关闭。关闭时，规划模型看到的文本、工具定义、配置快照、发给策略的请求和委托回执与没有这项功能的代码逐字节相同（`tests/test_atom_mc_unset_identity.py`）。

目前属于实验功能：已有评测没有显示出可分辨的收益，见[评测结论](#评测结论)。

## 前提

| 条件 | 说明 |
| --- | --- |
| 策略服务能评分 | 服务启动时加载 Judge 和同一策略的冻结导出，推理回包里带 `q_l2`。接入方式见 Judge README 的“训练与推理”一节。 |
| Judge 与策略权重对应 | Judge 是针对某一份策略权重和执行协议训练的，换策略权重要换对应的 Judge。服务端按 `policy_id` 校验。 |
| `wall_oss.adapter = atom` | 其他 adapter 下设置这些配置项会报配置错误。 |
| 整局剩余 native steps 已知 | 评分请求要带这个数。取不到时，该次委托以 `policy_error` 结束，说明为 `atom_mc_requires_known_remaining_native_steps`。 |

服务没有返回合法的 `q_l2`（0 到 1 之间的数）时，该次委托以 `policy_error` 结束，说明为 `missing_or_invalid_atom_q_l2`。

## 配置项

三项都在 `wall_oss` 下，默认都不生效。

| 配置项 | 默认 | 取值与含义 |
| --- | --- | --- |
| `atom_mc_min_probability` | `null` | `null`：不评分。`0`：评分并记录，不拦截任何候选。大于 0：某次推理的 `q_l2` 低于该值时，这个候选不执行，本次委托以 `atom_low_confidence` 结束。 |
| `atom_mc_prompt` | `l2_only` | 评分请求用什么提示。`l2_only`：请求改写成只有当前 L2（不带 L1，不带全局任务），这是 Judge 训练时的协议。`as_sent`：请求保持原样（L3 是否发送、当前 L1 都不变），只附加评分所需的字段；要求请求里恰好有一条当前 L2。 |
| `atom_mc_gate_inferences` | `null` | `null`：一次委托内的每次推理都可能被拦截。`N`：只有前 N 次推理可能被拦截，之后的推理照常评分和记录，但一定执行。 |

依赖关系：

- `atom_mc_prompt = as_sent` 和 `atom_mc_gate_inferences` 都要求 `atom_mc_min_probability` 已设置，否则报配置错误。
- `l2_only` 会改变发给策略的提示。在 `atom_l1_v1` 的整步交接下，策略依赖逐个下发的 L1 动作，应使用 `as_sent`。下文的评测全部使用 `as_sent`。

## 三种用法

| 用法 | `atom_mc_min_probability` | `atom_mc_gate_inferences` | 行为 |
| --- | --- | --- | --- |
| 只记录 | `0` | 不设 | 每次推理都评分，执行不受影响。用来看分数分布、选阈值。 |
| 只拦首次推理 | 阈值，如 `0.5` | `1` | 委托开始时分数过低就不交给策略；一旦开始执行就不再打断。 |
| 每次推理都拦 | 阈值，如 `0.5` | 不设 | 执行过程中任何一次分数过低都立即结束委托。 |

示例：在[已评测的整步交接配置](configuration.md#the-evaluated-whole-step-setting-configsatom-whole-step-evaluatedjson)（`configs/atom-whole-step-evaluated.json`）的 `wall_oss` 里加上以下几项，就是“只拦首次推理、阈值 0.5”：

```json
{
  "wall_oss": {
    "atom_mc_min_probability": 0.5,
    "atom_mc_prompt": "as_sent",
    "atom_mc_gate_inferences": 1
  }
}
```

改成“只记录”：把 `atom_mc_min_probability` 设为 `0`，去掉 `atom_mc_gate_inferences`。改成“每次推理都拦”：保留阈值，去掉 `atom_mc_gate_inferences`。

## 结果怎么读

设置了 `atom_mc_min_probability` 后，每次委托的回执多一个 `atom_mc` 字段：

| 字段 | 含义 |
| --- | --- |
| `min_probability` | 本次委托使用的阈值。 |
| `gate_inferences` | 仅在设置了 `atom_mc_gate_inferences` 时出现。 |
| `prompt` | `l2_only` 或 `as_sent`。 |
| `inferences` | 每次评分推理一条记录，按推理顺序排列，见下表。 |
| `q_l2_first` / `q_l2_min` / `q_l2_last` | 本次委托内第一次、最低、最后一次的分数。 |

`inferences` 里每条记录：

| 字段 | 含义 |
| --- | --- |
| `index` | 本次委托内的推理序号，从 0 开始。 |
| `q_l2` | 这次推理的分数。 |
| `below_threshold` | 这个候选是否因分数过低而没有执行。超出 `atom_mc_gate_inferences` 范围的推理始终为 `false`。 |
| `l3_sent` / `l1_sent` | 评分用的请求里是否带全局任务、是否带 L1。 |
| `l1_motion` | 当时的 L1 是本次委托动作列表中的第几个（从 1 开始）；没有 L1 时为空。 |
| `sim_frame` | 这次推理对应的仿真帧。 |

被拦截时：

- 回执的 `stop_reason` 是 `atom_low_confidence`，说明文字为 `Atom L2 probability <分数> below <阈值>`。
- 被拦的那次推理仍然记在推理列表里，执行行数为 0。
- 策略的预测在拦截之前已经存档（`policy_prediction`），可以事后查看没有执行的候选。

## 评测结论

设置：RoboDojo 42×5 的子集，策略为 `robodojo_v2_base_100k_4452` 第 70000 步、不带 refiner，Judge 的策略权重与之一致（所用 Judge 见[下文](#评测所用的-judge-与结论的适用范围)）；整步交接配置加收窄条款（`atom_l1_whole_step_narrow_own = true`），`atom_mc_prompt = as_sent`，阈值 0.5。成功指归一化得分为 1。单轮 50 局左右的结果自身波动约 ±6–7 局。

| 规划模型 | 例子 | 不拦截 | 只拦首次推理 | 每次推理都拦 |
| --- | --- | --- | --- | --- |
| gpt-6.2-sol | 首次分数低于 0.5 的 39 局 | 25.0/39（两轮平均） | 21.5/39（两轮平均） | 25/39（一轮） |
| gpt-6.2-sol | 任一次分数低于 0.5 的 63 局 | 36/63（一轮） | 未测 | 38/63（一轮） |
| gpt-6.3-astra | 首次分数低于 0.5 的 24 局 | 19/24（一轮） | 20/24（一轮） | 未测 |

- 三组对比的差别都在波动范围内。
- “每次推理都拦”时，79 次委托中 52 次被分数停下，策略执行的总步数降到不拦截时的约三分之一，成功率没有变化，每局 token 多约 5%。
- 分数对“这次委托最终完成还是被接管”的区分度有限：按首次分数算，AUC 为 0.61（gpt-6.2-sol，212 次委托）和 0.65（gpt-6.3-astra）。分数高低主要随任务变化，同一任务内区分度更低。
- gpt-6.3-astra 的 155 局上，接入策略（只记录）为 118/155，不接策略为 120/155。

### 评测所用的 Judge 与结论的适用范围

| 项目 | 内容 |
| --- | --- |
| Judge | 训练名 `bj02-judge35-kv30-dfae1b2`，取验证集最优的权重（第 2000 步）。所有评测用的是同一份。 |
| Judge 的代码版本 | `dfae1b2`，即本分支移植进来的版本。 |
| `policy_id` | `atom-v2-4452-172_70000-norefiner-replan16-l3l2l1-gptlevels-v1` |
| 训练数据 | 35 个任务上的采集数据，标签是该次 L2 在纯 Atom 执行下最终是否成功。 |

评测设置与 Judge 训练协议的对应情况：

| 方面 | Judge 训练时 | 评测时 | 是否一致 |
| --- | --- | --- | --- |
| 策略权重 | 4452 线第 70000 步，不带 refiner | 相同 | 一致。服务启动时按 `policy_id` 和冻结专家的校验和核对。 |
| 每次推理执行的步数 | 16 | 24（该配置下 `wall_oss.replan_steps` 的自动值） | 不一致 |
| 评分请求的提示 | 只有当前 L2（`l2_only`） | 带 L1 的原请求（`as_sent`） | 不一致 |

- 后两处偏离都可能降低分数的区分度，它们各自的影响没有单独测过。
- 这不是最新的 Judge。Judge 一侧在此之后还有更新（改用 100k 权重训练和服务、可选的 JudgeCross），那些版本没有评测过。
- 因此上面的结论只说明：这一版 Judge 在上述设置下没有显示出可分辨的收益。它不能说明 Judge 本身无效，也不适用于其他版本的 Judge 或与训练协议一致的设置。

## 相关测试

| 测试 | 覆盖内容 |
| --- | --- |
| `tests/test_atom_mc_unset_identity.py` | 不开时与无此功能的代码逐字节一致。 |
| `tests/test_atom_mc_receipt.py` | 回执字段、拦截行为、`atom_mc_gate_inferences`、配置校验。 |
| `tests/test_atom_client.py` | 评分请求的两种提示方式。 |
| `tests/test_atom_confidence_harness_merge.py` | 置信度与记忆、调用节奏改动的衔接，不需要仿真和模型。 |
| `services/atom_confidence/test_*.py` | Judge 本身，需要模型环境。 |
