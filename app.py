
import streamlit as st
import requests
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
import pandas as pd

# ============================================================
# SOLANA MEMECOIN PAPER-TRADING BOT
# Paper trading only. No wallet, keys, or real transactions.
# ============================================================

st.set_page_config(page_title="Solana Paper Bot", page_icon="📈", layout="wide")

DB_FILE = "paper_bot.db"
DEX = "https://api.dexscreener.com"
DB_LOCK = threading.Lock()

DEFAULT_SETTINGS = {
    "starting_balance": 1000.0,
    "trade_size": 25.0,
    "max_positions": 5,
    "take_profit": 20.0,
    "stop_loss": 10.0,
    "max_daily_loss": 30.0,
    "cooldown_hours": 24,
    "min_liquidity": 50000.0,
    "min_volume": 10000.0,
    "min_transactions": 10,
    "min_buy_ratio": 55,
    "min_score": 70,
    "max_pump": 15.0,
    "max_drop": -10.0,
    "scan_seconds": 30,
    "fee_percent": 0.1,
    "slippage_percent": 1.0,
}


# ---------------- DATABASE ----------------

def db():
    return sqlite3.connect(DB_FILE, timeout=20, check_same_thread=False)


def init_db():
    with DB_LOCK:
        con = db()
        cur = con.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS account (
                id INTEGER PRIMARY KEY,
                cash REAL NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS positions (
                address TEXT PRIMARY KEY,
                symbol TEXT,
                entry_price REAL,
                quantity REAL,
                invested REAL,
                opened_at TEXT,
                current_price REAL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT,
                action TEXT,
                symbol TEXT,
                address TEXT,
                price REAL,
                amount REAL,
                pnl REAL,
                reason TEXT
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS cooldowns (
                address TEXT PRIMARY KEY,
                sold_at TEXT
            )
        """)

        cur.execute(
            "INSERT OR IGNORE INTO account (id, cash) VALUES (1, ?)",
            (DEFAULT_SETTINGS["starting_balance"],)
        )

        con.commit()
        con.close()


def get_cash():
    with DB_LOCK:
        con = db()
        row = con.execute("SELECT cash FROM account WHERE id=1").fetchone()
        con.close()
    return float(row[0]) if row else 0.0


def update_cash(amount):
    with DB_LOCK:
        con = db()
        con.execute(
            "UPDATE account SET cash = cash + ? WHERE id=1",
            (amount,)
        )
        con.commit()
        con.close()


def get_positions():
    with DB_LOCK:
        con = db()
        rows = con.execute("""
            SELECT address, symbol, entry_price, quantity,
                   invested, opened_at, current_price
            FROM positions
        """).fetchall()
        con.close()

    return [
        {
            "address": r[0],
            "symbol": r[1],
            "entry_price": r[2],
            "quantity": r[3],
            "invested": r[4],
            "opened_at": r[5],
            "current_price": r[6],
        }
        for r in rows
    ]


def get_trades():
    with DB_LOCK:
        con = db()
        rows = con.execute("""
            SELECT timestamp, action, symbol, price, amount, pnl, reason
            FROM trades ORDER BY id DESC LIMIT 100
        """).fetchall()
        con.close()

    return rows


def record_trade(action, token, price, amount, pnl=0, reason=""):
    with DB_LOCK:
        con = db()
        con.execute("""
            INSERT INTO trades
            (timestamp, action, symbol, address, price, amount, pnl, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            datetime.now(timezone.utc).isoformat(),
            action,
            token.get("symbol", "UNKNOWN"),
            token.get("address", ""),
            price,
            amount,
            pnl,
            reason
        ))
        con.commit()
        con.close()


def reset_account(balance):
    with DB_LOCK:
        con = db()
        con.execute("UPDATE account SET cash=? WHERE id=1", (balance,))
        con.execute("DELETE FROM positions")
        con.execute("DELETE FROM trades")
        con.execute("DELETE FROM cooldowns")
        con.commit()
        con.close()


# ---------------- MARKET DATA ----------------

def get_candidates():
    addresses = set()

    endpoints = [
        f"{DEX}/token-profiles/latest/v1",
        f"{DEX}/token-boosts/top/v1",
    ]

    for endpoint in endpoints:
        try:
            response = requests.get(endpoint, timeout=12)
            response.raise_for_status()

            data = response.json()

            if isinstance(data, list):
                for item in data:
                    if item.get("chainId") == "solana":
                        address = item.get("tokenAddress")
                        if address:
                            addresses.add(address)

        except Exception:
            continue

    candidates = []

    for address in list(addresses)[:35]:
        try:
            response = requests.get(
                f"{DEX}/token-pairs/v1/solana/{address}",
                timeout=12
            )
            response.raise_for_status()
            pairs = response.json()

            if not isinstance(pairs, list) or not pairs:
                continue

            pair = max(
                pairs,
                key=lambda p: float(
                    (p.get("liquidity") or {}).get("usd") or 0
                )
            )

            liquidity = float(
                (pair.get("liquidity") or {}).get("usd") or 0
            )
            volume = float(
                (pair.get("volume") or {}).get("m5") or 0
            )
            price = float(pair.get("priceUsd") or 0)

            txns = (pair.get("txns") or {}).get("m5") or {}
            buys = int((txns.get("buys") or 0))
            sells = int((txns.get("sells") or 0))
            total = buys + sells

            change = float(
                (pair.get("priceChange") or {}).get("m5") or 0
            )

            buy_ratio = (buys / total * 100) if total else 0

            if price <= 0:
                continue

            candidates.append({
                "address": address,
                "symbol": (
                    pair.get("baseToken") or {}
                ).get("symbol", "UNKNOWN"),
                "price": price,
                "liquidity": liquidity,
                "volume": volume,
                "transactions": total,
                "buy_ratio": buy_ratio,
                "change": change,
            })

        except Exception:
            continue

    return candidates


# ---------------- SCORING AND FILTERS ----------------

def score_token(token):
    score = 0

    if token["liquidity"] >= 100000:
        score += 25
    elif token["liquidity"] >= 50000:
        score += 18

    if token["volume"] >= 25000:
        score += 25
    elif token["volume"] >= 10000:
        score += 18

    if token["transactions"] >= 30:
        score += 20
    elif token["transactions"] >= 10:
        score += 12

    if token["buy_ratio"] >= 65:
        score += 20
    elif token["buy_ratio"] >= 55:
        score += 12

    if 0 <= token["change"] <= 10:
        score += 10

    return score


def token_passes(token, settings):
    if token["liquidity"] < settings["min_liquidity"]:
        return False

    if token["volume"] < settings["min_volume"]:
        return False

    if token["transactions"] < settings["min_transactions"]:
        return False

    if token["buy_ratio"] < settings["min_buy_ratio"]:
        return False

    if token["change"] > settings["max_pump"]:
        return False

    if token["change"] < settings["max_drop"]:
        return False

    return score_token(token) >= settings["min_score"]


# ---------------- COOLDOWN ----------------

def is_on_cooldown(address, hours):
    with DB_LOCK:
        con = db()
        row = con.execute(
            "SELECT sold_at FROM cooldowns WHERE address=?",
            (address,)
        ).fetchone()
        con.close()

    if not row:
        return False

    try:
        sold_at = datetime.fromisoformat(row[0])
        if sold_at.tzinfo is None:
            sold_at = sold_at.replace(tzinfo=timezone.utc)

        return datetime.now(timezone.utc) - sold_at < timedelta(hours=hours)

    except Exception:
        return False


def set_cooldown(address):
    with DB_LOCK:
        con = db()
        con.execute("""
            INSERT OR REPLACE INTO cooldowns (address, sold_at)
            VALUES (?, ?)
        """, (address, datetime.now(timezone.utc).isoformat()))
        con.commit()
        con.close()


# ---------------- PAPER TRADING ----------------

def paper_buy(token, settings):
    cash = get_cash()

    # Always read the CURRENT trade amount and position limit.
    amount = float(settings["trade_size"])

    positions = get_positions()

    if len(positions) >= int(settings["max_positions"]):
        return

    if cash < amount:
        return

    if any(p["address"] == token["address"] for p in positions):
        return

    if is_on_cooldown(token["address"], settings["cooldown_hours"]):
        return

    fee = amount * settings["fee_percent"] / 100
    slippage = amount * settings["slippage_percent"] / 100
    total_cost = amount + fee + slippage

    if cash < total_cost:
        return

    quantity = amount / token["price"]

    update_cash(-total_cost)

    with DB_LOCK:
        con = db()
        con.execute("""
            INSERT OR REPLACE INTO positions
            (address, symbol, entry_price, quantity, invested,
             opened_at, current_price)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            token["address"],
            token["symbol"],
            token["price"],
            quantity,
            total_cost,
            datetime.now(timezone.utc).isoformat(),
            token["price"]
        ))
        con.commit()
        con.close()

    record_trade(
        "BUY",
        token,
        token["price"],
        total_cost,
        0,
        "Paper entry"
    )


def paper_sell(position, current_price, settings, reason):
    gross = position["quantity"] * current_price

    fee = gross * settings["fee_percent"] / 100
    slippage = gross * settings["slippage_percent"] / 100
    proceeds = gross - fee - slippage

    pnl = proceeds - position["invested"]

    update_cash(proceeds)

    token = {
        "address": position["address"],
        "symbol": position["symbol"]
    }

    with DB_LOCK:
        con = db()
        con.execute(
            "DELETE FROM positions WHERE address=?",
            (position["address"],)
        )
        con.commit()
        con.close()

    set_cooldown(position["address"])

    record_trade(
        "SELL",
        token,
        current_price,
        proceeds,
        pnl,
        reason
    )


def update_positions(settings):
    positions = get_positions()

    for position in positions:
        try:
            response = requests.get(
                f"{DEX}/token-pairs/v1/solana/{position['address']}",
                timeout=10
            )
            response.raise_for_status()
            pairs = response.json()

            if not pairs:
                continue

            pair = max(
                pairs,
                key=lambda p: float(
                    (p.get("liquidity") or {}).get("usd") or 0
                )
            )

            current_price = float(pair.get("priceUsd") or 0)

            if current_price <= 0:
                continue

            with DB_LOCK:
                con = db()
                con.execute("""
                    UPDATE positions SET current_price=?
                    WHERE address=?
                """, (current_price, position["address"]))
                con.commit()
                con.close()

            entry = position["entry_price"]
            change = ((current_price - entry) / entry) * 100

            if change >= settings["take_profit"]:
                paper_sell(
                    position, current_price, settings,
                    "Take profit"
                )

            elif change <= -settings["stop_loss"]:
                paper_sell(
                    position, current_price, settings,
                    "Stop loss"
                )

        except Exception:
            continue


def daily_loss_reached(settings):
    today = datetime.now(timezone.utc).date().isoformat()

    with DB_LOCK:
        con = db()
        rows = con.execute("""
            SELECT pnl FROM trades
            WHERE action='SELL' AND timestamp LIKE ?
        """, (today + "%",)).fetchall()
        con.close()

    realized_today = sum(float(row[0] or 0) for row in rows)

    unrealized = 0
    for position in get_positions():
        current = position["current_price"] or position["entry_price"]
        market_value = position["quantity"] * current
        unrealized += market_value - position["invested"]

    # Conservative guard: today's realized P/L plus all open P/L.
    combined_pnl = realized_today + unrealized

    return combined_pnl <= -abs(settings["max_daily_loss"])


def run_one_cycle(settings):
    update_positions(settings)

    if daily_loss_reached(settings):
        return "Daily loss limit reached. New entries paused."

    positions = get_positions()

    if len(positions) >= int(settings["max_positions"]):
        return "Maximum open positions reached."

    candidates = get_candidates()

    for token in candidates:
        # Re-read settings before each entry.
        if not token_passes(token, settings):
            continue

        if len(get_positions()) >= int(settings["max_positions"]):
            break

        paper_buy(token, settings)

    return f"Scan complete. Found {len(candidates)} candidate tokens."


# ---------------- BOT CONTROLLER ----------------

class BotController:
    def __init__(self):
        self.running = False
        self.settings = DEFAULT_SETTINGS.copy()
        self.lock = threading.Lock()
        self.thread = None
        self.last_status = "Stopped"
        self.last_scan = "Not started"

    def update_settings(self, new_settings):
        with self.lock:
            self.settings = new_settings.copy()

    def get_settings(self):
        with self.lock:
            return self.settings.copy()

    def start(self, settings):
        self.update_settings(settings)

        if self.running:
            return

        self.running = True
        self.last_status = "Running"

        self.thread = threading.Thread(
            target=self.loop,
            daemon=True
        )
        self.thread.start()

    def stop(self):
        self.running = False
        self.last_status = "Stopped"

    def loop(self):
        while self.running:
            settings = self.get_settings()

            try:
                self.last_scan = run_one_cycle(settings)
            except Exception as error:
                self.last_scan = f"Scan error: {error}"

            wait_time = max(10, int(settings["scan_seconds"]))

            for _ in range(wait_time):
                if not self.running:
                    break
                time.sleep(1)

        self.last_status = "Stopped"


# ---------------- INITIALIZATION ----------------

init_db()

if "controller" not in st.session_state:
    st.session_state.controller = BotController()

controller = st.session_state.controller


# ---------------- SIDEBAR SETTINGS ----------------

st.sidebar.title("⚙️ Bot Settings")

st.sidebar.caption("Changes are applied when you press Apply Settings or RUN BOT.")

starting_balance = st.sidebar.number_input(
    "Starting virtual balance ($)",
    min_value=10.0,
    max_value=100000.0,
    value=1000.0,
    step=50.0,
    key="starting_balance"
)

trade_size = st.sidebar.number_input(
    "Trade amount ($)",
    min_value=1.0,
    max_value=10000.0,
    value=25.0,
    step=5.0,
    key="trade_size"
)

max_positions = st.sidebar.number_input(
    "Maximum open positions",
    min_value=1,
    max_value=30,
    value=5,
    step=1,
    key="max_positions"
)

take_profit = st.sidebar.number_input(
    "Take profit (%)",
    min_value=1.0,
    max_value=500.0,
    value=20.0,
    step=1.0,
    key="take_profit"
)

stop_loss = st.sidebar.number_input(
    "Stop loss (%)",
    min_value=1.0,
    max_value=90.0,
    value=10.0,
    step=1.0,
    key="stop_loss"
)

max_daily_loss = st.sidebar.number_input(
    "Maximum daily loss ($)",
    min_value=1.0,
    max_value=10000.0,
    value=30.0,
    step=5.0,
    key="max_daily_loss"
)

cooldown_hours = st.sidebar.number_input(
    "Token cooldown (hours)",
    min_value=1,
    max_value=168,
    value=24,
    step=1,
    key="cooldown_hours"
)

st.sidebar.divider()
st.sidebar.subheader("Token Filters")

min_liquidity = st.sidebar.number_input(
    "Minimum liquidity ($)",
    min_value=0.0,
    value=50000.0,
    step=5000.0,
    key="min_liquidity"
)

min_volume = st.sidebar.number_input(
    "Minimum 5m volume ($)",
    min_value=0.0,
    value=10000.0,
    step=1000.0,
    key="min_volume"
)

min_transactions = st.sidebar.number_input(
    "Minimum 5m transactions",
    min_value=0,
    value=10,
    step=1,
    key="min_transactions"
)

min_buy_ratio = st.sidebar.slider(
    "Minimum buy ratio (%)",
    min_value=0,
    max_value=100,
    value=55,
    key="min_buy_ratio"
)

min_score = st.sidebar.slider(
    "Minimum token score",
    min_value=0,
    max_value=100,
    value=70,
    key="min_score"
)

scan_seconds = st.sidebar.number_input(
    "Scan interval (seconds)",
    min_value=10,
    max_value=300,
    value=30,
    step=5,
    key="scan_seconds"
)

settings = {
    "starting_balance": float(starting_balance),
    "trade_size": float(trade_size),
    "max_positions": int(max_positions),
    "take_profit": float(take_profit),
    "stop_loss": float(stop_loss),
    "max_daily_loss": float(max_daily_loss),
    "cooldown_hours": int(cooldown_hours),
    "min_liquidity": float(min_liquidity),
    "min_volume": float(min_volume),
    "min_transactions": int(min_transactions),
    "min_buy_ratio": int(min_buy_ratio),
    "min_score": int(min_score),
    "max_pump": 15.0,
    "max_drop": -10.0,
    "scan_seconds": int(scan_seconds),
    "fee_percent": 0.1,
    "slippage_percent": 1.0,
}


# ---------------- DASHBOARD ----------------

st.title("🚀 Solana Memecoin Paper-Trading Bot")
st.caption("Simulation only — no real funds or wallet transactions.")

col1, col2, col3 = st.columns(3)

with col1:
    st.metric("Virtual Cash", f"${get_cash():,.2f}")

positions = get_positions()

market_value = sum(
    p["quantity"] * (p["current_price"] or p["entry_price"])
    for p in positions
)

equity = get_cash() + market_value

with col2:
    st.metric("Estimated Equity", f"${equity:,.2f}")

with col3:
    st.metric("Open Positions", len(positions))


st.subheader("Bot Controls")

left, middle, right = st.columns(3)

with left:
    if st.button("▶ RUN BOT", type="primary", use_container_width=True):
        controller.start(settings)
        st.rerun()

with middle:
    if st.button("⏹ STOP BOT", use_container_width=True):
        controller.stop()
        st.rerun()

with right:
    if st.button("Apply Settings", use_container_width=True):
        controller.update_settings(settings)
        st.success("Settings applied to the bot.")
        st.rerun()

st.write("**Bot status:**", controller.last_status)
st.write("**Last scan:**", controller.last_scan)

st.divider()

st.subheader("Active Settings")

active = controller.get_settings()

settings_display = {
    "Trade amount": f"${active['trade_size']:.2f}",
    "Maximum positions": active["max_positions"],
    "Take profit": f"{active['take_profit']}%",
    "Stop loss": f"{active['stop_loss']}%",
    "Daily loss limit": f"${active['max_daily_loss']:.2f}",
    "Cooldown": f"{active['cooldown_hours']} hours",
    "Minimum liquidity": f"${active['min_liquidity']:,.0f}",
    "Minimum 5m volume": f"${active['min_volume']:,.0f}",
    "Minimum score": active["min_score"],
}

st.json(settings_display)

st.divider()

st.subheader("Open Positions")

if positions:
    position_rows = []

    for p in positions:
        current = p["current_price"] or p["entry_price"]
        market = p["quantity"] * current
        pnl = market - p["invested"]

        position_rows.append({
            "Token": p["symbol"],
            "Entry Price": p["entry_price"],
            "Current Price": current,
            "Invested": p["invested"],
            "Market Value": market,
            "Unrealized P/L": pnl,
        })

    st.dataframe(
        pd.DataFrame(position_rows),
        use_container_width=True,
        hide_index=True
    )
else:
    st.info("No open paper positions.")

st.divider()

st.subheader("Trade History")

trades = get_trades()

if trades:
    trade_rows = []

    for t in trades:
        trade_rows.append({
            "Time": t[0],
            "Action": t[1],
            "Token": t[2],
            "Price": t[3],
            "Amount": t[4],
            "P/L": t[5],
            "Reason": t[6],
        })

    st.dataframe(
        pd.DataFrame(trade_rows),
        use_container_width=True,
        hide_index=True
    )
else:
    st.info("No trades yet.")

st.divider()

st.subheader("Paper Account Reset")

st.warning(
    "Resetting deletes the current paper positions, trade history, "
    "and cooldowns. This cannot be undone."
)

if st.button("Reset Paper Account"):
    controller.stop()
    reset_account(float(starting_balance))
    st.success("Paper account reset.")
    st.rerun()

st.caption(
    "Market data is supplied by DexScreener. This bot uses simple "
    "rule-based filters, not an AI prediction model. Paper results "
    "do not demonstrate that a strategy will be profitable."
)
