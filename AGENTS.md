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
- 规则：以 `rqdatac.futures.get_dominant(root, rank=1)`（米筐主力规则）为准，扫描 `configs/*/cta_strategy_setting.json`，合约不一致则备份（`*.bak_<时间戳>`）后改写，并自动跑 `validate_settings.py` 校验。
- 调度：系统 crontab 每日 08:45（开盘前）执行，日志 `logs/roll_dominant_cron.log` 与 `logs/roll_dominant.log`。
- 2026-07-20 建立；当日首次全量执行，13 个账户从 2607 系列换月到 2608（股指期货 2607 于 07-17 到期）。

## 组合策略 paper 运行器（paper_cmd42_lf）

- 脚本：`scripts/run_portfolio_paper.py`（PAPER ONLY，无 gateway、无实盘下单路径），首个 `vnpy_portfoliostrategy` paper 运行器。
- 形态：日度批处理重放（与 paper_ldt / paper_rsimr_ih 同一惯例），非常驻进程；`FakeStrategyEngine` 从 ClickHouse 回放 326 根日线（889/888 连续合约），逐日调 `on_bars` 得当日目标手数。
- 配置：`configs/paper_cmd42_lf/runner_config.json`（仅 runner 层设置）；策略参数唯一来源 = `/root/quant/portfolio_strategy/configs/futures_carver_cmd42_lf.json`（只读注入，禁止复制进本仓库）。
- 校验：`scripts/validate_portfolio_settings.py configs/paper_cmd42_lf/runner_config.json`（独立于 validate_settings.py）。
- 换月：`--update-contracts` 用 rqdatac 主力规则生成 `configs/paper_cmd42_lf/live_contracts.json`（crontab 每周一 08:50）。
- 日志：`logs/portfolio_cmd42_lf/target_<date>.json`；crontab `40 23 * * 1-5` 每日运行（rq_data 23:00 更新之后）。
- 2026-08-04 建立；部署报告 `/root/quant/tasks/results/2026-08-04-cta_live_deploy-cmd42-lf-paper-deploy.md`。

## 组合策略 paper 运行器（paper_carver_au）

- 2026-08-21 建立：AU889 Carver 双向连续 forecast paper，2 实例口径（资金 200 万，vol_target 10%），复刻 paper_carver_lh 形态。
- 配置 `configs/paper_carver_au/runner_config.json`；策略参数唯一来源 = `/root/quant/portfolio_strategy/configs/futures_carver_au889_paper.json`（只读注入）。信号 AU889.SHFE，live 合约映射（当前 AU2610）仅用于手数落地展示。
- 日志 `logs/portfolio_carver_au/target_<date>.json`；crontab `40 23 * * 1-5` 每日运行（rq_data 23:00 更新之后）+ 周一 08:50 `--update-contracts` 换月。
- 仓位变动通知：`scripts/notify_carver_au_change.py`（2026-08-23 新增），链接在 23:40 日度运行之后——对比最新两份 target json，目标手数变化或当日有模拟成交时发 Telegram，空仓不变不推送；`--force` 可强制推送当前状态（测试用）。

## 组合策略 paper 运行器（paper_carver_lh，已下线）

- 2026-08-10 建立、2026-08-11 下线：LH 生猪 Carver 双向 paper 被 cinco LH 日内 3 实例替换（用户决定，cinco R3 差异化 ensemble Sharpe/Calmar 双超 carver 基准）。
- 配置已归档至 `configs/_archive/paper_carver_lh_20260811/`；cron（工作日 23:40 日度运行、周一 08:50 换月）已移除；历史 target 日志保留在 `logs/portfolio_carver_lh/`。

## CTA 日内 paper 账户（paper_cinco_lh）

- 2026-08-11 建立：cinco LH 生猪第 3 轮差异化 3 参数组，3 个独立实例各 1 手（日内策略铁律：mean_pnl 等权 = 独立实例各 1 手）。
- 配置 `configs/paper_cinco_lh/cta_strategy_setting.json`（LH_CINCO_E1/E2/E3，CincoStrategy，`fixed_size=1`）；参数唯一来源 = `cta_developer/data/pipeline/cinco_lh888_wfo_r3/diverse/selection_result.json` 的 selected 字段。
- 信号/执行分离：`signal_vt_symbol=LH888.DCE`（LH889 负价失真按铁律回退 888；日内 888/889 等价），执行合约为 rqdatac 主力（当前 LH2611.DCE，每日 08:45 roll_dominant_contracts.py 自动换月）。
- 运行载体：无常驻进程，与 paper_ldt 同一惯例——每日 19:25 `run_daily_pnl_report.py` 日度回放生成 PnL 日报（`tasks/configs/daily_pnl_reporter.json` 已显式登记，`min_bars=200`：LH 无夜盘完整交易日仅 225 根 1m bar，全局默认 230 会误判数据不完整）。日内自执行，不入 23:50 目标仓位推送。
- 挖掘/ensemble 报告：`tasks/results/20260810-cta_developer-cinco-lh-r3-diverse-ensemble.md`。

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
