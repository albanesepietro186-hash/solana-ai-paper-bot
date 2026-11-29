
import streamlit as st
import sqlite3
import requests
import threading
import time
import pandas as pd
from datetime import datetime, timezone, timedelta

# PAPER TRADING ONLY
DB_FILE = "/tmp/solana_paper_bot.db"
DB_LOCK = threading.RLock()
API = "https://api.dexscreener.com"

DEFAULTS = {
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
    "scan_seconds": 30,
    "fee_percent": 0.1,
    "slippage_percent": 1.0,
}


# ---------------- DATABASE ----------------

def connect():
    return sqlite3.connect(DB_FILE, timeout=30)


def initialize_database():
    with DB_LOCK:
        con = connect()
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
            (DEFAULTS["starting_balance"],)
        )

        con.commit()
        con.close()


def get_cash():
    with DB_LOCK:
        con = connect()
        row = con.execute(
            "SELECT cash FROM account WHERE id=1"
        ).fetchone()
        con.close()
    return float(row[0]) if row else 0.0


def change_cash(amount):
    with DB_LOCK:
        con = connect()
        con.execute(
            "UPDATE account SET cash=cash+? WHERE id=1",
            (amount,)
        )
        con.commit()
        con.close()


def get_positions():
    with DB_LOCK:
        con = connect()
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
            "current_price": r[6]
        }
        for r in rows
    ]


def get_history():
    with DB_LOCK:
        con = connect()
        rows = con.execute("""
            SELECT timestamp, action, symbol, price, amount, pnl, reason
            FROM trades ORDER BY id DESC LIMIT 100
        """).fetchall()
        con.close()
    return rows


def log_trade(action, token, price, amount, pnl, reason):
    with DB_LOCK:
        con = connect()
        con.execute("""
            INSERT INTO trades
            (timestamp, action, symbol, address, price, amount, pnl, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            datetime.now(timezone.utc).isoformat(),
            action,
            token["symbol"],
            token["address"],
            price,
            amount,
            pnl,
            reason
        ))
        con.commit()
        con.close()


def reset_account(balance):
    with DB_LOCK:
        con = connect()
        con.execute("UPDATE account SET cash=? WHERE id=1", (balance,))
        con.execute("DELETE FROM positions")
        con.execute("DELETE FROM trades")
        con.execute("DELETE FROM cooldowns")
        con.commit()
        con.close()


# ---------------- TOKEN DISCOVERY ----------------

def discover_tokens():
    addresses = set()

    endpoints = [
        f"{API}/token-profiles/latest/v1",
        f"{API}/token-boosts/top/v1"
    ]

    for endpoint in endpoints:
        try:
            response = requests.get(endpoint, timeout=15)
            response.raise_for_status()
            data = response.json()

            if isinstance(data, list):
                for item in data:
                    if item.get("chainId") == "solana":
                        address = item.get("tokenAddress")
                        if address:
                            addresses.add(address)
        except Exception:
            pass

    tokens = []

    for address in list(addresses)[:30]:
        try:
            response = requests.get(
                f"{API}/token-pairs/v1/solana/{address}",
                timeout=15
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

            txns = (pair.get("txns") or {}).get("m5") or {}
            buys = int(txns.get("buys") or 0)
            sells = int(txns.get("sells") or 0)
            total = buys + sells

            token = {
                "address": address,
                "symbol": (pair.get("baseToken") or {}).get(
                    "symbol", "UNKNOWN"
                ),
                "price": float(pair.get("priceUsd") or 0),
                "liquidity": float(
                    (pair.get("liquidity") or {}).get("usd") or 0
                ),
                "volume": float(
                    (pair.get("volume") or {}).get("m5") or 0
                ),
                "transactions": total,
                "buy_ratio": buys / total * 100 if total else 0,
                "change": float(
                    (pair.get("priceChange") or {}).get("m5") or 0
                )
            }

            if token["price"] > 0:
                tokens.append(token)

        except Exception:
            pass

    return tokens


# ---------------- FILTERS ----------------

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


def passes_filters(token, settings):
    return (
        token["liquidity"] >= settings["min_liquidity"]
        and token["volume"] >= settings["min_volume"]
        and token["transactions"] >= settings["min_transactions"]
        and token["buy_ratio"] >= settings["min_buy_ratio"]
        and token["change"] <= 15
        and token["change"] >= -10
        and score_token(token) >= settings["min_score"]
    )


# ---------------- COOLDOWN ----------------

def on_cooldown(address, hours):
    with DB_LOCK:
        con = connect()
        row = con.execute(
            "SELECT sold_at FROM cooldowns WHERE address=?",
            (address,)
        ).fetchone()
        con.close()

    if not row:
        return False

    try:
        sold = datetime.fromisoformat(row[0])
        if sold.tzinfo is None:
            sold = sold.replace(tzinfo=timezone.utc)

        return (
            datetime.now(timezone.utc) - sold
            < timedelta(hours=hours)
        )
    except Exception:
        return False


def start_cooldown(address):
    with DB_LOCK:
        con = connect()
        con.execute("""
            INSERT OR REPLACE INTO cooldowns (address, sold_at)
            VALUES (?, ?)
        """, (address, datetime.now(timezone.utc).isoformat()))
        con.commit()
        con.close()


# ---------------- PAPER ORDERS ----------------

def buy_token(token, settings):
    positions = get_positions()

    if len(positions) >= settings["max_positions"]:
        return

    if any(p["address"] == token["address"] for p in positions):
        return

    if on_cooldown(token["address"], settings["cooldown_hours"]):
        return

    amount = float(settings["trade_size"])
    fees = amount * (
        settings["fee_percent"] + settings["slippage_percent"]
    ) / 100
    total_cost = amount + fees

    if get_cash() < total_cost:
        return

    quantity = amount / token["price"]

    change_cash(-total_cost)

    with DB_LOCK:
        con = connect()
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

    log_trade(
        "BUY", token, token["price"], total_cost, 0,
        "Paper buy"
    )


def sell_position(position, price, settings, reason):
    gross = position["quantity"] * price
    costs = gross * (
        settings["fee_percent"] + settings["slippage_percent"]
    ) / 100
    proceeds = gross - costs
    pnl = proceeds - position["invested"]

    change_cash(proceeds)

    with DB_LOCK:
        con = connect()
        con.execute(
            "DELETE FROM positions WHERE address=?",
            (position["address"],)
        )
        con.commit()
        con.close()

    start_cooldown(position["address"])

    log_trade(
        "SELL",
        {"symbol": position["symbol"], "address": position["address"]},
        price,
        proceeds,
        pnl,
        reason
    )


def update_open_positions(settings):
    for position in get_positions():
        try:
            response = requests.get(
                f"{API}/token-pairs/v1/solana/{position['address']}",
                timeout=12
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

            price = float(pair.get("priceUsd") or 0)
            if price <= 0:
                continue

            with DB_LOCK:
                con = connect()
                con.execute(
                    "UPDATE positions SET current_price=? WHERE address=?",
                    (price, position["address"])
                )
                con.commit()
                con.close()

            change = (
                (price - position["entry_price"])
                / position["entry_price"] * 100
            )

            if change >= settings["take_profit"]:
                sell_position(
                    position, price, settings, "Take profit"
                )
            elif change <= -settings["stop_loss"]:
                sell_position(
                    position, price, settings, "Stop loss"
                )

        except Exception:
            continue


def daily_loss_hit(settings):
    today = datetime.now(timezone.utc).date().isoformat()

    with DB_LOCK:
        con = connect()
        rows = con.execute("""
            SELECT pnl FROM trades
            WHERE action='SELL' AND timestamp LIKE ?
        """, (today + "%",)).fetchall()
        con.close()

    realized = sum(float(r[0] or 0) for r in rows)

    unrealized = 0
    for p in get_positions():
        current = p["current_price"] or p["entry_price"]
        unrealized += (
            p["quantity"] * current - p["invested"]
        )

    return realized + unrealized <= -settings["max_daily_loss"]


def scan_once(settings):
    update_open_positions(settings)

    if daily_loss_hit(settings):
        return "Daily loss limit reached. New entries paused."

    tokens = discover_tokens()

    for token in tokens:
        if len(get_positions()) >= settings["max_positions"]:
            break

        if passes_filters(token, settings):
            buy_token(token, settings)

    return f"Scan finished. {len(tokens)} tokens discovered."


# ---------------- BOT CONTROL ----------------

class Bot:
    def __init__(self):
        self.running = False
        self.settings = DEFAULTS.copy()
        self.lock = threading.Lock()
        self.status = "Stopped"
        self.last_scan = "Not started"
        self.thread = None

    def apply(self, settings):
        with self.lock:
            self.settings = settings.copy()

    def current_settings(self):
        with self.lock:
            return self.settings.copy()

    def start(self, settings):
        self.apply(settings)

        if self.running:
            return

        self.running = True
        self.status = "Running"
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        self.status = "Stopped"

    def loop(self):
        while self.running:
            settings = self.current_settings()

            try:
                self.last_scan = scan_once(settings)
            except Exception as e:
                self.last_scan = f"Scan error: {e}"

            for _ in range(max(10, settings["scan_seconds"])):
                if not self.running:
                    break
                time.sleep(1)

        self.status = "Stopped"


# ---------------- STREAMLIT APP ----------------

st.set_page_config(
    page_title="Solana Paper Bot",
    page_icon="📈",
    layout="wide"
)

initialize_database()

if "bot" not in st.session_state:
    st.session_state.bot = Bot()

bot = st.session_state.bot

st.title("Solana Memecoin Paper-Trading Bot")
st.caption("Simulation only. No wallet or real-money transactions.")

st.sidebar.header("Trading Settings")

starting_balance = st.sidebar.number_input(
    "Starting virtual balance ($)",
    min_value=10.0, max_value=100000.0,
    value=1000.0, step=50.0
)

trade_size = st.sidebar.number_input(
    "Trade amount ($)",
    min_value=1.0, max_value=10000.0,
    value=25.0, step=5.0
)

max_positions = st.sidebar.number_input(
    "Maximum open positions",
    min_value=1, max_value=30,
    value=5, step=1
)

take_profit = st.sidebar.number_input(
    "Take profit (%)",
    min_value=1.0, max_value=500.0,
    value=20.0, step=1.0
)

stop_loss = st.sidebar.number_input(
    "Stop loss (%)",
    min_value=1.0, max_value=90.0,
    value=10.0, step=1.0
)

max_daily_loss = st.sidebar.number_input(
    "Maximum daily loss ($)",
    min_value=1.0, max_value=10000.0,
    value=30.0, step=5.0
)

cooldown_hours = st.sidebar.number_input(
    "Cooldown (hours)",
    min_value=1, max_value=168,
    value=24, step=1
)

st.sidebar.divider()
st.sidebar.subheader("Token Filters")

min_liquidity = st.sidebar.number_input(
    "Minimum liquidity ($)",
    min_value=0.0, value=50000.0, step=5000.0
)

min_volume = st.sidebar.number_input(
    "Minimum 5m volume ($)",
    min_value=0.0, value=10000.0, step=1000.0
)

min_transactions = st.sidebar.number_input(
    "Minimum 5m transactions",
    min_value=0, value=10, step=1
)

min_buy_ratio = st.sidebar.slider(
    "Minimum buy ratio (%)", 0, 100, 55
)

min_score = st.sidebar.slider(
    "Minimum token score", 0, 100, 70
)

scan_seconds = st.sidebar.number_input(
    "Scan interval (seconds)",
    min_value=10, max_value=300,
    value=30, step=5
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
    "scan_seconds": int(scan_seconds),
    "fee_percent": 0.1,
    "slippage_percent": 1.0
}

st.subheader("Dashboard")

cash = get_cash()
positions = get_positions()

market_value = sum(
    p["quantity"] * (p["current_price"] or p["entry_price"])
    for p in positions
)
equity = cash + market_value

c1, c2, c3 = st.columns(3)
c1.metric("Virtual Cash", f"${cash:,.2f}")
c2.metric("Estimated Equity", f"${equity:,.2f}")
c3.metric("Open Positions", len(positions))

st.subheader("Bot Controls")

a, b, c = st.columns(3)

with a:
    if st.button("RUN BOT", type="primary", use_container_width=True):
        bot.start(settings)
        st.rerun()

with b:
    if st.button("STOP BOT", use_container_width=True):
        bot.stop()
        st.rerun()

with c:
    if st.button("APPLY SETTINGS", use_container_width=True):
        bot.apply(settings)
        st.success("Settings applied.")
        st.rerun()

st.write("**Status:**", bot.status)
st.write("**Last scan:**", bot.last_scan)

st.subheader("Active Settings")
st.json(bot.current_settings())

st.subheader("Open Positions")

if positions:
    rows = []
    for p in positions:
        current = p["current_price"] or p["entry_price"]
        value = p["quantity"] * current
        rows.append({
            "Token": p["symbol"],
            "Entry": p["entry_price"],
            "Current": current,
            "Invested": p["invested"],
            "Market value": value,
            "Unrealized P/L": value - p["invested"]
        })

    st.dataframe(pd.DataFrame(rows), use_container_width=True)
else:
    st.info("No open paper positions.")

st.subheader("Trade History")

history = get_history()

if history:
    st.dataframe(pd.DataFrame(
        history,
        columns=[
            "Time", "Action", "Token", "Price",
            "Amount", "P/L", "Reason"
        ]
    ), use_container_width=True)
else:
    st.info("No trades recorded yet.")

st.divider()
st.subheader("Reset Paper Account")

st.warning(
    "This deletes all paper positions, trades and cooldowns."
)

if st.button("RESET PAPER ACCOUNT"):
    bot.stop()
    reset_account(float(starting_balance))
    st.success("Paper account reset.")
    st.rerun()

st.caption(
    "Rule-based simulation using public market data. "
    "It is not an AI prediction system and does not guarantee profit. "
    "The temporary database may be erased when the hosting environment restarts."
)

if bot.running:
    time.sleep(3)
    st.rerun()
