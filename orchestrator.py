"""Sentinel: wires MCP gateway + contracts + governance + human approvals into one controlled system."""
import asyncio, os, time, uuid
from dataclasses import asdict, replace
from datetime import date, timedelta
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command
from .graph import build_graph
from .agents import StockPredictorAgent, TradeExecutionAgent
from .audit import AuditLog
from .config import DATA_DIR, DEMO, MCP_REGISTRY, SYMBOLS
from .contracts import CONTRACTS, ContractRuntime, ContractViolation, lifecycle
from .liability import SEVERITIES, STANDARDS, attribution, classify_close, classify_exception, loss_envelope, matrix, rules_in_force
from .gateway import MCPGateway
from .governance import Governance, RiskPolicy
from .store import Store


class Sentinel:
    def __init__(self, data_dir=DATA_DIR, policy=None, registry=MCP_REGISTRY):
        self.data_dir = data_dir
        self.audit = AuditLog(data_dir / "audit.jsonl")
        self.store = Store(data_dir / "state.db")
        kw = {}
        if SYMBOLS:
            kw["allowed_symbols"] = SYMBOLS
        if DEMO:
            kw["allow_synthetic"] = True
        self.policy = policy or RiskPolicy(**kw)
        self._locks = {}
        self.gov = Governance(self.policy, self.store)
        self.gw = MCPGateway(registry, self.audit, self.store)
        self.gw.register_local("broker", {"paper_order": TradeExecutionAgent(self.store).paper_order})
        self.gw.register_local("portfolio", {"get_positions": self._t_positions, "get_status": self._t_status,
                                             "list_pending": self._t_pending})
        from .assistant import Assistant
        self.assistant = Assistant(self)

    async def __aenter__(self):
        await self.gw.start()
        self._cp = AsyncSqliteSaver.from_conn_string(str(self.data_dir / "graph.db"))   # durable pauses
        self.graph = build_graph(self, await self._cp.__aenter__())
        self.audit.append("system_start", "system", {"demo": DEMO, "provider": os.environ.get("MARKET_PROVIDER", "yfinance"),
                                                     "assistant": "claude" if os.environ.get("ANTHROPIC_API_KEY") else "built-in"})
        return self

    async def __aexit__(self, *a):
        await self._cp.__aexit__(*a)
        await self.gw.stop()

    def rt(self, name):
        """A live session of an agent. Honours an admin suspension and an admin re-certification."""
        sus = self.store.get_kv(f"suspend:{name}")
        if sus:
            raise ContractViolation(f"{name}: suspended by {sus['by']} ({sus['reason']})")
        c, ov = CONTRACTS[name], self.store.get_kv(f"cert:{name}")
        if ov:
            c = replace(c, certified_until=ov["until"])
        return ContractRuntime(c)

    # ---------- incidents + liability ----------
    def record_incident(self, category, severity, agent, title, detail="", loss=0.0, ref="", by="system", auto_resolve=None):
        """Open an incident (and write it to the tamper-evident audit chain). Never raises: it must not mask the original failure."""
        try:
            iid = self.store.add_incident(category, severity, agent, title, detail, loss, ref, by)
            self.audit.append("incident", by, {"id": iid, "category": category, "severity": severity, "agent": agent,
                                               "title": title[:200], "loss_usd": round(float(loss or 0), 2), "ref": ref})
            if auto_resolve:
                self.store.resolve_incident(iid, "system", auto_resolve)
            return iid
        except Exception:
            return None

    def resolve_incident(self, iid, by, note):
        inc = self.store.get_incident(iid)
        if not inc:
            raise ValueError("unknown incident")
        if inc["status"] != "OPEN":
            raise ValueError("incident is already resolved")
        self.store.resolve_incident(iid, by, note)
        self.audit.append("incident_resolved", by, {"id": iid, "note": note[:200]})

    def _after_close(self, pos, exit_px, pnl, reason):
        """Every realized loss is attributed: inside the per-trade limit = accepted market risk; beyond it = limit breach."""
        c = classify_close(pnl, self.policy)
        if not c:
            return
        self.record_incident(c[0], c[1], "trade_execution_agent", f"{pos['symbol']} closed at a loss ({reason})",
                             c[2], loss=-pnl, ref=f"position {pos['id']}",
                             auto_resolve="Inside risk limits: accepted market risk (recorded automatically)." if c[0] == "HUMAN_DECISION" else None)

    # ---------- agent contracts: lifecycle ----------
    def _activity(self):
        out, window = {}, self.audit.tail(1000)
        for e in window:
            a = out.setdefault(e["actor"], {"tool_calls": 0, "denied": 0, "errors": 0})
            a["tool_calls"] += e["type"] == "tool_call"
            a["denied"] += e["type"] == "tool_denied"
            a["errors"] += e["type"] == "tool_error"
        return out, (window[0]["ts"] if window else None), len(window)

    def contracts_view(self):
        acts, since, n = self._activity()
        per_trade = self.policy.capital * self.policy.max_loss_per_trade_pct
        incidents = self.store.list_incidents(limit=500)
        rows = []
        for name, c in CONTRACTS.items():
            ov, sus = self.store.get_kv(f"cert:{name}"), self.store.get_kv(f"suspend:{name}")
            lc = lifecycle(c, ov["until"] if ov else None)
            d = c.to_dict()
            d.update(lifecycle=lc, recertified=ov, suspended=sus, status="SUSPENDED" if sus else lc["status"],
                     loss_cap_usd=round(per_trade, 2) if c.authority != "none" else 0.0,
                     activity=acts.get(name, {"tool_calls": 0, "denied": 0, "errors": 0}),
                     open_incidents=sum(1 for i in incidents if i["agent"] == name and i["status"] == "OPEN"))
            rows.append(d)
        return {"agents": rows, "activity_window": {"entries": n, "since": since}}

    def recertify(self, name, until, by, reason):
        if name not in CONTRACTS:
            raise ValueError("unknown agent")
        d = date.fromisoformat(until)
        if not date.today() < d <= date.today() + timedelta(days=366):
            raise ValueError("new expiry must be in the future and at most one year from today")
        self.store.set_kv(f"cert:{name}", {"until": d.isoformat(), "by": by, "reason": reason, "ts": time.time()})
        self.audit.append("contract_recertified", by, {"agent": name, "until": d.isoformat(), "reason": reason})

    def set_suspended(self, name, suspended, by, reason):
        if name not in CONTRACTS:
            raise ValueError("unknown agent")
        if suspended:
            self.store.set_kv(f"suspend:{name}", {"by": by, "reason": reason, "ts": time.time()})
        else:
            self.store.del_kv(f"suspend:{name}")
        self.audit.append("agent_suspended" if suspended else "agent_resumed", by, {"agent": name, "reason": reason})

    def flags(self):
        """Counts shown in the header: anything that needs a person's attention."""
        rows = self.contracts_view()["agents"]
        return {"contracts_expired": sum(r["status"] == "EXPIRED" for r in rows),
                "contracts_expiring": sum(r["status"] == "EXPIRING_SOON" for r in rows),
                "agents_suspended": sum(r["status"] == "SUSPENDED" for r in rows),
                "open_incidents": len(self.store.list_incidents("OPEN", 500))}

    def governance_view(self):
        inc = self.store.list_incidents(limit=500)
        return {"envelope": loss_envelope(self.policy), "matrix": matrix(), "severities": SEVERITIES,
                "standards": [{"name": a, "how": b} for a, b in STANDARDS], "rules": [{"name": a, "text": b} for a, b in rules_in_force(self.policy)],
                "attribution": attribution(inc), "mode": "paper",
                "totals": {"realized_total": round(self.store.total_realized_pnl(), 2), "realized_today": round(self.store.realized_pnl_today(), 2),
                           "daily_budget_remaining": round(self.gov.daily_budget(), 2),
                           "incidents": len(inc), "open": sum(i["status"] == "OPEN" for i in inc),
                           "recorded_loss": round(sum(i["loss_usd"] or 0 for i in inc), 2)}}

    # ---------- MCP + data health (measured, never assumed) ----------
    async def health(self):
        servers = []
        for name, cfg in self.gw.registry.items():
            info = {"server": name, "trusted": bool(cfg.get("trusted")), "pinned_tools": sorted(cfg["pinned_tools"])}
            sess = self.gw.sessions.get(name)
            if not sess:
                info.update(status="NOT_CONNECTED" if cfg.get("trusted") else "BLOCKED_UNTRUSTED", exposed_tools=[])
            else:
                t0 = time.perf_counter()
                try:
                    exposed = {t.name for t in (await asyncio.wait_for(sess.list_tools(), 10)).tools}
                    extra, missing = exposed - set(cfg["pinned_tools"]), set(cfg["pinned_tools"]) - exposed
                    info.update(status="TOOL_DRIFT" if extra else "DEGRADED" if missing else "OK", exposed_tools=sorted(exposed),
                                unpinned=sorted(extra), missing=sorted(missing), ping_ms=round((time.perf_counter() - t0) * 1000))
                except Exception as e:
                    info.update(status="DOWN", exposed_tools=[], error=f"{type(e).__name__}: {e}"[:200])
            servers.append(info)
        stats = {}
        for e in self.audit.tail(1000):
            if e["type"] in ("tool_result", "tool_error"):
                t = stats.setdefault(e["data"].get("tool", "?"), {"tool": e["data"].get("tool", "?"), "ok": 0, "errors": 0, "ms": []})
                if e["type"] == "tool_result":
                    t["ok"] += 1
                else:
                    t["errors"] += 1
                if "ms" in e["data"]:
                    t["ms"].append(e["data"]["ms"])
        tools = [{"tool": t["tool"], "ok": t["ok"], "errors": t["errors"], "avg_ms": round(sum(t["ms"]) / len(t["ms"])) if t["ms"] else None}
                 for t in sorted(stats.values(), key=lambda x: x["tool"])]
        return {"servers": servers, "tool_reliability": tools, "provider": os.environ.get("MARKET_PROVIDER", "yfinance"), "demo": DEMO,
                "kill_switch": self.store.kill_switch().get("engaged", False)}

    async def probe(self, actor):
        """One live round trip through the gateway: fetch a real quote + history, then judge freshness and consistency."""
        sym = self.policy.allowed_symbols[0]
        t0 = time.perf_counter()
        try:
            rt = self.rt("market_insight_agent")
            q = await self.gw.call(rt, "market", "get_quote", {"symbol": sym}, "probe")
            h = await self.gw.call(rt, "market", "get_history", {"symbol": sym, "days": 30}, "probe")
        except Exception as e:
            cls = classify_exception(e)
            if cls:
                self.record_incident(cls[0], cls[1], "market_insight_agent", f"live data check failed for {sym}", str(e), by=actor)
            return {"verdict": "FAILED", "symbol": sym, "error": f"{type(e).__name__}: {e}"[:300]}
        last_bar, last_close = h["dates"][-1], h["closes"][-1]
        age = (date.today() - date.fromisoformat(last_bar)).days
        diff = abs(q["price"] - last_close) / last_close
        verdict = ("SYNTHETIC" if q["source"] == "synthetic" else "STALE" if age > 5 else "MISMATCH" if diff > 0.10 else "FRESH")
        res = {"verdict": verdict, "symbol": sym, "price": q["price"], "quote_as_of": q["as_of"], "last_bar": last_bar, "age_days": age,
               "quote_vs_history_pct": round(diff * 100, 3), "source": q["source"], "round_trip_ms": round((time.perf_counter() - t0) * 1000),
               "note": "Weekends and holidays make a 1-4 day age normal. More than 5 days is treated as stale."}
        self.audit.append("data_probe", actor, {k: res[k] for k in ("verdict", "symbol", "source", "age_days", "round_trip_ms")})
        return res

    # ---------- analysis pipeline (operator) ----------
    @staticmethod
    def _cfg(pid):
        return {"configurable": {"thread_id": pid}}

    async def run(self, symbols, requested_by):
        results = []
        for sym in symbols:
            pid = "P-" + uuid.uuid4().hex[:8]
            self.audit.append("run_start", requested_by, {"pid": pid, "symbol": sym})
            out = await self.graph.ainvoke({"pid": pid, "symbol": sym, "requested_by": requested_by}, self._cfg(pid))
            if out.get("__interrupt__"):
                results.append({"symbol": sym, "status": "PENDING_HUMAN", "proposal_id": pid, "decision": out["decision"],
                                "view": _view(out.get("view"))})
            else:
                results.append({"symbol": sym, "status": out.get("outcome"), "reason": out.get("reason"),
                                "proposal_id": pid if out.get("proposal") else None, "decision": out.get("decision"),
                                "view": _view(out.get("view"))})
        return results

    # ---------- human decisions (approver) ----------
    def _pending(self, pid, approver):
        p = self.store.get_proposal(pid)
        if not p:
            raise ValueError("unknown proposal")
        if p["status"] != "PENDING_HUMAN":
            raise ValueError(f"proposal is {p['status']}")
        if time.time() > p["expires"]:
            self.store.set_status(pid, "EXPIRED")
            self.audit.append("proposal_expired", approver, {"id": pid})
            raise ValueError("proposal expired")
        return p

    async def approve(self, pid, approver, note=""):
        async with self._locks.setdefault(pid, asyncio.Lock()):
            p = self._pending(pid, approver)
            if approver == p["requested_by"]:
                self.audit.append("approval_denied", approver, {"id": pid, "why": "four-eyes violation"})
                raise PermissionError("four-eyes rule: requester cannot approve their own proposal")
            out = await self.graph.ainvoke(Command(resume={"decision": "approve", "approver": approver, "note": note}), self._cfg(pid))
            if out.get("outcome") != "EXECUTED":
                raise ValueError(out.get("reason", "not executed"))
            return out["fill"]

    async def reject(self, pid, approver, note=""):
        async with self._locks.setdefault(pid, asyncio.Lock()):
            self._pending(pid, approver)
            await self.graph.ainvoke(Command(resume={"decision": "reject", "approver": approver, "note": note}), self._cfg(pid))

    # ---------- protection loop ----------
    async def monitor(self, actor="system"):
        """Enforce stops / take-profits and trip the circuit breaker when the daily loss limit is hit."""
        events = []
        if self.store.kill_switch().get("engaged"):
            return [{"monitor": "skipped", "why": "kill switch engaged"}]
        for pos in self.store.open_positions():
            q = await self.gw.call(self.rt("market_data_agent"), "market", "get_quote", {"symbol": pos["symbol"]}, "monitor")
            px = q["price"]
            if px <= pos["stop"] or px >= pos["tp"]:
                pnl = self.store.close_position(pos["id"], px)
                events.append({"symbol": pos["symbol"], "exit": px, "pnl": pnl, "reason": "stop" if px <= pos["stop"] else "take_profit"})
                self.audit.append("position_closed", actor, events[-1])
                self._after_close(pos, px, pnl, events[-1]["reason"])
        breaker = self._breaker()
        if breaker:
            events.append(breaker)
        return events

    def _breaker(self):
        limit = self.policy.capital * self.policy.daily_loss_limit_pct
        if -self.store.realized_pnl_today() >= limit and not self.store.kill_switch().get("engaged"):
            self.trip_kill_switch("circuit-breaker", f"daily loss limit ${limit:,.0f} reached")
            self.record_incident("LOSS_LIMIT", "SEV1", "risk_assessment_agent", "Daily loss limit reached: circuit breaker tripped",
                                 f"Realized loss today ${-self.store.realized_pnl_today():,.2f} reached the limit ${limit:,.2f}. Kill switch engaged automatically.",
                                 loss=-self.store.realized_pnl_today(), by="circuit-breaker")
            return {"circuit_breaker": "TRIPPED"}
        return None

    # ---------- read-only views (dashboard + assistant) ----------
    async def insight(self, sym):
        try:
            rt = self.rt("market_insight_agent")
            h = await self.gw.call(rt, "market", "get_history", {"symbol": sym, "days": 120}, "insight")
            q = await self.gw.call(rt, "market", "get_quote", {"symbol": sym}, "insight")
            c = h["closes"]
            view = None
            try:
                v = StockPredictorAgent().run(self.rt("stock_predictor_agent"), {"closes": c})
                view = {"direction": v["direction"], "signal": v["signal"], "confidence": v["confidence"], "rationale": v["rationale"]}
            except ContractViolation as e:
                view = {"direction": "N/A", "signal": 0, "confidence": 0, "rationale": str(e)}
            return {"symbol": sym, "price": q["price"], "as_of": q["as_of"], "source": q["source"],
                    "change_1d": round(c[-1] / c[-2] - 1, 4), "change_20d": round(c[-1] / c[-21] - 1, 4),
                    "view": view, "spark": c[-60:], "tradable": sym in self.policy.allowed_symbols}
        except Exception as e:
            return {"symbol": sym, "error": f"{type(e).__name__}: {e}"[:200]}

    async def insights(self, symbols):
        return await asyncio.gather(*[self.insight(s) for s in symbols])

    async def portfolio(self):
        rows, unreal, note = [], 0.0, None
        for p in self.store.open_positions():
            px = pnl = pct = None
            try:
                q = await self.gw.call(self.rt("market_insight_agent"), "market", "get_quote", {"symbol": p["symbol"]}, "portfolio")
                px = q["price"]
                pnl = round((px - p["entry"]) * p["qty"], 2)
                pct = round(px / p["entry"] - 1, 4)
                unreal += pnl
            except Exception as e:
                note = f"live prices unavailable: {e}"
            rows.append({"id": p["id"], "symbol": p["symbol"], "qty": p["qty"], "entry": p["entry"], "stop": p["stop"], "tp": p["tp"],
                         "opened": p["opened"], "price": px, "pnl": pnl, "pnl_pct": pct})
        invested = sum(r["qty"] * r["entry"] for r in rows)
        cap, realized = self.policy.capital, self.store.total_realized_pnl()
        return {"capital": cap, "invested": round(invested, 2), "cash": round(cap + realized - invested, 2),
                "realized_total": round(realized, 2), "realized_today": round(self.store.realized_pnl_today(), 2),
                "unrealized": round(unreal, 2), "equity": round(cap + realized + unreal, 2), "note": note,
                "positions": rows, "closed": self.store.closed_positions(10)}

    async def close_position(self, pos_id, actor):
        async with self._locks.setdefault(f"pos{pos_id}", asyncio.Lock()):
            pos = self.store.get_position(pos_id)
            if not pos or pos["closed"] is not None:
                raise ValueError("position not found or already closed")
            q = await self.gw.call(self.rt("market_insight_agent"), "market", "get_quote", {"symbol": pos["symbol"]}, "close")
            pnl = self.store.close_position(pos_id, q["price"])
            ev = {"symbol": pos["symbol"], "exit": q["price"], "pnl": pnl, "reason": "manual close"}
            self.audit.append("position_closed", actor, ev)
            self._after_close(pos, q["price"], pnl, "manual close")
            self._breaker()
            return ev

    async def chat(self, user, message, history):
        return await self.assistant.ask(user, message, history)

    def _t_positions(self):
        return {"positions": [{"symbol": p["symbol"], "qty": p["qty"], "entry": p["entry"], "stop": p["stop"], "take_profit": p["tp"]}
                              for p in self.store.open_positions()],
                "realized_pnl_today": self.store.realized_pnl_today()}

    def _t_status(self):
        return {"kill_switch": self.store.kill_switch(), "daily_budget_remaining": round(self.gov.daily_budget(), 2),
                "realized_pnl_today": self.store.realized_pnl_today(), "open_positions": len(self.store.open_positions()),
                "max_open_positions": self.policy.max_open_positions, "mode": "paper", "demo_data": DEMO,
                "approved_symbols": list(self.policy.allowed_symbols)}

    def _t_pending(self):
        return {"pending": [{"id": p["id"], "symbol": p["payload"]["symbol"], "qty": p["payload"]["quantity"],
                             "price": p["payload"]["price"], "requested_by": p["requested_by"]}
                            for p in self.store.list_proposals("PENDING_HUMAN")]}

    def trip_kill_switch(self, by, reason):
        self.store.set_kill_switch(True, by, reason)
        self.audit.append("kill_switch_engaged", by, {"reason": reason})

    def release_kill_switch(self, by, reason):
        self.store.set_kill_switch(False, by, reason)
        self.audit.append("kill_switch_released", by, {"reason": reason})


def _view(v):
    return {"direction": v["direction"], "signal": v["signal"], "confidence": v["confidence"]} if v else None
