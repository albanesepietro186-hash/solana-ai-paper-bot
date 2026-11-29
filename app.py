
import streamlit as st
import requests
import sqlite3
import threading
import time
import pandas as pd
from datetime import datetime, timezone, timedelta
from collections import Counter

st.set_page_config(
    page_title="Solana Paper Bot",
    page_icon="📈",
    layout="wide"
)

DB_FILE = "/tmp/solana_paper_bot.db"
API = "https://api.dexscreener.com"
LOCK = threading.RLock()

DEFAULTS = {
    "starting_balance": 1000.0,
    "trade_size": 50.0,
    "max_positions": 2,
    "take_profit": 20.0,
    "stop_loss": 10.0,
    "max_daily_loss": 30.0,
    "cooldown_hours": 24,
    "min_liquidity": 20000.0,
    "min_volume": 3000.0,
    "min_transactions": 5,
    "min_buy_ratio": 50,
    "min_score": 50,
    "scan_seconds": 30,
    "fee_percent": 0.1,
    "slippage_percent": 1.0,
}


# ---------------- DATABASE ----------------

def connect():
    con = sqlite3.connect(DB_FILE, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con


def init_db():
    with LOCK:
        con = connect()

        con.execute("""
            CREATE TABLE IF NOT EXISTS account (
                id INTEGER PRIMARY KEY,
                cash REAL NOT NULL
            )
        """)

        con.execute("""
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

        con.execute("""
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

        con.execute("""
            CREATE TABLE IF NOT EXISTS cooldowns (
                address TEXT PRIMARY KEY,
                sold_at TEXT
            )
        """)

        con.execute(
            "INSERT OR IGNORE INTO account VALUES (1, ?)",
            (DEFAULTS["starting_balance"],)
        )

        con.commit()
        con.close()


def cash_balance():
    with LOCK:
        con = connect()
        row = con.execute(
            "SELECT cash FROM account WHERE id=1"
        ).fetchone()
        con.close()

    return float(row[0]) if row else 0.0


def cash_change(amount):
    with LOCK:
        con = connect()
        con.execute(
            "UPDATE account SET cash=cash+? WHERE id=1",
            (amount,)
        )
        con.commit()
        con.close()


def positions():
    with LOCK:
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
            "entry": r[2],
            "quantity": r[3],
            "invested": r[4],
            "opened": r[5],
            "current": r[6]
        }
        for r in rows
    ]


def history():
    with LOCK:
        con = connect()
        rows = con.execute("""
            SELECT timestamp, action, symbol, price,
                   amount, pnl, reason
            FROM trades
            ORDER BY id DESC
            LIMIT 100
        """).fetchall()
        con.close()

    return rows


def log_trade(action, token, price, amount, pnl, reason):
    with LOCK:
        con = connect()
        con.execute("""
            INSERT INTO trades
            (timestamp, action, symbol, address,
             price, amount, pnl, reason)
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
    with LOCK:
        con = connect()
        con.execute(
            "UPDATE account SET cash=? WHERE id=1",
            (balance,)
        )
        con.execute("DELETE FROM positions")
        con.execute("DELETE FROM trades")
        con.execute("DELETE FROM cooldowns")
        con.commit()
        con.close()


# ---------------- MARKET DATA ----------------

def discover_tokens():
    addresses = set()
    errors = []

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

        except Exception as e:
            errors.append(str(e))

    tokens = []

    for address in list(addresses)[:40]:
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
                "symbol": (
                    pair.get("baseToken") or {}
                ).get("symbol", "UNKNOWN"),
                "price": float(pair.get("priceUsd") or 0),
                "liquidity": float(
                    (pair.get("liquidity") or {}).get("usd") or 0
                ),
                "volume": float(
                    (pair.get("volume") or {}).get("m5") or 0
                ),
                "transactions": total,
                "buy_ratio": (
                    buys / total * 100 if total else 0
                ),
                "change": float(
                    (pair.get("priceChange") or {}).get("m5") or 0
                )
            }

            if token["price"] > 0:
                tokens.append(token)

        except Exception:
            continue

    return tokens, errors


# ---------------- SCORING ----------------

def score_token(t):
    score = 0

    if t["liquidity"] >= 20000:
        score += 25

    if t["volume"] >= 3000:
        score += 25

    if t["transactions"] >= 5:
        score += 20

    if t["buy_ratio"] >= 50:
        score += 20

    if 0 <= t["change"] <= 10:
        score += 10

    return score


# ---------------- TOKEN FILTERS ----------------

def rejection_reasons(t, s):
    reasons = []

    if t["liquidity"] < s["min_liquidity"]:
        reasons.append("Liquidity too low")

    if t["volume"] < s["min_volume"]:
        reasons.append("5m volume too low")

    if t["transactions"] < s["min_transactions"]:
        reasons.append("Not enough transactions")

    if t["buy_ratio"] < s["min_buy_ratio"]:
        reasons.append("Buy ratio too low")

    if t["change"] > 15:
        reasons.append("Price pumped too quickly")

    if t["change"] < -10:
        reasons.append("Price dropped too quickly")

    # Deliberately no minimum-score rejection here.
    # The other filters determine whether a token qualifies.

    return reasons


# ---------------- COOLDOWN ----------------

def cooldown_active(address, hours):
    with LOCK:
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


def set_cooldown(address):
    with LOCK:
        con = connect()
        con.execute("""
            INSERT OR REPLACE INTO cooldowns
            VALUES (?, ?)
        """, (
            address,
            datetime.now(timezone.utc).isoformat()
        ))
        con.commit()
        con.close()


# ---------------- PAPER BUY / SELL ----------------

def paper_buy(token, s):
    current_positions = positions()

    if len(current_positions) >= s["max_positions"]:
        return False, "Maximum positions reached"

    if any(
        p["address"] == token["address"]
        for p in current_positions
    ):
        return False, "Already holding token"

    if cooldown_active(
        token["address"],
        s["cooldown_hours"]
    ):
        return False, "Token is on cooldown"

    amount = float(s["trade_size"])

    costs = amount * (
        s["fee_percent"] + s["slippage_percent"]
    ) / 100

    total = amount + costs

    if cash_balance() < total:
        return False, "Not enough virtual cash"

    quantity = amount / token["price"]

    cash_change(-total)

    try:
        with LOCK:
            con = connect()
            con.execute("""
                INSERT INTO positions
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                token["address"],
                token["symbol"],
                token["price"],
                quantity,
                total,
                datetime.now(timezone.utc).isoformat(),
                token["price"]
            ))
            con.commit()
            con.close()

    except Exception as e:
        cash_change(total)
        return False, f"Database error: {e}"

    log_trade(
        "BUY",
        token,
        token["price"],
        total,
        0,
        "Paper buy"
    )

    return True, "Paper buy successful"


def paper_sell(p, price, s, reason):
    gross = p["quantity"] * price

    costs = gross * (
        s["fee_percent"] + s["slippage_percent"]
    ) / 100

    proceeds = gross - costs
    pnl = proceeds - p["invested"]

    cash_change(proceeds)

    with LOCK:
        con = connect()
        con.execute(
            "DELETE FROM positions WHERE address=?",
            (p["address"],)
        )
        con.commit()
        con.close()

    set_cooldown(p["address"])

    log_trade(
        "SELL",
        {
            "symbol": p["symbol"],
            "address": p["address"]
        },
        price,
        proceeds,
        pnl,
        reason
    )


# ---------------- POSITION MONITORING ----------------

def update_positions(s):
    for p in positions():
        try:
            response = requests.get(
                f"{API}/token-pairs/v1/solana/{p['address']}",
                timeout=12
            )
            response.raise_for_status()
            pairs = response.json()

            if not pairs:
                continue

            pair = max(
                pairs,
                key=lambda x: float(
                    (x.get("liquidity") or {}).get("usd") or 0
                )
            )

            price = float(pair.get("priceUsd") or 0)

            if price <= 0:
                continue

            with LOCK:
                con = connect()
                con.execute("""
                    UPDATE positions
                    SET current_price=?
                    WHERE address=?
                """, (price, p["address"]))
                con.commit()
                con.close()

            change = (
                (price - p["entry"]) / p["entry"]
            ) * 100

            if change >= s["take_profit"]:
                paper_sell(p, price, s, "Take profit")

            elif change <= -s["stop_loss"]:
                paper_sell(p, price, s, "Stop loss")

        except Exception:
            continue


# ---------------- DAILY LOSS PROTECTION ----------------

def daily_loss_hit(s):
    today = datetime.now(timezone.utc).date().isoformat()

    with LOCK:
        con = connect()
        rows = con.execute("""
            SELECT pnl FROM trades
            WHERE action='SELL' AND timestamp LIKE ?
        """, (today + "%",)).fetchall()
        con.close()

    realized = sum(
        float(r[0] or 0) for r in rows
    )

    unrealized = sum(
        p["quantity"] * (p["current"] or p["entry"])
        - p["invested"]
        for p in positions()
    )

    return (
        realized + unrealized
        <= -s["max_daily_loss"]
    )


# ---------------- SCANNER ----------------

def run_scan(s):
    update_positions(s)

    tokens, errors = discover_tokens()

    passed = []
    bought = []
    rejected = []
    results = []

    if daily_loss_hit(s):
        return {
            "found": len(tokens),
            "passed": 0,
            "bought": [],
            "rejected": [],
            "message": "Daily loss limit reached. New buys paused.",
            "errors": errors
        }

    for t in tokens:
        reasons = rejection_reasons(t, s)

        if reasons:
            rejected.append({
                "Token": t["symbol"],
                "Score": score_token(t),
                "Liquidity": t["liquidity"],
                "5m Volume": t["volume"],
                "Transactions": t["transactions"],
                "Buy Ratio": round(t["buy_ratio"], 1),
                "5m Change": t["change"],
                "Reason": ", ".join(reasons)
            })
        else:
            passed.append(t)

    for t in passed:
        if len(positions()) >= s["max_positions"]:
            results.append("Maximum positions reached")
            break

        success, message = paper_buy(t, s)

        if success:
            bought.append(t["symbol"])
        else:
            results.append(
                f"{t['symbol']}: {message}"
            )

    return {
        "found": len(tokens),
        "passed": len(passed),
        "bought": bought,
        "rejected": rejected,
        "message": (
            "; ".join(results)
            if results else "Scan complete"
        ),
        "errors": errors
    }


# ---------------- BOT CONTROLLER ----------------

class Controller:
    def __init__(self):
        self.running = False
        self.settings = DEFAULTS.copy()
        self.lock = threading.Lock()
        self.status = "Stopped"
        self.last_result = None
        self.thread = None

    def apply(self, s):
        with self.lock:
            self.settings = s.copy()

    def get_settings(self):
        with self.lock:
            return self.settings.copy()

    def start(self, s):
        self.apply(s)

        if self.running:
            return

        self.running = True
        self.status = "Running"

        self.thread = threading.Thread(
            target=self.loop,
            daemon=True
        )
        self.thread.start()

    def stop(self):
        self.running = False
        self.status = "Stopped"

    def loop(self):
        while self.running:
            s = self.get_settings()

            try:
                self.last_result = run_scan(s)

            except Exception as e:
                self.last_result = {
                    "found": 0,
                    "passed": 0,
                    "bought": [],
                    "rejected": [],
                    "message": str(e),
                    "errors": []
                }

            for _ in range(max(10, s["scan_seconds"])):
                if not self.running:
                    break
                time.sleep(1)

        self.status = "Stopped"


# ---------------- USER INTERFACE ----------------

init_db()

if "controller" not in st.session_state:
    st.session_state.controller = Controller()

bot = st.session_state.controller

st.title("Solana Memecoin Paper-Trading Bot")

st.caption(
    "Paper trading only. No real money, wallet connection, "
    "or blockchain transactions."
)

st.sidebar.header("Trading Settings")

starting_balance = st.sidebar.number_input(
    "Starting virtual balance ($)",
    10.0, 100000.0, 1000.0, 50.0
)

trade_size = st.sidebar.number_input(
    "Trade amount ($)",
    1.0, 10000.0, 50.0, 5.0
)

max_positions = st.sidebar.number_input(
    "Maximum open positions",
    1, 30, 2, 1
)

take_profit = st.sidebar.number_input(
    "Take profit (%)",
    1.0, 500.0, 20.0, 1.0
)

stop_loss = st.sidebar.number_input(
    "Stop loss (%)",
    1.0, 90.0, 10.0, 1.0
)

max_daily_loss = st.sidebar.number_input(
    "Maximum daily loss ($)",
    1.0, 10000.0, 30.0, 5.0
)

cooldown_hours = st.sidebar.number_input(
    "Cooldown (hours)",
    1, 168, 24, 1
)

st.sidebar.divider()
st.sidebar.subheader("Token Filters")

min_liquidity = st.sidebar.number_input(
    "Minimum liquidity ($)",
    0.0, 10000000.0, 20000.0, 5000.0
)

min_volume = st.sidebar.number_input(
    "Minimum 5m volume ($)",
    0.0, 10000000.0, 3000.0, 1000.0
)

min_transactions = st.sidebar.number_input(
    "Minimum transactions",
    0, 10000, 5, 1
)

min_buy_ratio = st.sidebar.slider(
    "Minimum buy ratio (%)",
    0, 100, 50
)

min_score = st.sidebar.slider(
    "Display score (not a purchase filter)",
    0, 100, 50
)

scan_seconds = st.sidebar.number_input(
    "Scan interval (seconds)",
    10, 300, 30, 5
)

s = {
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


# ---------------- ACCOUNT DISPLAY ----------------

cash = cash_balance()
open_positions = positions()

market_value = sum(
    p["quantity"] * (p["current"] or p["entry"])
    for p in open_positions
)

equity = cash + market_value

a, b, c = st.columns(3)

a.metric("Virtual Cash", f"${cash:,.2f}")
b.metric("Estimated Equity", f"${equity:,.2f}")
c.metric("Open Positions", len(open_positions))


# ---------------- BOT CONTROLS ----------------

st.subheader("Bot Controls")

x, y, z = st.columns(3)

with x:
    if st.button(
        "RUN BOT",
        type="primary",
        use_container_width=True
    ):
        bot.start(s)
        st.rerun()

with y:
    if st.button(
        "STOP BOT",
        use_container_width=True
    ):
        bot.stop()
        st.rerun()

with z:
    if st.button(
        "APPLY SETTINGS",
        use_container_width=True
    ):
        bot.apply(s)
        st.success("Settings applied.")
        st.rerun()

st.write("**Status:**", bot.status)
st.write("**Active settings:**")
st.json(bot.get_settings())


# ---------------- LIVE DIAGNOSTICS ----------------

result = bot.last_result

st.divider()
st.subheader("Live Scanner Diagnostics")

if result:
    d1, d2, d3, d4 = st.columns(4)

    d1.metric("Tokens found", result["found"])
    d2.metric("Passed filters", result["passed"])
    d3.metric("Bought this scan", len(result["bought"]))
    d4.metric("Rejected", len(result["rejected"]))

    st.write("**Last scan message:**", result["message"])

    st.write(
        "**Successful paper buys:**",
        result["bought"] or "None"
    )

    if result["rejected"]:
        st.write("**Why tokens were rejected:**")

        rejection_counts = Counter()

        for item in result["rejected"]:
            for reason in item["Reason"].split(", "):
                rejection_counts[reason] += 1

        st.write("**Rejection totals:**")

        st.dataframe(
            pd.DataFrame(
                rejection_counts.items(),
                columns=["Reason", "Number of tokens"]
            ),
            use_container_width=True,
            hide_index=True
        )

        st.dataframe(
            pd.DataFrame(result["rejected"]),
            use_container_width=True,
            hide_index=True
        )

    if result["errors"]:
        st.write(
            "**Market data warnings:**",
            result["errors"]
        )

else:
    st.info("Start the bot to see scanner diagnostics.")


# ---------------- OPEN POSITIONS ----------------

st.divider()
st.subheader("Open Positions")

if open_positions:
    rows = []

    for p in open_positions:
        current = p["current"] or p["entry"]
        value = p["quantity"] * current

        rows.append({
            "Token": p["symbol"],
            "Entry": p["entry"],
            "Current": current,
            "Invested": p["invested"],
            "Market Value": value,
            "Unrealized P/L": value - p["invested"]
        })

    st.dataframe(
        pd.DataFrame(rows),
        use_container_width=True
    )

else:
    st.info("No open positions.")


# ---------------- PERFORMANCE ----------------

st.divider()
st.subheader("Performance")

trades = history()

if trades:
    trade_df = pd.DataFrame(
        trades,
        columns=[
            "Time",
            "Action",
            "Token",
            "Price",
            "Amount",
            "P/L",
            "Reason"
        ]
    )

    sells = trade_df[trade_df["Action"] == "SELL"]

    if not sells.empty:
        winning = (sells["P/L"] > 0).sum()
        total_closed = len(sells)
        win_rate = winning / total_closed * 100

        p1, p2, p3 = st.columns(3)

        p1.metric("Closed trades", total_closed)
        p2.metric("Win rate", f"{win_rate:.1f}%")
        p3.metric(
            "Realized P/L",
            f"${sells['P/L'].sum():,.2f}"
        )

    st.dataframe(
        trade_df,
        use_container_width=True
    )

else:
    st.info("No trades yet.")


# ---------------- RESET ----------------

st.divider()
st.subheader("Paper Account Reset")

st.warning(
    "Resetting clears this paper account, including "
    "open positions, trades, and cooldowns."
)

if st.button("RESET PAPER ACCOUNT"):
    bot.stop()
    reset_account(float(starting_balance))
    st.success("Paper account reset.")
    st.rerun()


# ---------------- FOOTER ----------------

st.caption(
    "Rule-based paper simulation. Market feeds can be incomplete "
    "or delayed. Simulated results do not guarantee profitability. "
    "Temporary hosting storage can be lost on restart."
)


# ---------------- AUTO REFRESH ----------------

if bot.running:
    time.sleep(3)
    st.rerun()
