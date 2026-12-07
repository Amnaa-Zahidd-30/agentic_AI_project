# Sentinel — a governed AI financial assistant on MCP (paper trading)

Sentinel is a multi-agent financial assistant. AI agents fetch market data through MCP tools, analyse stocks, answer questions in chat and
propose paper trades. Every tool call passes one checked gateway, nothing trades without a second human approving, and every action is written to a tamper-evident audit log.

## Features
- **Assistant (chat):** ask about a stock, your portfolio, pending trades or system safety. Uses Claude with MCP tool use when `ANTHROPIC_API_KEY` is set, otherwise a built-in router over the same tools. Read-only: its contract has no order tool.
- **Market watch:** live price, 60-day chart and a statistical BUY/SELL/HOLD view per stock.
- **Trading pipeline:** market data → prediction → chart vision → risk assessment → **human approval** → paper order with stop-loss and take-profit.
- **Portfolio:** account value, cash, live P&L per position, manual close, closed-trade history.
- **Governance:** per-trade and daily loss limits, no shorting, no leverage, approved stock list, no duplicate positions, four-eyes approval, kill switch, automatic circuit breaker and stop-loss monitor.
- **Agent contracts (Agents tab):** every agent shows its owner, version, purpose, the date its approval ends with days left (active / expiring within 30 days / expired), session lifetime, tool and cost budgets, quality gates, allowed tools and data, known failure modes, money authority and who is told when it breaks its contract. An admin can **re-certify** (max one year ahead) or **suspend** any agent; both are audited. Expired or suspended agents are blocked on every tool call.
- **Safety & liability tab:** the maximum loss per trade, per day and if every stop failed (computed from the live policy); a responsibility matrix (what fails, who is responsible, which role is accountable, who bears the loss, first response); an **incident register** with severity levels, auto-recorded failures and losses, manual reporting and resolution notes; loss totals per responsible party; the rules in force; the industry practices the design follows.
- **Data health tab:** MCP server status measured live (connected, tool drift, down), per-tool success/failure counts and timings from the audit log, and a **live data check** that fetches a quote and history through the gateway and reports FRESH / STALE / MISMATCH / SYNTHETIC / FAILED.
- **Audit:** hash-chained log of logins, assistant questions, tool calls and denials, approvals, closes. One-click chain verification.

## Run it on Windows (one click)
1. Install Python 3.10+ from python.org (tick "Add python.exe to PATH").
2. Extract the zip, then double-click **`start_demo.bat`** (simulated prices, full flow any day) or **`start.bat`** (real Yahoo Finance data).
3. The first run installs everything, creates `.env` with a random secret and asks you to choose one password (12+ characters) for the three accounts. The browser opens at http://127.0.0.1:8443.

Accounts (all use the password you chose): `trader_ops` (operator), `risk_officer` (approver), `platform_admin` (admin).

Manual equivalent:
```bat
python -m venv venv && venv\Scripts\activate && pip install -r requirements.txt
python -m sentinel.cli setup
python -m sentinel.cli serve --demo --open      REM omit --demo for real data
```

## Try this (2 minutes, demo mode)
1. Sign in as `trader_ops`. Ask the Assistant "How is NVDA doing?", look at Market, then Trade → Run agents.
2. Sign out, sign in as `risk_officer`, Trade → review the card → Approve. Portfolio now shows the position with live P&L.
3. Click Close to sell it. Audit shows every step; "Verify chain" proves nothing was altered.
4. As `platform_admin`, engage the kill switch and ask the Assistant something: everything halts and the attempt is audited.

## Demo vs real data
- **Real mode** (`start.bat`): prices from Yahoo Finance via `yfinance` (unofficial). The AI often says HOLD or SELL, so there may be no trade to approve. That is correct behaviour.
- **Demo mode** (`start_demo.bat` or `SENTINEL_DEMO=1`, stored separately in `data_demo` so it never mixes with real data): simulated prices with a bullish drift so trades are proposed. The dashboard shows a DEMO DATA label and the audit log records the mode. Governance still blocks synthetic data unless demo mode is on.

## Layered architecture
```
L1  Interface        Tabbed web app (GET /) + REST control plane (FastAPI, localhost)
L2  Identity/Access  PBKDF2 login, expiring signed tokens, RBAC (viewer/operator/approver/admin), lockout, rate limit
L3  Orchestration    LangGraph: market_data -> stock_prediction -> chart_vision -> risk_assessment -> [HUMAN INTERRUPT] -> trade_execution (SQLite checkpoints)
L4  Agents           MarketData, StockPredictor, ChartVision (multimodal), RiskAssessment, TradeExecution, MarketInsight, Assistant
L5  Contracts+Ethics Agent contracts (allowed tools, TTL, budgets, hallucination ceiling, expiry, owner, authority) + governance rules (E1-E8, loss limits) + liability (loss envelope, responsibility matrix, incident register)
L6  MCP Gateway      Contract + kill-switch check + audit on EVERY tool call; pinned tool lists; untrusted servers blocked
L7  Tool servers     MCP market-data server (yfinance or simulated); local portfolio/broker tools; marketplace servers via `cli inspect`
L8  Evidence         Hash-chained audit log (fsync'd), SQLite state, durable graph checkpoints
```

## Roles
| Role | Can |
|---|---|
| viewer | read everything, use the Assistant |
| operator | + run the AI analysis |
| approver | + approve/reject trades (not their own request), close positions |
| admin | all of the above + kill switch |

## Configuration (`.env`)
- `ANTHROPIC_API_KEY` enables Claude for the Assistant and the Vision Agent (optional). `SENTINEL_CHAT_MODEL` overrides the model.
- `SENTINEL_SYMBOLS=AAPL,MSFT,KO,...` widens the approved trading universe (default: 6 mega-caps).
- `SENTINEL_MONITOR_SECONDS=300` automatic stop-loss/take-profit/circuit-breaker check (0 = off).
- `SENTINEL_DEMO=1` simulated prices (same as `--demo`).

## API (all need a signed token)
`POST /auth/login` · `GET /status /policy /insights /portfolio /proposals /positions /audit /audit/verify` · `POST /runs /chat /proposals/{id}/approve|reject /positions/{id}/close /kill-switch /monitor`

New: `GET /contracts /governance /incidents /health` · `POST /incidents` (any role) · `POST /incidents/{id}/resolve` (approver/admin) · `POST /contracts/{agent}/recertify|suspend` (admin) · `POST /health/probe`

## Tests
`pytest tests` runs 38 tests across three files: contract lifecycle, suspension and re-certification, loss envelope, loss attribution, incident register, MCP health and data probe, plus governance rules, contract enforcement, audit chain, four-eyes, double-approve race, kill switch, circuit breaker, portfolio and close, assistant (built-in and a stubbed Claude tool loop), and tool-error auditing. `python demo.py` is an offline walkthrough of the governance features.

## Onboard an MCP marketplace server
`python -m sentinel.cli inspect <command> <args...>` lists its tools. Review them, then add to `MCP_REGISTRY` with `trusted=True` and `pinned_tools`. Any tool outside the pinned list makes the gateway refuse the server.

## Before real use: things only your organisation can fill in
- Contract owners, escalation contacts, `issued_on` dates and the approval date (`_CERT` in `contracts.py`, currently 2027-03-31) are defaults. Replace them with real names and dates and bump the contract version when a contract changes.
- The responsibility matrix names generic roles. Who legally bears a real loss depends on your contracts, jurisdiction and regulator: have legal and compliance review it. The "industry practice" list is a design mapping, not a compliance certificate.
- Severity response targets are policy targets chosen here, not measured service levels.

## Honest limits
- Paper trading only. The predictor is a transparent statistical baseline, not a profitable model. Nothing here is financial advice.
- yfinance is unofficial; history and quote share one source, so the cross-check is weak. Production would use a licensed provider as a second MCP server.
- The Claude-powered Assistant was tested with a stubbed model, not a live API key. The built-in assistant is fully tested.
- Hash chaining detects edits but not deletion of the newest entries. Tokens cannot be revoked before they expire. TLS and OIDC are deployment work.
