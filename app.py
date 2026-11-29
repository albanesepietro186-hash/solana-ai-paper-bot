import os
import time
import sqlite3
import threading
from datetime import datetime, timezone, date

import requests
import pandas as pd
import streamlit as st

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(APP_DIR, "paper_bot.db")
DEX_BASE = "https://api.dexscreener.com"
SCAN_SECONDS = 30

st.set_page_config(page_title="Solana AI Paper Bot", page_icon="🪙", layout="wide")

# This starter project is deliberately PAPER-ONLY. It contains no wallet,
# private-key, signing, or live-swap code.

def db():
    conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db(starting_cash=1000.0):
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS account (
            id INTEGER PRIMARY KEY CHECK(id=1),
            cash REAL NOT NULL,
            starting_cash REAL NOT NULL,
            updated_at TEXT NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS positions (
            token_address TEXT PRIMARY KEY,
            symbol TEXT,
            name TEXT,
            entry_price REAL NOT NULL,
            quantity REAL NOT NULL,
            cost REAL NOT NULL,
            opened_at TEXT NOT NULL,
            last_price REAL NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            time TEXT NOT NULL,
            side TEXT NOT NULL,
            token_address TEXT NOT NULL,
            symbol TEXT,
            price REAL NOT NULL,
            quantity REAL NOT NULL,
            amount REAL NOT NULL,
            pnl REAL,
            reason TEXT
        )""")
        row = con.execute("SELECT * FROM account WHERE id=1").fetchone()
        if row is None:
            con.execute(
                "INSERT INTO account(id,cash,starting_cash,updated_at) VALUES(1,?,?,?)",
                (float(starting_cash), float(starting_cash), now())
            )

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def account():
    with db() as con:
        return con.execute("SELECT * FROM account WHERE id=1").fetchone()

def positions():
    with db() as con:
        return con.execute("SELECT * FROM positions ORDER BY opened_at DESC").fetchall()

def trades(limit=100):
    with db() as con:
        return con.execute("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

def update_cash(delta):
    with db() as con:
        con.execute("UPDATE account SET cash=cash+?, updated_at=? WHERE id=1", (delta, now()))

def set_position_price(address, price):
    with db() as con:
        con.execute("UPDATE positions SET last_price=? WHERE token_address=?", (price, address))

def open_position(token, price, trade_size, fee_pct, slip_pct, reason):
    address = token["address"]
    cost = float(trade_size)
    execution_factor = max(0.0, 1.0 - fee_pct / 100.0 - slip_pct / 100.0)
    quantity = (cost * execution_factor) / price
    stamp = now()
    with db() as con:
        acct = con.execute("SELECT cash FROM account WHERE id=1").fetchone()
        existing = con.execute("SELECT token_address FROM positions WHERE token_address=?", (address,)).fetchone()
        if existing or acct["cash"] < cost:
            return False
        con.execute(
            """INSERT INTO positions(token_address,symbol,name,entry_price,quantity,cost,opened_at,last_price)
               VALUES(?,?,?,?,?,?,?,?)""",
            (address, token["symbol"], token["name"], price, quantity, cost, stamp, price)
        )
        con.execute(
            "INSERT INTO trades(time,side,token_address,symbol,price,quantity,amount,pnl,reason) VALUES(?,?,?,?,?,?,?,?,?)",
            (stamp, "BUY", address, token["symbol"], price, quantity, cost, None, reason)
        )
        con.execute("UPDATE account SET cash=cash-?, updated_at=? WHERE id=1", (cost, stamp))
    return True

def close_position(pos, price, fee_pct, slip_pct, reason):
    execution_factor = max(0.0, 1.0 - fee_pct / 100.0 - slip_pct / 100.0)
    proceeds = float(pos["quantity"]) * price * execution_factor
    pnl = proceeds - float(pos["cost"])
    stamp = now()
    with db() as con:
        current = con.execute("SELECT * FROM positions WHERE token_address=?", (pos["token_address"],)).fetchone()
        if current is None:
            return False
        con.execute(
            "INSERT INTO trades(time,side,token_address,symbol,price,quantity,amount,pnl,reason) VALUES(?,?,?,?,?,?,?,?,?)",
            (stamp, "SELL", pos["token_address"], pos["symbol"], price, pos["quantity"], proceeds, pnl, reason)
        )
        con.execute("DELETE FROM positions WHERE token_address=?", (pos["token_address"],))
        con.execute("UPDATE account SET cash=cash+?, updated_at=? WHERE id=1", (proceeds, stamp))
    return True

def get_json(path):
    try:
        response = requests.get(DEX_BASE + path, timeout=12, headers={"User-Agent": "SolanaPaperBot/1.0"})
        response.raise_for_status()
        return response.json()
    except Exception:
        return None

def discover_tokens():
    found = {}
    for endpoint in ("/token-profiles/latest/v1", "/token-boosts/top/v1"):
        data = get_json(endpoint)
        if isinstance(data, list):
            for item in data:
                if item.get("chainId") == "solana" and item.get("tokenAddress"):
                    found[item["tokenAddress"]] = item
    return list(found.keys())[:60]

def token_snapshot(address):
    data = get_json(f"/token-pairs/v1/solana/{address}")
    if not isinstance(data, list) or not data:
        return None
    pairs = [p for p in data if p.get("chainId") == "solana" and p.get("priceUsd")]
    if not pairs:
        return None
    pairs.sort(key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0), reverse=True)
    p = pairs[0]
    base = p.get("baseToken") or {}
    liquidity = float((p.get("liquidity") or {}).get("usd") or 0)
    volume5 = float((p.get("volume") or {}).get("m5") or 0)
    change5 = float((p.get("priceChange") or {}).get("m5") or 0)
    tx5 = p.get("txns") or {}
    m5 = tx5.get("m5") or {}
    buys = int(m5.get("buys") or 0)
    sells = int(m5.get("sells") or 0)
    price = float(p.get("priceUsd") or 0)
    return {
        "address": address,
        "symbol": base.get("symbol") or "TOKEN",
        "name": base.get("name") or base.get("symbol") or "Unknown token",
        "price": price,
        "liquidity": liquidity,
        "volume5": volume5,
        "change5": change5,
        "buys5": buys,
        "sells5": sells,
        "pair": p.get("url") or "",
    }

def score_token(t, min_liquidity, min_volume):
    if not t or t["price"] <= 0:
        return 0, "No usable price"
    if t["liquidity"] < min_liquidity:
        return 0, "Liquidity below filter"
    if t["volume5"] < min_volume:
        return 0, "5m volume below filter"
    total_tx = t["buys5"] + t["sells5"]
    if total_tx < 4:
        return 0, "Not enough recent transactions"
    buy_ratio = t["buys5"] / max(total_tx, 1)
    # Transparent heuristic score, not an AI prediction.
    score = 35
    score += min(20, t["liquidity"] / max(min_liquidity, 1) * 5)
    score += min(20, t["volume5"] / max(min_volume, 1) * 5)
    score += max(-15, min(15, t["change5"] * 1.5))
    score += (buy_ratio - 0.5) * 20
    score = max(0, min(100, score))
    return score, "Meets configured market filters"

def realized_pnl_today():
    today = datetime.now(timezone.utc).date().isoformat()
    with db() as con:
        rows = con.execute(
            "SELECT COALESCE(SUM(pnl),0) AS pnl FROM trades WHERE side='SELL' AND substr(time,1,10)=?",
            (today,)
        ).fetchone()
    return float(rows["pnl"] or 0)

def run_scan(settings):
    open_positions = positions()
    for pos in open_positions:
        snap = token_snapshot(pos["token_address"])
        if not snap:
            continue
        price = snap["price"]
        set_position_price(pos["token_address"], price)
        change = (price / float(pos["entry_price"]) - 1.0) * 100.0
        if change >= settings["take_profit"]:
            close_position(pos, price, settings["fee_pct"], settings["slippage_pct"], "Take-profit threshold")
        elif change <= -settings["stop_loss"]:
            close_position(pos, price, settings["fee_pct"], settings["slippage_pct"], "Stop-loss threshold")

    if realized_pnl_today() <= -settings["daily_loss_limit"]:
        return "Daily simulated loss limit reached; no new entries."

    current_positions = positions()
    if len(current_positions) >= settings["max_positions"]:
        return f"Position limit reached ({len(current_positions)}/{settings['max_positions']})."

    held = {p["token_address"] for p in current_positions}
    candidates = discover_tokens()
    ranked = []
    for address in candidates:
        if address in held:
            continue
        snap = token_snapshot(address)
        if not snap:
            continue
        score, reason = score_token(snap, settings["min_liquidity"], settings["min_volume"])
        if score >= settings["min_score"]:
            ranked.append((score, snap, reason))
    ranked.sort(key=lambda x: x[0], reverse=True)

    buys = 0
    for score, token, reason in ranked:
        if buys >= settings["max_positions"] - len(positions()):
            break
        acct = account()
        if acct["cash"] < settings["trade_size"]:
            break
        ok = open_position(
            token, token["price"], settings["trade_size"],
            settings["fee_pct"], settings["slippage_pct"],
            f"Rule score {score:.0f}/100; {reason}"
        )
        if ok:
            buys += 1
    return f"Scanned {len(candidates)} token addresses; opened {buys} simulated position(s)."

class BotController:
    def __init__(self):
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.running = False
        self.last_scan = "Not scanned yet"
        self.last_scan_time = "—"

    def start(self, settings):
        with self.lock:
            if self.running and self.thread and self.thread.is_alive():
                return
            self.stop_event.clear()
            self.running = True
            self.thread = threading.Thread(target=self._loop, args=(settings,), daemon=True)
            self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.running = False

    def _loop(self, settings):
        while not self.stop_event.is_set():
            try:
                self.last_scan = run_scan(settings)
                self.last_scan_time = datetime.now().strftime("%H:%M:%S")
            except Exception as exc:
                self.last_scan = f"Scan error: {type(exc).__name__}"
                self.last_scan_time = datetime.now().strftime("%H:%M:%S")
            self.stop_event.wait(SCAN_SECONDS)
        self.running = False

if "controller" not in st.session_state:
    # Controller is process-local; a host restart stops the bot.
    st.session_state.controller = BotController()
controller = st.session_state.controller

st.title("🪙 Solana AI Paper-Trading Bot")
st.caption("Simulation only • No wallet connection • No real transactions")

with st.sidebar:
    st.header("Strategy settings")
    starting_balance = st.number_input("Virtual starting balance ($)", min_value=100.0, max_value=100000.0, value=1000.0, step=100.0)
    trade_size = st.number_input("Simulated trade size ($)", min_value=5.0, max_value=1000.0, value=50.0, step=5.0)
    max_positions = st.slider("Maximum open positions", 1, 10, 2)
    take_profit = st.slider("Take profit (%)", 5, 100, 20)
    stop_loss = st.slider("Stop loss (%)", 3, 50, 10)
    daily_loss_limit = st.number_input("Maximum daily realized loss ($)", min_value=5.0, max_value=1000.0, value=30.0, step=5.0)
    min_liquidity = st.number_input("Minimum liquidity ($)", min_value=1000.0, max_value=1000000.0, value=20000.0, step=1000.0)
    min_volume = st.number_input("Minimum 5-minute volume ($)", min_value=100.0, max_value=1000000.0, value=3000.0, step=100.0)
    min_score = st.slider("Minimum heuristic score", 0, 100, 60)
    fee_pct = st.number_input("Estimated fee per side (%)", min_value=0.0, max_value=5.0, value=0.1, step=0.05)
    slippage_pct = st.number_input("Estimated slippage per side (%)", min_value=0.0, max_value=10.0, value=1.0, step=0.1)
    st.caption("Settings apply when you start the bot. Price data and simulated fills can be inaccurate.")

init_db(starting_balance)
acct = account()
if acct["starting_cash"] != starting_balance and not controller.running and not positions() and not trades():
    with db() as con:
        con.execute("UPDATE account SET cash=?, starting_cash=?, updated_at=? WHERE id=1", (starting_balance, starting_balance, now()))
    acct = account()

settings = {
    "trade_size": float(trade_size),
    "max_positions": int(max_positions),
    "take_profit": float(take_profit),
    "stop_loss": float(stop_loss),
    "daily_loss_limit": float(daily_loss_limit),
    "min_liquidity": float(min_liquidity),
    "min_volume": float(min_volume),
    "min_score": int(min_score),
    "fee_pct": float(fee_pct),
    "slippage_pct": float(slippage_pct),
}

c1, c2, c3 = st.columns(3)
c1.metric("Virtual cash", f"${acct['cash']:,.2f}")
pos_rows = positions()
market_value = sum(float(p["quantity"]) * float(p["last_price"]) for p in pos_rows)
equity = float(acct["cash"]) + market_value
c2.metric("Estimated equity", f"${equity:,.2f}")
c3.metric("Open positions", str(len(pos_rows)))

left, right = st.columns(2)
with left:
    if st.button("▶ RUN BOT", type="primary", use_container_width=True, disabled=controller.running):
        controller.start(settings)
        st.rerun()
with right:
    if st.button("■ STOP BOT", use_container_width=True, disabled=not controller.running):
        controller.stop()
        st.rerun()

status = "RUNNING" if controller.running else "STOPPED"
st.info(f"Bot status: **{status}**  |  Last scan: {controller.last_scan_time} — {controller.last_scan}")
st.caption("The bot scans about every 30 seconds while this hosted process remains alive. Hosting services may sleep or restart.")

st.subheader("Open positions")
if pos_rows:
    data = []
    for p in pos_rows:
        last = float(p["last_price"])
        entry = float(p["entry_price"])
        est_value = float(p["quantity"]) * last
        est_pnl = est_value - float(p["cost"])
        data.append({
            "Token": p["symbol"],
            "Entry price": entry,
            "Latest observed price": last,
            "Estimated value ($)": est_value,
            "Unrealized P/L ($)": est_pnl,
            "Opened (UTC)": p["opened_at"],
        })
    st.dataframe(pd.DataFrame(data), use_container_width=True, hide_index=True)
else:
    st.write("No open simulated positions yet.")

st.subheader("Trade history")
history = trades(100)
if history:
    st.dataframe(pd.DataFrame([dict(r) for r in history]), use_container_width=True, hide_index=True)
else:
    st.write("No simulated trades yet.")

st.subheader("How decisions are made")
st.write(
    "This starter version uses transparent market-data filters and a heuristic score "
    "(liquidity, 5-minute volume, price change and buy/sell transaction balance). "
    "It does **not** call ChatGPT or another AI model yet. An AI API would be a separate "
    "integration and may cost money. Never interpret a score as a prediction or guarantee."
)

st.warning(
    "Paper trading only. This project has no wallet, private-key handling, transaction signing, "
    "or live Jupiter swap execution. Token data can be incomplete, delayed, manipulated, or unavailable."
)

if controller.running:
    time.sleep(1)
    st.rerun()
