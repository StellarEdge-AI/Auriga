# StellarVLA-Atom 与置信度模型（MCJudge）训练问题诊断与下一版训练交接指南

> **配套评测总报告**：[`docs/atom_synergy_v3_report.md`](../atom_synergy_v3_report.md)  
> **适用对象**：VLA 预训练 / SFT / Refiner / 数据标注（`segcap`）/ 置信度模型（`MCJudge`）训练工程师  
> **配套实验与探针数据归档**：`/oss/lose4578/atom_synergy_v3_benchmark_20261216/`

---

## 0. 背景：为什么要调整训练数据与配方？

在对 **150+ 历史评测批次、Bench v1.0（18 模型 × 610 用例 + 1,514 条三维轨迹）、`atom-bench-v2`（12 组权重）以及本轮 840 局 RoboDojo `42×5` 四组公平对齐评测** 做完代码级与 GPU 前向反事实排查后，Harness 侧已完成 Token/缓存修复、被动臂运动学硬锁、三级校准置信度引擎与绿波免检监督（全量 `210` 局单局总 Token 压至 `2.36M`、耗时压至 `854 s`、相比第六节 `mc0` 提速 `2.25×` 且净增 `+8` 局成功）。

与此同时，离线张量审计与 GPU 反事实探针给出了确凿证据：自研 VLA 在 `50k → 70k → 94k → 100k`、`new_4452`、`4480`、`4473 Refiner`、`4511 BCE` 多条线上卡在平台期甚至倒退，**不是推理端归一化组装错误，而是训练数据切分（`segcap`）、动作边界掩码、本体输入处理与选模指标存在 7 个明确根因**。

---

## 一、`new_4452`（及 `4480`）73.7% 异常提前闭爪与 15.7% 抓后不松爪

### 1.1 已排除假说：评测机手工组装 `config.yml` / 归一化参数 = `0%` 责任
- 直接核对 `/oss/jinjing/ckpt/robodojo_v2_base_100k_4452/{49_20000,123_50000,172_70000,231_94000}`、`4473`、`4480` 与旧 `25_20000` / `118_100000` 的 `model.safetensors` 内嵌 `normalizer_{action,propri}.{min,delta}` 张量：**最大绝对误差 `< 3.21e-17`**，夹爪区间严格为 `[0.0, 1.0]`，`normalization.csv` 与分词器 SHA-256 完全一致。
- GPU 原生前向重放与归档轨迹末端误差仅 **`0.714 mm`**、夹爪误差 **`0.00080`**。**切勿通过修改推理端归一化偏移修补闭爪偏置（实测会破坏正常抓取）。**

### 1.2 真实物理机制：粉色积木视觉抓取劫持（Visual Grasp Hijack）
- 在 Bench v1.0 第 3.2 节开爪垂直下探测试（复用 `align_blocks` 桌面，右前方摆有 3 块粉色积木）中：`4452_50k` 无视蓝色靶点指令，以 **`12.40 mm/step`（旧 `50k` 的 `8.1×` 速度）** 飞扑向 `(+210, +222) mm` 处的粉色积木并闭爪（`gL ≈ 0.32–0.36`）。
- **三项 GPU 反事实实证**：
  1. `4452_50k` 在开爪下探指令下的 3D 轨迹，与显式输入 `"Grasp the pink block"` 轨迹余弦相似度高达 **`+0.9270`**（旧版 `old50k_noref` 为 `-0.3186`）；
  2. **非 `wall-oss` 底座对照**：从 `szgpu03_pretrain_4466_0_65000` 起训但使用同一套 v2 数据和配方的 **`4480_35k`**，同场景出现 **`100.0%`（24/24）首块闭爪（`gL = 0.0004`）**，与抓积木余弦相似度 **`+0.9742`**；
  3. **图像抹除反事实**：将画面中 3 块粉色积木用桌面纹理抹除（Inpaint）后，`4452_50k` 飞扑率立刻从 **`62.5% → 0.0%`**，首块误闭爪率从 **`37.5% → 0.0%`**。

### 1.3 四大训练数据与配方病根（`segcap` + `train_v2.yml`）
审计 3,500 局 `robodojo_sim_arx_x5` 标注（对照 `/oss/yutong/atom_targeted_20261207/robodojo_sim_arx_x5_fine_labels/meta/fine_summary.json` 与 `segcap/rules.py:144-154`）：
1. **`segcap` 粗粒度捆绑造成 `15.5 : 1` 闭爪统治**：`12,724` 条 `grasp` 捆绑了“31 帧开爪接近 + 9 帧闭爪 + 10 帧上提”，原生 `qc=True` 的纯 `reach` 仅 **`750` 条**；同理 `9,089` 条 `place` 捆绑了搬运 + 11 帧松爪，纯 `release` 仅 `1,474` 条（直接导致 3.1 节 `15.7%` 抓后不松爪）；全库 `hold` / 空爪 `close` / `home` 为 **`0` 条**。
2. **`filter_l1_qc: true` 将 `align_blocks` 非抓取动作 100% 过滤成 `0` 条**：100 局 `align_blocks` 中 `grasp|qc=True` 有 `132` 条，而 `reach`（`9` 条）和 `push`（`53` 条）全部因 `qc=False` 被屏蔽（存活 **`0` 条**），使模型学到 $P(\text{抓粉色积木} \mid \text{场景}) = 100\%$。
3. **跨原子动作窗口未掩码泄漏（`33.5%` 的 `reach` 样本监督了 `grasp` 动作）**：`4452/4480` 设置 `joint_atom_tasks: false` + `mask_actions_after_atom: false` + `mask_actions_after_l2: true`，导致 `750` 条 `reach` 的 `26,881` 个采样锚点中有 **`33.5%`（`9,004` 个）跨界进入下一段 `grasp`**，其中 **`9.27%`（`2,493` 个）顶着纯 `reach` 文本直接训练了闭爪帧**。
4. **冻结词嵌入 + 高文本 Dropout 削弱指令约束力**：冻结 `embed_tokens`/`lm_head`、压低 VLM 学习率至 `3e-6` 并设 `drop_{global,sub,atom}_task = 0.30/0.30/0.25`，使非规范指令轻易被视觉先验覆盖。

### 1.4 下一版必改动作
- **切换细粒度数据源**：
  - `/oss/yutong/atom_targeted_20261207/robodojo_sim_arx_x5_fine`（已拆出 `12,722` 条纯 `reach` + `9,089` 条纯 `release`）
  - `/oss/yutong/atom_targeted_20261207/robodojo_sim_arx_x5_targeted_sim`（含 `915` 局 `hold` / 空爪 `close` / `home` / `retreat` 控制原语与负样本）
- **更新 `train_v2.yml` 关键配置**：
  ```yaml
  mask_actions_after_atom: true          # 原为 false；阻断 reach->grasp 33.5% 跨段泄漏
  idle_command_probability: 0.10         # 原为 0.0；训练动作完成后保持零增量静止
  filter_l1_qc: false                    # 或修正 QC 规则，严禁将 align_blocks 等任务的 reach/push 清零
  drop_global_task: 0.15                 # 原为 0.30
  drop_sub_task: 0.15                    # 原为 0.30
  drop_atom_task: 0.10                   # 原为 0.25；并对 targeted_sim / fine 动词对比集关闭 prompt dropout
  # freeze_modules 中移除 embed_tokens（恢复 VLM 5e-6 正常指令对齐能力）
  ```

---

## 二、抓稳后脱手（27%–53%）、负向动词失灵（0%）与被动臂连带挥动（23%–33%）

1. **实测现象**：建立抓取后运动途中意外滑落率 `26.7%–53.3%`；单发 `close`/`retreat` 服从率 `0/28 (0%)`，发 `hold` 仍有 `74%–78%` 概率伸手抓物；单臂任务中 `"Keep still"` 被动臂在首块产生 `211–240 mm` 连带挥动。
2. **训练改进建议**：
   - 单臂样本对 `"Keep still"` 被动臂施加显式零相对位姿增量（$\Delta p = 0, \Delta R = I, \Delta g = 0$）监督（`idle_arm_weight >= 0.5`），并清洗演示数据中闲置手采集抖动；
   - 在动作专家输出头增加 1 维 **`done_logit`（`<END_ATOM>` 原子动作完成概率）**，以 `atom_end` 帧监督，替代推理端基于夹爪阈值的启发式切段。

---

## 三、干净单臂空间精度与半空持物起手盲区

1. **剥离 Bench v1.0 的“D6+D7 偏科错觉”**：自研权重总分超 `wall_oss` 全部来自 D6 亮度增强与 D7 两个特定双臂任务；在核心干净单臂 **D1–D5（满分 80）** 上，`wall_oss`（`31.30`）仍排第 1（238 例空间配对 `95:65` / `88:71` 领先）。
2. **三大空间盲区补数据方向**：
   - **三维终点精度与 Z 轴高度多样性**：当前终点中位误差 `65.6–88.5 mm`（严格 `<2–3 cm` 仅 `2.1%–2.9%`），需补充货架/垫高块/深槽高度变化，防止桌面高度过拟合冻结；
   - **Yaw 旋转放置（`offset_rotated` 当前 `0/79 = 0%`）**：专项增加带偏航角转腕对齐样本；
   - **半空持物起手切片（3.3 持物对齐当前 `0/48 = 0%`，100% 俯冲桌面并在第 17 步脱手）**：训练采样必须加入 **Mid-Episode / In-Hand 随机持物起点**，对齐 System 2 中途交接或重抓续跑分布。

---

## 四、`4511` BCE 夹爪头代码缺陷与二阶段 Refiner（`ref20k` / `4473`）负收益

1. **`4511` BCE 抹零本体夹爪开度 Bug（`wall_x/model/action/processor.py:115, 332, 458, 518`）**：
   - `gripper_loss="bce"` 模式下代码将 `proprioception`（`bce_state_indices`）与 `noisy_action` 的夹爪维度强制置 `0`，使动作专家丧失实测夹爪开度输入，25Hz 夹爪正负翻转抖动飙升 `9–17×`，`atom-bench` 跌至 `41.4%`。
   - **要求**：保持连续 MSE 夹爪回归（`binarize_gripper: false`, `pin_gripper_unit_range: true`）；任何夹爪头严禁抹零 `proprioception` 实测夹爪状态。
2. **二阶段 Refiner（`ref20k` / `4473`）偏置放大问题**：
   - `4` 轮迭代仅对最后 `1` 轮反传梯度，压慢速度 `-12%`，且 `4473_ref20k` 将 `4452` 第 24 步误闭爪从 `10.5%` 放大至 **`84.2%`**（本轮 18 局盲测亦证实 `atomref_ref` `0.433` 显著低于无 Refiner 的 `old100k_noref` `0.683`）。
   - **要求**：Base 数据偏置修净前推理端统一 `--refiner off`；后续重训 Refiner 需改为多步展开反传并加入速度幅值保持约束。

---

## 五、置信度模型 `MCJudge` 下一版重训与 Checkpoint 出厂门禁

1. **`MCJudge` 升级建议**：
   - 采集覆盖全部 **42 个任务**、对齐线上 `replan=24`，并重点混入 **System 2 执行若干步后再交接给 VLA 的中途状态**；
   - 由单头升级为双头：**Head 1（`p_complete`）** 以物理落座达标标真值，**Head 2（`p_hazard_next`）** 预测未来 1–2 个 Chunk（24–48 步）内的失速/空闭/掉物短期风险；
   - 出厂在未见任务折（Leave-Tasks-Out CV）上拟合温度参数 `temperature` 写入模型元数据。
2. **Checkpoint 出厂选模门禁纠偏（停止用单轮 `atom-bench-v2` 总分选模，其与 RoboDojo 多步表现负相关 $r = -0.423$）**：
   - **门禁 1**：Bench v1.0 干净单臂 **D1–D5 > `31.30`**，且 3.2 开爪下探误闭爪 `< 10%`、3.1 不松爪 `< 5%`、空间中位误差 `d3 < 50 mm`、`offset_rotated` 与 3.3 持物对齐脱离 `0%`；
   - **门禁 2**：`atom-bench-v2` **首调一次成功率（`delegations == 1`）** ≥ 3 种子均值提升，且 `policy_error == 0`；
   - **门禁 3**：RoboDojo `10×5` 固定同集（搭配 [`configs/atom-synergy-v3.json`](../../configs/atom-synergy-v3.json)）在共调局上净胜 `old100k_noref` 与 `wall_oss`。
