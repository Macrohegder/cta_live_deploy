# CTA Live Deploy — 实盘部署仓库规范

> 本仓库是 CTA 策略**唯一实盘部署来源**。交易服务器从此仓库拉取策略代码与账户配置。

## 目录结构

```
cta_live_deploy/
├── strategies/                  # 经校验的策略代码（唯一实盘来源）
├── configs/
│   ├── accounts.yaml            # 账户定义（由 tracker 维护，本仓库只读使用）
│   ├── nav/cta_strategy_setting.json
│   └── luyl/cta_strategy_setting.json
├── scripts/
│   ├── build_deploy.py          # 构建部署包（唯一核心脚本）
│   ├── validate_settings.py     # 配置校验
│   ├── sync_strategies.py       # 策略代码同步
│   └── .DEPRECATED_generate_setting_from_deploy_config.py_BANNED  # 已废弃的第二套部署路径
└── deploy-manifest.json         # 部署清单
```

## 铁律

1. **策略代码唯一来源**：`strategies/` 目录中的代码必须从 `cta_developer/cta/strategies/` 原样复制，禁止手工修改，禁止自动改写 import 路径。
2. **配置唯一来源**：`configs/*/cta_strategy_setting.json` 必须通过 `build_deploy.py` 生成，禁止手工编辑。
3. **单一部署入口**：实盘部署配置必须通过 `build_deploy.py` 生成；`generate_setting_from_deploy_config.py` 已废弃并标记为 `.DEPRECATED_*_BANNED`。
4. **市场元数据不外泄**：合约乘数、收盘时间等市场元数据必须从 `data_operator` 共享配置或 `cta_engine` 读取；脚本中的硬编码默认值必须标注 `TODO` 待替换。
5. **禁止提交敏感信息**：API Key、账户密码、Bot Token 等不得进入本仓库。
6. **每次部署必须有 manifest**：`deploy-manifest.json` 记录来源 commit、生成时间、校验和。
7. **交易服务器只读**：交易服务器仅从本仓库拉取，禁止在交易服务器上修改文件后回传。

## Git 提交规范

- `config: deploy crypto strategies for nav/luyl (YYYY-MM-DD)` — 常规部署
- `feat: add NewStrategy to live deploy` — 新增策略
- `fix: correct fixed_size for XauIntradayStrategy_XAU` — 修复参数
- `chore: sync strategy code from cta_developer@abc1234` — 同步代码

:root/quant/cta_live_deploy/AGENTS.md

## 跨项目协作

| 动作 | 源头 | 目标 | 说明 |
|------|------|------|------|
| 策略代码同步 | cta_developer/cta/strategies/ | cta_live_deploy/strategies/ | 通过 sync_strategies.py 原样复制 |
| 单策略参数 | cta_developer/cta_strategy_setting_*.json | build_deploy.py 输入 | 最优参数 |
| 组合权重 | portfolio_optimizer/data/portfolio_opt_*.json | build_deploy.py 输入 | 风险平价结果 |
| 账户定义 | tracker/config/accounts.yaml | cta_live_deploy/configs/accounts.yaml | 由 tracker 维护，本仓库读取 |
| 实盘部署 | cta_live_deploy/ | 交易服务器 | git pull |

## 与其他 Agent 的协作

| 协作对象 | 关系 | 说明 |
|---------|------|------|
| `cta_developer` | 上游 | 策略源码和单策略参数来源 |
| `portfolio_optimizer` | 上游 | 组合权重来源 |
| `tracker` | 上游 | 账户定义（`accounts.yaml`）与绩效数据来源 |
| `spread_trader` | 平行 | 套利策略实盘部署不经过本仓库 |
| `data_operator` | 依赖 | 市场元数据与实盘数据异常处理 |

**边界说明**：本仓库是 CTA 策略**唯一实盘部署来源**，只负责构建、校验、同步部署包，不处理套利策略实盘部署，不独立生成账户配置或策略源码。

## 主力合约自动换月

- 脚本：`scripts/roll_dominant_contracts.py`（`--dry-run` 只看不动，`--account <id>` 指定账户）。
- 规则：以 `rqdatac.futures.get_dominant(root, rank=1)`（米筐主力规则）为准，扫描 `configs/*/cta_strategy_setting.json`，合约不一致则备份到 `logs/config_backups/<account>/`（gitignore 覆盖，不再写入活跃配置目录）后改写，并自动跑 `validate_settings.py` 校验。
- 调度：2026-12-20 起每日 08:45 自动 cron 已撤销，仅保留手动执行；历史日志为 `logs/roll_dominant_cron.log` 与 `logs/roll_dominant.log`。
- 2026-07-20 建立；当日首次全量执行，13 个账户从 2607 系列换月到 2608（股指期货 2607 于 07-17 到期）。
- 2026-10-17 起：实际发生换月时推送 Telegram（逐实例列旧→新合约），并提示 trailing 状态类策略（cinco 等）换月重启后止损/峰值状态在新合约价格尺度上重建、与 paper 回放口径可能短期分叉。

## 组合策略 paper 通用运行框架（paper_cmd42_lf 已下线）

- `paper_cmd42_lf` 于 2026-08-04 建立、2026-08-05 在提交 `27245df` 中退役；配置与 cron 已移除，部署报告保留在 `/root/quant/tasks/results/2026-08-04-cta_live_deploy-cmd42-lf-paper-deploy.md`。当前无活跃组合 paper 账户，不得根据历史示例直接恢复调度。
- 通用脚本：`scripts/run_portfolio_paper.py`（PAPER ONLY，无 gateway、无实盘下单路径），保留手工执行和历史研究能力；配置统一通过 `--config <runner_config.json>` 显式传入。
- 形态：日度批处理重放，非常驻进程；`FakeStrategyEngine` 从 ClickHouse 回放日线，逐日调 `on_bars` 得目标手数。校验使用 `scripts/validate_portfolio_settings.py <runner_config.json>`。
- 换月：`--update-contracts` 用 rqdatac 主力规则生成所传 runner 配置指定的 `live_contracts.json`；是否恢复调度必须另行经用户确认。
- 逐日盈亏账本（2026-10-31 新增）：正式日度运行幂等覆写 `logs/<log_dir>/daily_pnl.csv`（date,gross_pnl,commission,slippage,net_pnl,equity；收盘价成交 + 佣金 + 1 跳滑点，与回测口径一致；回放含 warmup 全段覆写，preopen/dry-run 不写），供历史 ERC 数据与研究拼接。
- 数据就绪守卫（2026-11-06 新增）：正式批处理可按 rqdatac 日历检查全部品种日线是否更新，未齐则有界等待；超时带 `data_lag_symbols` 写账本并告警。该机制属于历史 paper 框架能力，当前无活跃 cron。
- 未吸收盘前单对账（2026-11-06 新增）：preopen 出单成功时记录 `position_deltas`；下次 preopen 在账本滞后时并入已出单，缺字段则阻断，供历史审计及任何后续单独批准的组合 paper 账户复用。

## 组合策略 paper 运行器（paper_carver_au，已下线）

- 2026-08-21 建立、2026-10-24 下线：用户确认 AU 已由 cmd37 覆盖，不再单独维护 AU Carver。
- 配置归档至 `configs/_archive/paper_carver_au_20261024/`；工作日 23:40 日度运行和周一 08:50 换月 cron 已撤销，历史 `logs/portfolio_carver_au/` 与研究产物保留；ERC 引擎、月度体检和部署对账中的独立 AU 数据腿同步移除。
- 通用仓位变动通知仍使用 `scripts/notify_carver_au_change.py --config <runner_config.json>`；2026-10-24 起 `--config` 为必填，不再默认回退到 AU。

## 组合策略 paper 运行器（paper_cmd37，已下线）

- 1000w paper_cmd37 于 2026-10-20 建立、2026-10-22 停止跟踪，原有日度、盘前和换月 cron 当时已撤销。
- 配置已归档至 `configs/_archive/paper_cmd37_20261022/`，一次性 500w 建仓配置归档至 `configs/_archive/paper_cmd37_500w_build_20261022/`；历史账本 `logs/portfolio_cmd37/` 保留作记录；500w 后继账户 paper_cmd37_500w 已于 2026-12-02 停止维护并归档。

## 组合策略 paper 运行器（paper_cmd37_500w，已下线）

- 2026-10-22 建立，2026-12-02 用户确认停止日常维护、不再生成交易清单并清除相关程序任务。
- 工作日 09:02 换月预警、19:03 盘前清单、23:50 日度运行与仓位推送 cron 均已撤销；19:10 四账户合并算法单 cron 同步撤销。
- 配置归档至 `configs/_archive/paper_cmd37_500w_20261202/`；历史账本、日志、算法单与研究产物保留。策略源码和 `portfolio_strategy` 研究配置不删除。
- 该账户与 Carver LC/SI/LH 已于同日从 ERC 账本、部署对账、20:00 统计和月度体检中整体移除。

## 组合策略 paper 运行器（paper_dom_intl_ls_k8，已下线）

- 2026-11-06 建立，2026-11-19 用户确认不再维护且不上线。k8 策略源码、回测入口、策略配置、paper 配置与任务 spec 已删除；工作日 09:04 换月预警、19:04 盘前清单、23:56 日度运行及仓位变动推送 cron 已撤销。
- 历史账本 `logs/portfolio_dom_intl_ls_k8/`、运行日志与研究报告保留作记录；该账户从未接入实盘、ERC 账本或 20:00 策略统计，其他 paper 账户与通用运行器不变。

## 单品种 Carver paper（paper_carver_lc/si/lh，已下线）

- 2026-10-22 建立，2026-12-02 用户确认停止日常维护、不再生成交易清单并清除相关程序任务。
- 工作日 08:56/08:58/08:59 换月、19:00/19:01/19:02 盘前清单、23:44/23:46/23:48 日度运行与仓位推送 cron 均已撤销。
- 配置分别归档至 `configs/_archive/paper_carver_{lc,si,lh}_20261202/`；历史账本、日志、算法单与研究产物保留。策略源码和 `portfolio_strategy` 研究配置不删除。
- `cinco_lh_live` 不受本次清理影响，配置保留，通用换月仅手动执行。

## 每日算法单合并推送（merge_daily_algo_csvs.py，已停用）

- 原仅服务 paper_carver_lc/si/lh 与 paper_cmd37_500w 四账户；2026-12-02 随四账户停止维护，19:10 合并推送 cron 已撤销，不再生成新的合并交易清单。
- 脚本已移至 `scripts/_archive/merge_daily_algo_csvs.py`，仅作历史审计；`logs/algo_orders_merged/` 历史合并 CSV 保留作记录，不属于活跃任务；四账户专属 preopen 任务也已全部撤销。

## CTA paper 账户（paper_cinco_lh / paper_cinco_lc_cj，已下线）
- 2026-10-24 用户确认下线：LH/LC 改由独立 Carver 策略覆盖，CJ 的 cinco 纯空 paper 一并停止。配置分别归档至 `configs/_archive/paper_cinco_lh_20261024/`、`configs/_archive/paper_cinco_lc_cj_20261024/`。
- 两个账户已从 `tasks/configs/daily_pnl_reporter.json` 和自动发现中移除，20:00 统计中的 cinco LH 段同步删除；历史日报、研究配置和策略源码保留。
- `cinco_lh_live` 不在本次 paper 清理范围内，配置与运行保持不变。

## CTA paper 账户（paper_rsimr_ih，已下线）

- 2026-08-04 建立、2026-10-30 下线：rsimr IH 只做多 ensemble（RsiMeanReversionEnsembleStrategy 单实例 hard_vote_3，max_lots=1，signal_vt_symbol=IH889），用户确认与 IM 跨月 paper 一并下线。
- 配置归档至 `configs/_archive/paper_rsimr_ih_20261030/`；`strategies/rsi_mean_reversion_strategy.py` 与 `strategies/rsi_mean_reversion_ensemble_strategy.py` 同步副本已删除（源保留在 `cta_developer/cta/strategies/`）；日报器 auto_discover 不再拾取；ERC 引擎/部署对账/月度体检与 20:00 统计推送中的 rsimr 段同步移除；历史日报与研究配置保留。

## CTA 日内 live 账户（cinco_lh_live）

- 2026-08-24 部署（git 98e27f9）：cinco LH 三实例（LH_CINCO_E1/E2/E3，与 paper_cinco_lh 同参数同固定 1 手），运行于交易服务器（从本仓库 git pull）。
- 配置 `configs/cinco_lh_live/cta_strategy_setting.json`（vt_symbol 随 `roll_dominant_contracts.py` 手动换月，当前 LH2703.DCE；三实例均显式 `direction=0` 双向；`signal_vt_symbol=LH888.DCE` 仅元数据，add_strategy 前 pop，live 直接跑真实合约 tick）。
- 持仓可见性：`scripts/report_live_positions.py`（2026-10-17 新增）读取交易服务器 `cta_strategy_data.json`（vnpy 自动持久化 pos），每日收盘后推送实例持仓到 Telegram；cron 行需在交易服务器上手工加一次（见脚本 docstring）。
- 换月通知：`roll_dominant_contracts.py` 在实际发生换月时推送 Telegram（2026-10-17 新增），并提示 trailing 状态类策略换月重启后的状态重建分叉风险。
- 2027-01-01 仓库治理清理：策略 `direction` 参数与三实例配置同步补齐，R1–R5 全部通过；账户已纳入 `deploy-manifest.json`，checksum 与 setting 一致。

## CTA 日内 paper 账户（paper_kama_ic，已下线）

- 2026-09-24 建立、2026-10-10 下线：KAMA+ATR 日内趋势（15min）IC 腿 5 实例（IC_KAMA_E1..E5 各 1 手等权），用户确认不再需要，随 IC/IH 跨月观察仓一并下线。
- 配置已归档至 `configs/_archive/paper_kama_ic_20261010/`（含一次性 889 回填配置）；`strategies/kama_atr_trend_strategy.py` 同步副本已删除（源保留在 `cta_developer/cta/strategies/`）；日报器 auto_discover 不再拾取；ERC 引擎/对账/体检中的 kama_ic 腿同步移除。
- 历史：部署报告 `tasks/results/20260924-portfolio_optimizer-kama-ic-paper-deploy.md`；候选评估 `tasks/results/2026-08-08-portfolio_optimizer-book-kama-ic-candidate.md`。


## CTA 主组合 live 账户（cross_session_main_live）

- 2027-01-01 起将 `paper_cross_session_main` 与 `cross_session_ag_au_sn_live` 去重合并为唯一主账户 `cross_session_main_live`，共 15 个实例。旧配置分别归档至 `configs/_archive/paper_cross_session_main_20270101/`、`configs/_archive/cross_session_ag_au_sn_live_20270101/`；交易服务器切换与重启由用户决定。
- 当前构成：RP_T 目标 30 手，RP_IC/RP_IF 目标 0；IC/IM 各 2 个 LDT 实例且各 1 手；PT 两个 LDT 实例各 1 手；LC 一个 LDT 实例固定 2 手；AG/EB 各 1 手、AU 3 手；SN 保留 `sn_CSLDT` 1 手与 `sn_CSLDT2` 2 手，合计 3 手。RP_IC/RP_IF/RP_T 继续作为交易服务器既有外部实例。
- 去重规则：商品 live 中的 AG/AU/EB 与主配置重复，不再并入；商品 live 的 SN 与 `sn_CSLDT` 重复，仅保留主配置中的两组 SN 参数。除 EB 使用 2027-01-01 当前源码重验参数外，其余实例与原主配置逐项一致。
- 配置 `configs/cross_session_main_live/cta_strategy_setting.json`，策略副本 `strategies/cross_session_limited_dual_thrust_strategy.py`，来源 `configs/cross_session_main_live/research_provenance.json`。EB `day_all` 绑定当前源码全样本 GA 清单（1952 笔、Sharpe 0.7918、yellow）；SN 旧 WFO/full_sample 来源继续保留 `legacy_missing` 警告，证据等级不升级。
- 历史：商品 live 于 2026-12-28 部署 AG/AU/SN，2027-01-01 新增 EB；用户明确选择 AU 1 手并覆盖原组合 0 手结论，AG/AU/SN/EB 及本次统一主账户均未重新做组合优化，手数以用户确认记录为准。
- 2027-01-01 稳健增配：依据 `tasks/results/20270101-commodity-intraday-robustness-allocation.md`，AU `fixed_size` 1→3、`sn_CSLDT2` 1→2，其余实例与手数不变；商品合计 9→12 手，250 日三腿测算商品风险贡献 17.78%→32.48%，AU/SN 商品内部风险份额 35.52%/32.16%。组装配置 `tasks/configs/cross_session_main_live_robust_assemble_20270101.json`。
