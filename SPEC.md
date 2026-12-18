# Hyperliquid + 预测市场 量化分析与自动化交易系统需求规格说明书（SPEC.md）

## 1. 项目概述与核心约束

### 1.1 系统定位
构建一套面向 **Hyperliquid 生态（主永续 DEX + 现货 Spot + HIP-3 传统资产永续如 `xyz:SP500`/`xyz:XYZ100`/`xyz:NVDA`）** 并结合 **预测市场（Polymarket / Kalshi）** 宏观情绪因子的全栈量化交易系统，涵盖：
1. **链上多源数据采集与持久化仓库**（突破公共接口 10,000 条历史截断）
2. **聪明钱归因与市场微结构分析看板**
3. **高保真回测引擎与实时模拟盘（Paper Trading）**
4. **多策略信号引擎**（聪明钱共识、爆仓均值回归、1h 资金费率套利、事件风控过滤）
5. **自动化执行引擎与独立硬风控熔断系统**

### 1.2 核心物理与业务约束（开发必读）
1. **延迟与策略频段定位**：Hyperliquid 公共 WebSocket 自 2026 年 6 月起对盘口推送有降频限制（标准约 5s，fast 约 0.5s 仅 5 档），因此本系统**禁止设计毫秒级做市或高频抢跑策略**，专注于**中低频（15 分钟 ~ 数天）与 Delta 中性套利策略**；数据层需预留 `DataProvider` 抽象接口，支持未来无缝切换至自建非验证节点（`http://localhost:3001/info` + `node_fills` 本地文件流）。
2. **私钥与资金安全隔离**：系统**严禁存储或使用主钱包私钥**，实盘下单必须使用 Hyperliquid 授权的 **Agent Wallet（API Wallet，无提现权限）**，私钥通过环境变量或本地加密配置加载，且建议绑定独立子账户执行。
3. **数据精度与账务防踩坑红线**：
   * `userFills` 仅返回最新 2,000 条，`userFillsByTime` 最多保留最近 10,000 条，系统必须做**本地数据库增量持久化**。
   * `userNonFundingLedgerUpdates` 与 `userFunding` 单次最多返回 500 条，分页游标必须使用 `cursor = lastTs`（**禁止 `lastTs + 1`**，防止漏掉同毫秒事件）并做主键去重。
   * `accountClassTransfer`（Spot ↔ Perp）属于同账户内部划转，**严禁计入外部净入金/出金**。
   * 一笔吃单常被拆成多条 `userFills`（共用同一 `oid`），分析与回测必须先按 `oid` 或 `aggregateByTime: true` 聚合。
   * HIP-3 市场（如 `xyz:SP500`、`xyz:XYZ100`、`xyz:NVDA`）必须先调用 `perpDexs` 获取 `dex` 列表，并在 `metaAndAssetCtxs`、`clearinghouseState`、`frontendOpenOrders` 中显式传入 `dex` 参数。

---

## 2. 推荐技术栈与项目目录结构

### 2.1 技术选型
* **后端与量化引擎**：Python 3.11+（`asyncio`、`FastAPI`、`uvicorn`、`httpx`、`websockets`、`pydantic`、`hyperliquid-python-sdk`、`pandas`、`numpy`、`apscheduler`）
* **数据持久化**：SQLite（本地开发/轻量单机默认，开启 WAL 模式）或 PostgreSQL / TimescaleDB（生产可选，通过 SQLAlchemy / SQLModel 抽象）
* **前端控制台**：React + TypeScript + Vite + TailwindCSS + TradingView Lightweight Charts（或 FastAPI 静态单页控制台）
* **消息通知与远程运维**：Telegram Bot（`python-telegram-bot`）

### 2.2 目标工程目录结构
```text
hl_quant_system/
├── SPEC.md                         # 本需求规格说明书
├── pyproject.toml / requirements.txt
├── .env.example                    # Agent私钥、子账户地址、TG Bot Token、风控阈值配置
├── backend/
│   ├── main.py                     # FastAPI 服务入口与生命周期调度
│   ├── core/
│   │   ├── config.py               # Pydantic 配置管理
│   │   ├── rate_limiter.py         # Hyperliquid 权重令牌桶限流器 (<= 1200 weight/min)
│   │   └── models.py               # 全局领域模型 (Position, CompletedTrade, Order, Signal)
│   ├── data/
│   │   ├── db.py                   # 数据库连接、建表与迁移
│   │   ├── hl_client.py            # Hyperliquid REST + WS 客户端 (含心跳/断线重连/HIP-3)
│   │   ├── pred_client.py          # Polymarket & Kalshi 异步采集客户端
│   │   ├── sync_service.py         # 增量历史同步任务 (Fills/Funding/Ledger/Markets)
│   │   └── analytics.py            # Completed回合重构、资金流向校准、爆仓视角识别、多空比计算
│   ├── strategies/
│   │   ├── base.py                 # BaseStrategy 抽象基类 (on_tick / on_trade / on_liquidation)
│   │   ├── s1_smart_money.py       # 策略1：多因子聪明钱共识策略
│   │   ├── s2_liq_reversion.py     # 策略2：爆仓瀑布均值回归策略
│   │   ├── s3_funding_arb.py       # 策略3：1h 资金费率现期套利 & HIP-3 基差监控
│   │   └── s4_macro_filter.py      # 策略4：Polymarket/Kalshi 事件概率风控过滤门
│   ├── backtest/
│   │   ├── engine.py               # 历史回测引擎 (按oid聚合/反手拆分/动态权益/滑点手续费压测)
│   │   └── paper_broker.py         # 实时模拟盘撮合器 (基于实时 L2Book 深度吃单计算成交价)
│   ├── execution/
│   │   ├── router.py               # 统一订单路由 (支持主DEX/HIP-3/Spot，ALO优先+IOC兜底+cloid幂等)
│   │   └── live_broker.py          # Hyperliquid Agent 实盘签名下单器
│   ├── risk/
│   │   └── guardian.py             # 独立硬风控守护进程 (止损校验/回撤熔断/杠杆限制/断线撤单)
│   ├── api/
│   │   └── routes.py               # 提供给前端看板与控制台的 REST + WebSocket API
│   └── notify/
│       └── telegram_bot.py         # 信号推送、风控告警与 /status /pause /kill 指令
├── frontend/                       # Web 交互控制台
└── tests/                          # 单元测试与回测一致性校验测试
```

---

## 3. 详细功能需求拆解

### 3.1 数据采集与分析引擎（Data & Analytics Module）

#### F1.1 全市场行情与元数据同步
* 启动及每 5~10 秒拉取：`perpDexs`（发现全部 HIP-3 `dex`）、遍历 `["", ...hip3DexNames]` 拉取 `metaAndAssetCtxs`，以及 `spotMetaAndAssetCtxs`（解析 `@107` 等现货代号为可读交易对名如 `HYPE/USDC`，并建立全现货币种实时 USD 价格字典）。
* 计算并存储：标记价（`markPx`）、预言机价（`oraclePx`）、1h 资金费率及年化值（`funding * 24 * 365`）、未平仓量（`openInterest * markPx`）、24h 成交额、基差率 `(markPx - oraclePx) / oraclePx`。

#### F1.2 WebSocket 实时流与全网大单捕获
* 连接 `wss://api.hyperliquid.xyz/ws`，45 秒发送一次 `{"method": "ping"}`，断线指数退避自动重连。
* 订阅重点市场（主流加密 + 活跃 HIP-3）的 `trades` 与 `l2Book`，以及 HLP 清算子金库的 `userFills`。
* 每笔成交按 `(time, coin, tid)` 去重入库；捕获超过阈值（如 `$25,000`）的大单 `users: [buyer, seller]` 地址存入活跃巨鲸候选池。

#### F1.3 交易员档案与 `Completed` 回合重构器
针对任意监控或查询地址，提供完整透视与持久化增量同步：
1. **全资产汇总**：合并查询所有 DEX 的 `clearinghouseState` 与 `frontendOpenOrders`、`spotClearinghouseState`（全现货按实时市价折算 USD）、`delegatorSummary`（质押 HYPE 折算 USD）、以及 `portfolio`（`day/week/month/allTime` 历史净值与 PnL 曲线）。
2. **`Completed`（已完成永续合约回合）重构算法**：
   * 仅过滤永续合约成交（排除 `@`、`#` 与含 `/` 的现货），按 `time` 升序排列。
   * 维护单币种持仓状态机：从开仓至仓位归零（`|endPos| < 1e-8`）合并为 1 条 `CompletedTrade`；若出现反手单（`startPos * endPos < 0`），按比例拆分“平旧仓（含对应比例手续费与全额 `closedPnl`）”与“开新仓”。
   * 精确匹配 `[openTime, closeTime]` 区间内 `userFunding` 中该币种的累计资金费率：`netPnl = grossClosedPnl - totalEntryExitFee + fundingUsd`。
   * 若序列起始笔成交的 `startPosition != 0`，标记 `incomplete_entry = True`（开仓早于公共接口 10,000 条保留边界），避免虚假开仓均价污染样本。
3. **资金流向校准**：计算全周期精确外部净流入 `net_inflow = accountValue - allTime_pnl`，并在明细中区分外部充提（`deposit`/`withdraw`/`spotTransfer`）与内部划转（`accountClassTransfer`）。

#### F1.4 爆仓监控与巨鲸多空比引擎
* **爆仓精确归因**：仅提取带 `liquidation` 对象的成交与 `userNonFundingLedgerUpdates` 中 `delta.type == "liquidation"` 的记录（严禁把清算金库普通 Unwind 减仓算作爆仓）。方向判定规则：`liquidatedUser == queriedAddr` 时，`side == "A"` 为多头爆仓、`B` 为空头爆仓；作为对手方接盘时方向取反。按交易 `hash` 跨表去重。
* **多空持仓比**：定期抽取 Leaderboard Top N 高权益活跃地址（或本地聪明钱库）的实时持仓，输出全样本多空资金比、多空账户数比、主流币种多空分布，以及仓位距强平价区间统计（`0–5%`、`5–15%`、`15–30%`、`30%+`）。

#### F1.5 预测市场外部因子采集（Polymarket & Kalshi）
* 定时轮询 `https://gamma-api.polymarket.com/markets`、`https://data-api.polymarket.com/trades` 与 `https://api.elections.kalshi.com/trade-api/v2/markets`（兼容 `last_price_dollars`、`volume_24h_fp` 新字段，0 成交时取买一卖一中间价）。
* 允许配置关注事件清单（如 FOMC 利率、CPI、BTC 目标价），计算 15 分钟/1 小时隐含概率变化量（`delta_prob`）。

---

### 3.2 量化策略引擎（Strategy Engine）

所有策略必须继承统一基类 `BaseStrategy`，支持配置 `mode: Literal["off", "paper", "live"]`、最大分配本金 `allocated_capital_usd`、独立参数热更新：

#### 策略 S1：多因子聪明钱共识跟单（Smart Money Consensus）
* **交易员池每日重算与准入过滤**：
  * `completed_trades_count >= 20` 且 `median_holding_duration >= 2 hours`（剔除高频刷量机器）
  * `profit_factor >= 1.6`、`win_rate >= 45%`、`calmar_ratio >= 1.5`
  * 剔除“资金流向异常（外部净入金持续陡增扛单）”及“Spot-Perp 等值对冲套利”账户
* **入场信号**：观察池内 `>= K`（默认 3）个不同交易员在 `T`（默认 60）分钟内对同一币种同向开新仓，且当前市场 Top 巨鲸多空比未处于极端反向拥挤区。
* **仓位与出场**：按策略配额的等权或 ATR 反比定仓；当观察池中半数以上发起者平仓，或触发固定止盈止损 / 移动跟踪止损（Trailing Stop）时平仓。

#### 策略 S2：爆仓瀑布均值回归（Liquidation Cascade Mean Reversion）
* **入场信号**：高流动性主币（BTC/ETH/SOL/HYPE）在 `10 分钟` 内单边爆仓额突破历史滚动均值 `3 倍标准差`、OI 同步骤降、且最近 2 分钟盘口买卖深度恢复 & 主动强平流速显著衰减。
* **交易与出场**：逆向轻仓博弈向 `OraclePx` 的短期修复反弹；**强制在极端插针点外 `0.6%~1.0%` 设硬止损**，最大持仓超时（如 `4 小时`）强制平仓。

#### 策略 S3：1 小时资金费率 Delta 中性套利 & HIP-3 基差监控（Funding & StatArb）
* **现货-永续中性套利**：筛选同时存在 Spot 与 Perp 市场的高流动性币种，当过去 `6 小时` 平均年化正资金费率 `> 30%`（且盘口深度满足冲击成本估算，预计费率收益在 `< 24h` 覆盖双边开平手续费）时：
  * 并发执行：`Spot 买入 Q 数量 + Perp 1x 做空 Q 数量`（严格校验两边成交量偏差 `< 1%` 防单腿敞口风险）。
* **退出条件**：年化资金费率持续低于 `5%` 达 `3 小时`，或出现负费率转折时双边同步平仓。
* **HIP-3 基差/周末监测**：对 `xyz:SP500`、`xyz:XYZ100`、`xyz:NVDA` 实时计算 `MarkPx vs OraclePx` 偏离，超过配置阈值发送 Telegram 异动预警或触发低杠杆基差回归测试。

#### 策略 S4：预测市场宏观风控过滤闸门（Macro Regime Filter）
* 作为全局风控调节器叠加到方向性策略（S1/S2）上：当受监控的 Polymarket/Kalshi 宏观事件在 1 小时内概率波动 `>= 10%`，或处于重大宏观数据公布前 30 分钟窗口内，自动将 S1/S2 的新开仓仓位系数乘以 `0.5`（或暂停新开方向性仓位，仅保留平仓与止损）。

---

### 3.3 回测与模拟盘系统（Backtest & Paper Trading）

1. **历史回测器（Backtest Engine）**：
   * 输入目标交易员或策略规则，支持从本地数据库加载完整历史，**按 `oid` 聚合订单**、**过滤 Spot**、**精确拆分反手单**。
   * 必须提供**摩擦压测参数**：单边滑点（默认 `0.05%~0.10%`）、Taker/Maker 费率、资金费率。
   * 输出报表：**扣费后净收益 & ROI、无滑点理想收益对比（量化滑点敏感度）、去极值后收益（剔除盈利前 2 笔）、胜率、Profit Factor、最大回撤、Sharpe/Calmar 比率**。
2. **实时模拟盘（Paper Broker）**：
   * 接收策略产生的 `Signal`，读取**当前真实 `l2Book` 各档位挂单量**模拟吃单成交均价（严禁使用理想中间价 `midPx` 记账），扣除真实费率与每小时 Funding，写入独立 `paper_orders` / `paper_positions` / `paper_equity_curve` 表，方便上线前进行至少 14 天的实况观察。

---

### 3.4 统一执行与硬风控熔断系统（Execution & Hard Risk Guardian）

#### 订单执行路由器（Order Router）
* 统一封装下单、改单、撤单接口，自动识别主 DEX 与 HIP-3 `dex` 前缀，Spot 与 Perp 分路由执行。
* 使用唯一客户端订单号 `cloid` 保证幂等，防止网络超时重试导致的重复开仓。
* **智能执行模式**：非紧急调仓优先下 Maker Post-Only（`ALO`）挂在盘口买一/卖一，超时 `N` 秒未成交自动撤单转 `IOC` 限价（带最大滑点保护价格上限）；每次下单前校验 `order_notional <= top3_book_depth * 15%`，超限自动拆单。

#### 独立硬风控守护进程（Hard Risk Guardian —— 最高优先级，不可被策略绕过）
所有实盘订单在发往交易所前必须经过 `RiskGuardian.approve(order)` 校验，且独立后台每 3 秒巡检一次账户状态：
1. **单笔风险上限**：任何方向性开仓必须关联止损价，单笔最大潜在亏损 `<= 总权益 1.5%`。
2. **回撤熔断（Circuit Breaker）**：当日净值回撤 `>= 5%` 或连续止损 `>= 5` 笔，立即触发全局熔断——撤销所有挂单、平掉全部方向性持仓、锁定系统实盘下单 24 小时并向 Telegram 发送最高级别告警。
3. **杠杆与集中度约束**：账户总实际杠杆 `<= 3.0x`（可配），单一币种名义敞口 `<= 总权益 30%`。
4. **异常盘口保护**：当目标市场买卖价差 `> 0.30%` 或 `|markPx - oraclePx| / oraclePx > 2.0%` 时，拒绝开仓或市价追单。
5. **断线看门狗（Watchdog）与紧急人工接管**：WebSocket 心跳超时 30 秒自动撤销所有未成交主动挂单；支持 Web UI 与 Telegram `/kill` 命令一键全平并暂停所有策略。

---

### 3.5 Web 控制台与 Telegram 运维系统

1. **Web 控制台（包含数据看板 + 策略控制台）**：
   * 保留并升级已有 6 大分析工作区（交易员档案含 `Completed/Recent/Positions/Orders/Spot/Ledger`、全市场终端含 HIP-3、爆仓与多空比、资金流向、回测面板、Polymarket/Kalshi）。
   * 新增 **“策略与实盘控制台”** 页面：展示策略运行模式（Off / Paper / Live）、实时模拟盘 vs 实盘净值对比曲线、各策略分账持仓与今日盈亏、风控熔断状态指示灯、以及一键启停 / 紧急平仓按钮。
2. **Telegram Bot**：
   * **主动推送**：聪明钱共识信号、爆仓异动预警、实盘/模拟盘成交通知、每日 UTC 00:00 盈亏日报、风控熔断告警。
   * **交互指令**：`/status`（查净值与持仓）、`/pnl`（查各策略绩效）、`/pause <strategy>`（暂停策略）、`/kill`（紧急全撤+全平，需二次确认码）。

---

## 4. 非功能性需求与安全规范

1. **密钥与配置安全**：Agent 私钥仅从环境变量读取，日志输出严禁打印任何私钥、完整签名原文或 Token；`.env` 加入 `.gitignore`。
2. **API 限流保护**：实现全局权重令牌桶（不超过 Hyperliquid `1200 weight / min`），当权重使用率 `> 80%` 时自动降级非关键后台轮询任务（如榜单刷新），优先保障下单与风控通道畅通。
3. **可审计性**：每一笔信号生成、风控拦截原因、发单参数、交易所回执与异常堆栈必须持久化落库，支持事后逐笔复盘（滑点审计 = `实际成交均价 - 信号触发时盘口预期价`）。

---

## 5. 分阶段交付里程碑与验收标准

请反重力客户端按以下 4 个阶段依次生成代码与测试，每完成一个阶段运行对应测试并验证通过后再进入下一阶段：

* **Phase 1：数据底座与领域模型（Week 1）**
  * 完成 `hl_client.py`、`pred_client.py`、`db.py`、`rate_limiter.py`、`analytics.py`。
  * **验收标准**：成功同步主 DEX + HIP-3（`xyz:SP500` / `xyz:XYZ100`）行情；对指定地址 `0xbf732ea04197942783e34730ed6e0f6099575d58` 能正确计算 Perp+Spot+Staked 总估值并重构 `Completed` 回合；通过单元测试验证**反手单拆分**、**强平主体/对手方方向**、**`accountClassTransfer` 不计入净入金**。
* **Phase 2：回测引擎、策略实现与实时模拟盘（Week 2）**
  * 完成 `backtest/engine.py`、`paper_broker.py` 与 4 个策略模块（`s1`~`s4`）。
  * **验收标准**：回测能输出含滑点/去极值压力测试报告；`PaperBroker` 能根据真实 `l2Book` 深度计算虚拟成交滑点并连续稳定运行无内存泄漏。
* **Phase 3：Web 控制台、Telegram Bot 与硬风控模块（Week 3）**
  * 完成 FastAPI 路由、Web 前端控制台、`telegram_bot.py`、`risk/guardian.py`。
  * **验收标准**：单元测试模拟触发 5% 日内回撤、价差异常、WS 断线 30s，均能准确触发 `RiskGuardian` 拦截、撤单、熔断并向 TG 发送告警；模拟盘与全套看板前后端联调正常。
* **Phase 4：Agent Wallet 实盘对接与小资金实盘压测（Week 4）**
  * 完成 `execution/router.py` 与 `live_broker.py`，支持先在 Hyperliquid **Testnet** 全流程验证下单/止损/撤单/双腿套利，再切换 Mainnet 子账户小资金运行。
  * **验收标准**：Testnet 下单、`cloid` 幂等重连、ALO 超时转 IOC、以及 `/kill` 紧急全平测试全部通过。
