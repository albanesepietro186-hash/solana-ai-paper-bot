
import os
import time
import sqlite3
import threading
from datetime import datetime, timezone

import requests
import pandas as pd
import streamlit as st

# ============================================================
# SOLANA PAPER-TRADING BOT
# PAPER TRADING ONLY - NO WALLET OR LIVE TRANSACTIONS
# ============================================================

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(APP_DIR, "paper_bot.db")

DEX_BASE = "https://api.dexscreener.com"
SCAN_SECONDS = 30


# ============================================================
# DATABASE
# ============================================================

def db():
    conn = sqlite3.connect(
        DB_PATH,
        timeout=15,
        check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    return conn


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db(starting_cash=1000):
    with db() as con:

        con.execute("""
        CREATE TABLE IF NOT EXISTS account (
            id INTEGER PRIMARY KEY CHECK(id=1),
            cash REAL NOT NULL,
            starting_cash REAL NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS positions (
            token_address TEXT PRIMARY KEY,
            symbol TEXT,
            name TEXT,
            entry_price REAL NOT NULL,
            quantity REAL NOT NULL,
            cost REAL NOT NULL,
            opened_at TEXT NOT NULL,
            last_price REAL NOT NULL
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS trades (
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
        )
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS cooldowns (
            token_address TEXT PRIMARY KEY,
            sold_at TEXT NOT NULL,
            symbol TEXT
        )
        """)

        row = con.execute(
            "SELECT * FROM account WHERE id=1"
        ).fetchone()

        if row is None:
            con.execute("""
            INSERT INTO account
            (id, cash, starting_cash, updated_at)
            VALUES (1, ?, ?, ?)
            """, (starting_cash, starting_cash, now()))


def account():
    with db() as con:
        return con.execute(
            "SELECT * FROM account WHERE id=1"
        ).fetchone()


def positions():
    with db() as con:
        return con.execute(
            "SELECT * FROM positions ORDER BY opened_at DESC"
        ).fetchall()


def trades(limit=100):
    with db() as con:
        return con.execute(
            "SELECT * FROM trades ORDER BY id DESC LIMIT ?",
            (limit,)
        ).fetchall()


# ============================================================
# COOLDOWN PROTECTION
# ============================================================

def cooldown_addresses(hours=24):

    with db() as con:
        rows = con.execute(
            "SELECT token_address, sold_at FROM cooldowns"
        ).fetchall()

    blocked = set()
    current = datetime.now(timezone.utc)

    for row in rows:
        try:
            sold = datetime.fromisoformat(row["sold_at"])
            elapsed = (current - sold).total_seconds()

            if elapsed < hours * 3600:
                blocked.add(row["token_address"])

        except Exception:
            blocked.add(row["token_address"])

    return blocked


# ============================================================
# PORTFOLIO AND LOSS CALCULATIONS
# ============================================================

def daily_total_pnl():

    today = datetime.now(timezone.utc).date().isoformat()

    with db() as con:

        realized = con.execute("""
        SELECT COALESCE(SUM(pnl), 0)
        FROM trades
        WHERE side='SELL'
        AND substr(time, 1, 10)=?
        """, (today,)).fetchone()[0]

        unrealized = con.execute("""
        SELECT COALESCE(
            SUM(quantity * last_price - cost), 0
        )
        FROM positions
        """).fetchone()[0]

    return float(realized or 0) + float(unrealized or 0)


def update_position_price(address, price):

    with db() as con:
        con.execute("""
        UPDATE positions
        SET last_price=?
        WHERE token_address=?
        """, (price, address))


# ============================================================
# MARKET DATA
# ============================================================

def get_json(path):

    try:
        response = requests.get(
            DEX_BASE + path,
            timeout=12,
            headers={"User-Agent": "SolanaPaperBot/2.0"}
        )

        response.raise_for_status()
        return response.json()

    except Exception:
        return None


def discover_tokens():

    found = {}

    endpoints = [
        "/token-profiles/latest/v1",
        "/token-boosts/top/v1"
    ]

    for endpoint in endpoints:

        data = get_json(endpoint)

        if not isinstance(data, list):
            continue

        for item in data:

            if (
                item.get("chainId") == "solana"
                and item.get("tokenAddress")
            ):
                found[item["tokenAddress"]] = item

    return list(found.keys())[:60]


def token_snapshot(address):

    data = get_json(
        f"/token-pairs/v1/solana/{address}"
    )

    if not isinstance(data, list) or not data:
        return None

    pairs = [
        p for p in data
        if p.get("chainId") == "solana"
        and p.get("priceUsd")
    ]

    if not pairs:
        return None

    pairs.sort(
        key=lambda p: float(
            (p.get("liquidity") or {}).get("usd") or 0
        ),
        reverse=True
    )

    pair = pairs[0]
    base = pair.get("baseToken") or {}

    liquidity = float(
        (pair.get("liquidity") or {}).get("usd") or 0
    )

    volume5 = float(
        (pair.get("volume") or {}).get("m5") or 0
    )

    change5 = float(
        (pair.get("priceChange") or {}).get("m5") or 0
    )

    transactions = pair.get("txns") or {}
    recent = transactions.get("m5") or {}

    buys = int(recent.get("buys") or 0)
    sells = int(recent.get("sells") or 0)

    price = float(pair.get("priceUsd") or 0)

    return {
        "address": address,
        "symbol": base.get("symbol") or "TOKEN",
        "name": base.get("name") or "Unknown",
        "price": price,
        "liquidity": liquidity,
        "volume5": volume5,
        "change5": change5,
        "buys5": buys,
        "sells5": sells,
        "pair": pair.get("url") or ""
    }


# ============================================================
# TOKEN SCORING AND FILTERS
# ============================================================

def score_token(
    token,
    min_liquidity=50000,
    min_volume=10000
):

    if not token or token["price"] <= 0:
        return 0, "Invalid price"

    if token["liquidity"] < min_liquidity:
        return 0, "Insufficient liquidity"

    if token["volume5"] < min_volume:
        return 0, "Insufficient volume"

    total_tx = token["buys5"] + token["sells5"]

    if total_tx < 10:
        return 0, "Insufficient transactions"

    buy_ratio = token["buys5"] / max(total_tx, 1)

    if buy_ratio < 0.55:
        return 0, "Weak buying pressure"

    if token["change5"] > 15:
        return 0, "Avoiding sudden price pumps"

    if token["change5"] < -10:
        return 0, "Negative momentum"

    score = 35

    score += min(
        20,
        token["liquidity"] / min_liquidity * 5
    )

    score += min(
        20,
        token["volume5"] / min_volume * 5
    )

    score += max(
        -15,
        min(15, token["change5"] * 1.5)
    )

    score += (buy_ratio - 0.5) * 20

    return max(0, min(100, score)), "Passed filters"


# ============================================================
# SIMULATED BUYING
# ============================================================

def open_position(
    token,
    price,
    trade_size,
    fee_pct,
    slippage_pct,
    reason
):

    address = token["address"]

    execution_factor = max(
        0,
        1 - fee_pct / 100 - slippage_pct / 100
    )

    quantity = (
        trade_size * execution_factor
    ) / price

    stamp = now()

    with db() as con:

        cash = con.execute(
            "SELECT cash FROM account WHERE id=1"
        ).fetchone()["cash"]

        existing = con.execute(
            "SELECT token_address FROM positions WHERE token_address=?",
            (address,)
        ).fetchone()

        if existing or cash < trade_size:
            return False

        con.execute("""
        INSERT INTO positions (
            token_address, symbol, name,
            entry_price, quantity, cost,
            opened_at, last_price
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            address,
            token["symbol"],
            token["name"],
            price,
            quantity,
            trade_size,
            stamp,
            price
        ))

        con.execute("""
        INSERT INTO trades (
            time, side, token_address, symbol,
            price, quantity, amount, pnl, reason
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            stamp,
            "BUY",
            address,
            token["symbol"],
            price,
            quantity,
            trade_size,
            None,
            reason
        ))

        con.execute("""
        UPDATE account
        SET cash=cash-?, updated_at=?
        WHERE id=1
        """, (trade_size, stamp))

    return True


# ============================================================
# SIMULATED SELLING
# ============================================================

def close_position(
    pos,
    price,
    fee_pct,
    slippage_pct,
    reason
):

    execution_factor = max(
        0,
        1 - fee_pct / 100 - slippage_pct / 100
    )

    proceeds = (
        float(pos["quantity"])
        * price
        * execution_factor
    )

    pnl = proceeds - float(pos["cost"])
    stamp = now()

    with db() as con:

        current = con.execute("""
        SELECT * FROM positions
        WHERE token_address=?
        """, (pos["token_address"],)).fetchone()

        if current is None:
            return False

        con.execute("""
        INSERT INTO trades (
            time, side, token_address, symbol,
            price, quantity, amount, pnl, reason
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            stamp,
            "SELL",
            pos["token_address"],
            pos["symbol"],
            price,
            pos["quantity"],
            proceeds,
            pnl,
            reason
        ))

        con.execute("""
        DELETE FROM positions
        WHERE token_address=?
        """, (pos["token_address"],))

        # Start the cooldown after every simulated sale.
        con.execute("""
        INSERT INTO cooldowns (
            token_address, sold_at, symbol
        )
        VALUES (?, ?, ?)
        ON CONFLICT(token_address)
        DO UPDATE SET
            sold_at=excluded.sold_at,
            symbol=excluded.symbol
        """, (
            pos["token_address"],
            stamp,
            pos["symbol"]
        ))

        con.execute("""
        UPDATE account
        SET cash=cash+?, updated_at=?
        WHERE id=1
        """, (proceeds, stamp))

    return True


# ============================================================
# AUTOMATED SCANNING
# ============================================================

def run_scan(settings):

    # Update existing positions and check exits.
    open_positions = positions()

    for pos in open_positions:

        snapshot = token_snapshot(
            pos["token_address"]
        )

        if not snapshot:
            continue

        price = snapshot["price"]

        update_position_price(
            pos["token_address"],
            price
        )

        change = (
            price / float(pos["entry_price"]) - 1
        ) * 100

        if change >= settings["take_profit"]:

            close_position(
                pos,
                price,
                settings["fee_pct"],
                settings["slippage_pct"],
                "Take-profit threshold"
            )

        elif change <= -settings["stop_loss"]:

            close_position(
                pos,
                price,
                settings["fee_pct"],
                settings["slippage_pct"],
                "Stop-loss threshold"
            )

    # Daily loss guard includes realized and unrealized P/L.
    daily_pnl = daily_total_pnl()

    if daily_pnl <= -settings["daily_loss_limit"]:
        return (
            f"Daily loss limit reached: "
            f"${daily_pnl:.2f}. No new entries."
        )

    current_positions = positions()

    if len(current_positions) >= settings["max_positions"]:
        return (
            f"Position limit reached "
            f"({len(current_positions)}/"
            f"{settings['max_positions']})."
        )

    held = {
        p["token_address"]
        for p in current_positions
    }

    blocked = held | cooldown_addresses(
        settings["cooldown_hours"]
    )

    candidates = discover_tokens()
    ranked = []

    for address in candidates:

        if address in blocked:
            continue

        snapshot = token_snapshot(address)

        if not snapshot:
            continue

        score, reason = score_token(
            snapshot,
            settings["min_liquidity"],
            settings["min_volume"]
        )

        if score >= settings["min_score"]:
            ranked.append((score, snapshot, reason))

    ranked.sort(
        key=lambda item: item[0],
        reverse=True
    )

    buys = 0

    for score, token, reason in ranked:

        available_slots = (
            settings["max_positions"] - len(positions())
        )

        if buys >= available_slots:
            break

        cash = account()["cash"]

        if cash < settings["trade_size"]:
            break

        success = open_position(
            token,
            token["price"],
            settings["trade_size"],
            settings["fee_pct"],
            settings["slippage_pct"],
            f"Score {score:.0f}/100: {reason}"
        )

        if success:
            buys += 1

    return (
        f"Scanned {len(candidates)} tokens. "
        f"Opened {buys} simulated position(s)."
    )


# ============================================================
# BOT CONTROLLER
# ============================================================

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

            if (
                self.running
                and self.thread
                and self.thread.is_alive()
            ):
                return

            self.stop_event.clear()
            self.running = True

            self.thread = threading.Thread(
                target=self._loop,
                args=(settings,),
                daemon=True
            )

            self.thread.start()

    def stop(self):

        self.stop_event.set()
        self.running = False

    def _loop(self, settings):

        while not self.stop_event.is_set():

            try:

                self.last_scan = run_scan(settings)

                self.last_scan_time = (
                    datetime.now().strftime("%H:%M:%S")
                )

            except Exception as exc:

                self.last_scan = (
                    f"Scan error: {type(exc).__name__}"
                )

                self.last_scan_time = (
                    datetime.now().strftime("%H:%M:%S")
                )

            self.stop_event.wait(SCAN_SECONDS)

        self.running = False


# ============================================================
# STREAMLIT DASHBOARD
# ============================================================

st.set_page_config(
    page_title="Solana Paper Trading Bot",
    page_icon="🪙",
    layout="wide"
)

if "controller" not in st.session_state:
    st.session_state.controller = BotController()

controller = st.session_state.controller

st.title("🪙 Solana AI Paper-Trading Bot")

st.caption(
    "PAPER TRADING ONLY | No wallet | No real transactions"
)

# ------------------------------------------------------------
# SETTINGS
# ------------------------------------------------------------

with st.sidebar:

    st.header("Strategy Settings")

    starting_balance = st.number_input(
        "Virtual starting balance ($)",
        min_value=100.0,
        max_value=100000.0,
        value=1000.0,
        step=100.0
    )

    trade_size = st.number_input(
        "Simulated trade size ($)",
        min_value=5.0,
        max_value=1000.0,
        value=50.0,
        step=5.0
    )

    max_positions = st.slider(
        "Maximum open positions",
        1, 10, 2
    )

    take_profit = st.slider(
        "Take profit (%)",
        5, 100, 20
    )

    stop_loss = st.slider(
        "Stop loss (%)",
        3, 50, 10
    )

    daily_loss_limit = st.number_input(
        "Maximum daily loss ($)",
        min_value=5.0,
        max_value=1000.0,
        value=30.0,
        step=5.0
    )

    cooldown_hours = st.number_input(
        "Re-entry cooldown (hours)",
        min_value=1,
        max_value=168,
        value=24,
        step=1
    )

    min_liquidity = st.number_input(
        "Minimum liquidity ($)",
        min_value=1000.0,
        max_value=1000000.0,
        value=50000.0,
        step=5000.0
    )

    min_volume = st.number_input(
        "Minimum 5-minute volume ($)",
        min_value=100.0,
        max_value=1000000.0,
        value=10000.0,
        step=500.0
    )

    min_score = st.slider(
        "Minimum token score",
        0, 100, 70
    )

    fee_pct = st.number_input(
        "Estimated fee per side (%)",
        min_value=0.0,
        max_value=5.0,
        value=0.1,
        step=0.05
    )

    slippage_pct = st.number_input(
        "Estimated slippage per side (%)",
        min_value=0.0,
        max_value=10.0,
        value=1.0,
        step=0.1
    )

    st.caption(
        "Settings apply when the bot starts. "
        "All trading is simulated."
    )


# ------------------------------------------------------------
# INITIALIZE ACCOUNT
# ------------------------------------------------------------

init_db(starting_balance)

acct = account()

settings = {
    "trade_size": float(trade_size),
    "max_positions": int(max_positions),
    "take_profit": float(take_profit),
    "stop_loss": float(stop_loss),
    "daily_loss_limit": float(daily_loss_limit),
    "cooldown_hours": int(cooldown_hours),
    "min_liquidity": float(min_liquidity),
    "min_volume": float(min_volume),
    "min_score": int(min_score),
    "fee_pct": float(fee_pct),
    "slippage_pct": float(slippage_pct)
}


# ------------------------------------------------------------
# PORTFOLIO DISPLAY
# ------------------------------------------------------------

acct = account()
open_positions = positions()

cash = float(acct["cash"])

market_value = sum(
    float(p["quantity"]) * float(p["last_price"])
    for p in open_positions
)

equity = cash + market_value

total_pnl = equity - float(acct["starting_cash"])

c1, c2, c3, c4 = st.columns(4)

c1.metric(
    "Virtual Cash",
    f"${cash:,.2f}"
)

c2.metric(
    "Estimated Equity",
    f"${equity:,.2f}"
)

c3.metric(
    "Total P/L",
    f"${total_pnl:,.2f}"
)

c4.metric(
    "Open Positions",
    str(len(open_positions))
)


# ------------------------------------------------------------
# RUN AND STOP CONTROLS
# ------------------------------------------------------------

left, right = st.columns(2)

with left:

    if st.button(
        "▶ RUN BOT",
        type="primary",
        use_container_width=True,
        disabled=controller.running
    ):

        controller.start(settings)
        st.rerun()


with right:

    if st.button(
        "■ STOP BOT",
        use_container_width=True,
        disabled=not controller.running
    ):

        controller.stop()
        st.rerun()


status = (
    "RUNNING"
    if controller.running
    else "STOPPED"
)

st.info(
    f"Bot status: {status} | "
    f"Last scan: {controller.last_scan_time} | "
    f"{controller.last_scan}"
)


# ------------------------------------------------------------
# OPEN POSITIONS
# ------------------------------------------------------------

st.subheader("Open Positions")

open_positions = positions()

if open_positions:

    rows = []

    for p in open_positions:

        value = (
            float(p["quantity"])
            * float(p["last_price"])
        )

        pnl = value - float(p["cost"])

        rows.append({
            "Token": p["symbol"],
            "Entry Price": p["entry_price"],
            "Latest Price": p["last_price"],
            "Estimated Value": round(value, 2),
            "Unrealized P/L": round(pnl, 2),
            "Opened": p["opened_at"]
        })

    st.dataframe(
        pd.DataFrame(rows),
        use_container_width=True,
        hide_index=True
    )

else:

    st.write("No open simulated positions.")


# ------------------------------------------------------------
# TRADE HISTORY
# ------------------------------------------------------------

st.subheader("Trade History")

history = trades(100)

if history:

    st.dataframe(
        pd.DataFrame([
            dict(row)
            for row in history
        ]),
        use_container_width=True,
        hide_index=True
    )

else:

    st.write("No simulated trades yet.")


# ------------------------------------------------------------
# COOLDOWN DISPLAY
# ------------------------------------------------------------

st.subheader("Recently Sold Tokens")

blocked = cooldown_addresses(cooldown_hours)

if blocked:

    st.write(
        f"{len(blocked)} token(s) currently blocked "
        f"from re-entry by the cooldown."
    )

else:

    st.write("No active cooldowns.")


# ------------------------------------------------------------
# EXPLANATION AND SAFETY
# ------------------------------------------------------------

st.subheader("How the Strategy Works")

st.write("""
The bot discovers Solana tokens using public DexScreener data.

It evaluates liquidity, five-minute volume, transaction activity,
buying pressure, and short-term price momentum.

It uses a transparent heuristic score rather than an AI prediction.

After selling a token, the bot blocks re-entry for the configured
cooldown period.

The daily loss guard checks realized losses and the estimated
unrealized losses of open positions before opening new trades.
""")

st.warning("""
PAPER TRADING ONLY.

This project has no wallet connection, private-key handling,
transaction signing, or live Jupiter swap execution.

Market data may be delayed, incomplete, manipulated, or unavailable.
Simulated fills are not equivalent to real-world execution.

The hosting service may sleep or restart. If that happens,
the bot stops. SQLite data may not persist across hosting restarts.
""")

# Refresh the dashboard while the worker is active.
if controller.running:
    time.sleep(3)
    st.rerun()
