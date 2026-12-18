# Hyperliquid + 预测市场 量化分析与自动化交易系统 (ai-hl-trade)

基于 Python 3.11+ / FastAPI / SQLAlchemy / TradingView 构建的面向 **Hyperliquid 生态（主永续 DEX + 现货 Spot + HIP-3 传统资产永续如 `xyz:SP500`/`xyz:XYZ100`/`xyz:NVDA`）** 并结合 **预测市场（Polymarket / Kalshi）** 宏观情绪因子的量化交易系统。

## 🌟 核心特性

1. **链上多源数据采集与增量仓库**：
   - 支持 Hyperliquid 权重令牌桶限流保护（<= 1200 weight/min，使用率 > 80% 自动降级非核心后台请求）。
   - 自动发现与遍历全部 HIP-3 市场（如 `xyz:SP500`、`xyz:XYZ100`、`xyz:NVDA`）及 Spot 交易对解析（如 `@107 -> HYPE/USDC`）。
   - 增量同步 `userFillsByTime`、`userFunding`、`userNonFundingLedgerUpdates`，严格使用 `cursor = lastTs` 分页防丢漏与主键去重。
   - 异步轮询 Polymarket (Gamma/Data API) 与 Kalshi v2 市场 implied probability 与 15m/1h 波动量。

2. **微结构与交易员深度透视**：
   - **`Completed` 永续回合重构**：按 `oid` 聚合拆单、过滤现货、精确拆分反手单、计算持有周期、匹配期间 Funding 计算净收益。
   - **资金流向精准校准**：`net_inflow = accountValue - allTime_pnl`，严格剔除内部划转（`accountClassTransfer`）。
   - **爆仓精确归因**：区分强平主体与接盘对手方视角，按交易 Hash 跨表去重；计算巨鲸多空比与强平距离分桶。

3. **高保真回测与实时模拟盘（Paper Trading）**：
   - **回测引擎**：提供单边滑点、Taker/Maker 费率压测，输出理想收益对比（滑点敏感度）、剔除前 2 笔极值收益、胜率、PF、MaxDD、Sharpe 与 Calmar。
   - **模拟撮合盘**：基于实时 `l2Book` 各档位买卖深度吃单计算实际成交均价与滑点，扣除真实费率并按小时计提 Funding。

4. **多策略信号引擎 (S1 ~ S4)**：
   - **S1 聪明钱共识跟单**：基于胜率、PF、Calmar、中位持仓时长与反作弊过滤的高质量交易员池，K 人同向共识入场与协同退出。
   - **S2 爆仓瀑布均值回归**：主流币 10 分钟单边爆仓突破 3σ、OI 骤降、流速衰减且盘口深度恢复时逆向博弈回归 OraclePx，极端插针外硬止损。
   - **S3 资金费率套利 & HIP-3 基差监控**：6h 年化费率 > 30% 并发执行现货买入 + 永续做空 Delta 中性套利；监控 HIP-3 标的基差偏离。
   - **S4 宏观事件风控过滤门**：Polymarket/Kalshi 1h 隐含概率波动 >= 10% 或重大事件公布前 30m 自动调减方向性仓位至 0.5x。

5. **独立硬风控熔断系统 (Risk Guardian)**：
   - 单笔开仓强制要求止损价，单笔最大潜在亏损 <= 1.5% 总权益。
   - 日内回撤 >= 5% 或连续止损 >= 5 笔立即触发 24h 全局熔断（撤销所有挂单、平掉方向性持仓、锁定实盘）。
   - 总实际杠杆 <= 3.0x，单一币种名义敞口 <= 30%。
   - 买卖价差 > 0.30% 或 `|markPx - oraclePx| / oraclePx > 2.0%` 拒绝开仓。
   - WS 心跳超时 30s 自动撤单看门狗，支持 `/kill` 紧急全平。

6. **Web 控制台与 Telegram 运维**：
   - 内置响应式 Web 控制台（7 大工作区：策略与实盘控制台、全市场终端、交易员档案、爆仓多空比、资金流向、回测面板、预测市场）。
   - Telegram Bot 支持告警推送与 `/status`、`/pnl`、`/pause`、`/kill`（带安全确认码）指令。

---

## 📁 目录结构

```text
├── SPEC.md                         # 详细技术架构与需求规格说明书
├── pyproject.toml / requirements.txt
├── .env.example                    # 环境与风控阈值配置示例
├── backend/
│   ├── main.py                     # FastAPI 服务入口与生命周期管理
│   ├── core/
│   │   ├── config.py               # Pydantic 配置管理
│   │   ├── rate_limiter.py         # Hyperliquid 权重令牌桶限流器 (1200 wt/min)
│   │   └── models.py               # 统一领域模型 (Order, Signal, Position 等)
│   ├── data/
│   │   ├── db.py                   # SQLAlchemy 异步模型 (SQLite WAL)
│   │   ├── hl_client.py            # Hyperliquid REST + WS 客户端 (含 HIP-3)
│   │   ├── pred_client.py          # Polymarket & Kalshi 采集客户端
│   │   ├── sync_service.py         # 增量历史同步与 WS 交易/巨鲸录入
│   │   └── analytics.py            # 回合重构、资金校准、爆仓归因
│   ├── strategies/
│   │   ├── base.py                 # BaseStrategy 抽象基类
│   │   ├── s1_smart_money.py       # 策略1：聪明钱共识
│   │   ├── s2_liq_reversion.py     # 策略2：爆仓瀑布均值回归
│   │   ├── s3_funding_arb.py       # 策略3：资金费率套利 & HIP-3 基差监控
│   │   └── s4_macro_filter.py      # 策略4：预测市场宏观风控门
│   ├── backtest/
│   │   ├── engine.py               # 历史回测与摩擦压测引擎
│   │   └── paper_broker.py         # 真实 L2 深度模拟盘撮合器
│   ├── risk/
│   │   └── guardian.py             # 独立硬风控守护进程
│   ├── api/
│   │   └── routes.py               # REST 与 WebSocket 接口
│   └── notify/
│       └── telegram_bot.py         # Telegram 告警与运维交互
├── frontend/
│   └── index.html                  # 7 合 1 单页量化控制台
└── tests/                          # 完整 pytest 单元测试套件
```

---

## 🚀 快速启动

### 1. 环境准备与依赖安装
```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux/macOS
source .venv/bin/activate

pip install -r requirements.txt
```

### 2. 配置环境变量
```bash
cp .env.example .env
# 编辑 .env 配置相应字段（Agent Wallet 私钥、Telegram Bot Token 等）
```

### 3. 运行单元测试
```bash
pytest -v
```

### 4. 启动后端与控制台
```bash
uvicorn backend.main:app --host 127.0.0.1 --port 8000
```
启动后在浏览器打开：
- 控制台前端：[http://127.0.0.1:8000](http://127.0.0.1:8000)
- API 交互文档：[http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)

---

## 🔒 安全与风控红线说明
1. **私钥隔离**：系统严禁配置或保存主钱包私钥，实盘仅允许使用 Hyperliquid 授权的 API Agent Wallet（无提现权限）。
2. **熔断不可绕过**：所有订单必须经由 `RiskGuardian.approve()` 校验，策略无法绕过单笔损失上限、杠杆约束或日内回撤熔断。
