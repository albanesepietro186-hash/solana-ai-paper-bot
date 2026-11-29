
import streamlit as st
import requests
import sqlite3
import threading
import time
import pandas as pd
from datetime import datetime, timezone
from contextlib import contextmanager

# ============================================================
# CONFIGURATION
# ============================================================

st.set_page_config(
    page_title="Solana Paper Trading Bot",
    page_icon="🤖",
    layout="wide"
)

DB_FILE = "/tmp/solana_paper_bot.db"

DEFAULTS = {
    "starting_balance": 1000.0,
    "trade_amount": 50.0,
    "max_positions": 2,
    "take_profit": 20.0,
    "stop_loss": 10.0,
    "daily_loss_limit": 30.0,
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

DEX_PROFILE_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
DEX_BOOST_URL = "https://api.dexscreener.com/token-boosts/top/v1"
DEX_PAIRS_URL = "https://api.dexscreener.com/token-pairs/v1/solana/{}"

# ============================================================
# DATABASE
# ============================================================

@contextmanager
def db_connection():
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with db_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS account (
                id INTEGER PRIMARY KEY,
                cash REAL NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS account_meta (
                id INTEGER PRIMARY KEY,
                starting_balance REAL NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_address TEXT UNIQUE NOT NULL,
                symbol TEXT,
                quantity REAL NOT NULL,
                invested REAL NOT NULL,
                entry_price REAL NOT NULL,
                current_price REAL NOT NULL,
                score REAL DEFAULT 0,
                opened_at REAL NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_address TEXT,
                symbol TEXT,
                side TEXT,
                price REAL,
                quantity REAL,
                amount REAL,
                pnl REAL DEFAULT 0,
                reason TEXT,
                timestamp REAL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS cooldowns (
                token_address TEXT PRIMARY KEY,
                expires_at REAL NOT NULL
            )
        """)

        conn.execute(
            "INSERT OR IGNORE INTO account (id, cash) VALUES (1, ?)",
            (DEFAULTS["starting_balance"],)
        )

        conn.execute(
            "INSERT OR IGNORE INTO account_meta (id, starting_balance) VALUES (1, ?)",
            (DEFAULTS["starting_balance"],)
        )


def get_cash():
    with db_connection() as conn:
        row = conn.execute(
            "SELECT cash FROM account WHERE id=1"
        ).fetchone()
        return float(row["cash"]) if row else 0.0


def set_cash(value):
    with db_connection() as conn:
        conn.execute(
            "UPDATE account SET cash=? WHERE id=1",
            (float(value),)
        )


def get_starting_balance():
    with db_connection() as conn:
        row = conn.execute(
            "SELECT starting_balance FROM account_meta WHERE id=1"
        ).fetchone()
        return float(row["starting_balance"]) if row else DEFAULTS["starting_balance"]


def get_positions():
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM positions ORDER BY opened_at DESC"
        ).fetchall()
        return [dict(row) for row in rows]


def get_trades():
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM trades ORDER BY timestamp DESC"
        ).fetchall()
        return [dict(row) for row in rows]


def get_cooldown(token_address):
    with db_connection() as conn:
        row = conn.execute(
            "SELECT expires_at FROM cooldowns WHERE token_address=?",
            (token_address,)
        ).fetchone()

        if not row:
            return False

        if float(row["expires_at"]) <= time.time():
            conn.execute(
                "DELETE FROM cooldowns WHERE token_address=?",
                (token_address,)
            )
            return False

        return True


def reset_account(balance):
    with db_connection() as conn:
        conn.execute("DELETE FROM positions")
        conn.execute("DELETE FROM trades")
        conn.execute("DELETE FROM cooldowns")
        conn.execute(
            "UPDATE account SET cash=? WHERE id=1",
            (float(balance),)
        )
        conn.execute(
            "UPDATE account_meta SET starting_balance=? WHERE id=1",
            (float(balance),)
        )


init_db()

# ============================================================
# DATA HELPERS
# ============================================================

def safe_float(value, default=0.0):
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def utc_time(timestamp):
    if not timestamp:
        return "Never"
    return datetime.fromtimestamp(
        timestamp, timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S UTC")


def get_pair_data(token_address):
    try:
        response = requests.get(
            DEX_PAIRS_URL.format(token_address),
            timeout=10
        )

        if response.status_code != 200:
            return None

        pairs = response.json()

        if not isinstance(pairs, list) or not pairs:
            return None

        solana_pairs = [
            pair for pair in pairs
            if pair.get("chainId") == "solana"
        ]

        if not solana_pairs:
            return None

        solana_pairs.sort(
            key=lambda p: safe_float(
                (p.get("liquidity") or {}).get("usd")
            ),
            reverse=True
        )

        return solana_pairs[0]

    except Exception:
        return None


def parse_token(pair):
    if not pair:
        return None

    base = pair.get("baseToken") or {}
    volume = pair.get("volume") or {}
    txns = pair.get("txns") or {}
    m5 = txns.get("m5") or {}
    liquidity = pair.get("liquidity") or {}
    price_change = pair.get("priceChange") or {}

    buys = safe_float(m5.get("buys"))
    sells = safe_float(m5.get("sells"))
    total_transactions = buys + sells

    buy_ratio = (
        (buys / total_transactions) * 100
        if total_transactions > 0
        else 0
    )

    return {
        "address": base.get("address", ""),
        "symbol": base.get("symbol", "UNKNOWN"),
        "price": safe_float(pair.get("priceUsd")),
        "liquidity": safe_float(liquidity.get("usd")),
        "volume": safe_float(volume.get("m5")),
        "transactions": int(total_transactions),
        "buys": int(buys),
        "sells": int(sells),
        "buy_ratio": buy_ratio,
        "price_change": safe_float(price_change.get("m5")),
        "pair_url": pair.get("url", ""),
    }


# ============================================================
# TOKEN DISCOVERY
# ============================================================

def discover_tokens(heartbeat=None):
    addresses = set()
    errors = []

    sources = [
        ("profiles", DEX_PROFILE_URL),
        ("boosts", DEX_BOOST_URL),
    ]

    for source_name, url in sources:
        try:
            response = requests.get(url, timeout=10)

            if response.status_code != 200:
                errors.append(
                    f"{source_name}: HTTP {response.status_code}"
                )
                continue

            data = response.json()

            if isinstance(data, list):
                for item in data:
                    if item.get("chainId") == "solana":
                        address = item.get("tokenAddress")
                        if address:
                            addresses.add(address)

        except Exception as exc:
            errors.append(f"{source_name}: {str(exc)[:100]}")

    tokens = []

    # Limit requests per scan to avoid excessive API calls.
    for index, address in enumerate(list(addresses)[:40]):
        if heartbeat:
            heartbeat()

        pair = get_pair_data(address)
        token = parse_token(pair)

        if token and token["address"] and token["price"] > 0:
            tokens.append(token)

        if index % 5 == 0:
            time.sleep(0.1)

    return tokens, errors


# ============================================================
# DISPLAY SCORE
# ============================================================

def score_token(token):
    """
    Score is calculated from liquidity, volume, transactions,
    buy ratio, and short-term price movement.

    This score is used as an actual minimum-score buying filter.
    """

    liquidity_score = min(
        token["liquidity"] / 50000 * 25,
        25
    )

    volume_score = min(
        token["volume"] / 10000 * 25,
        25
    )

    transaction_score = min(
        token["transactions"] / 30 * 15,
        15
    )

    buy_ratio_score = min(
        token["buy_ratio"] / 100 * 20,
        20
    )

    change = token["price_change"]

    # Give the highest momentum score to moderate positive movement.
    if change <= 0:
        momentum_score = max(0, 7.5 + change * 0.5)
    elif change <= 10:
        momentum_score = 7.5 + change * 0.75
    else:
        momentum_score = max(0, 15 - (change - 10) * 0.75)

    momentum_score = min(momentum_score, 15)

    total = (
        liquidity_score
        + volume_score
        + transaction_score
        + buy_ratio_score
        + momentum_score
    )

    return round(max(0, min(total, 100)), 1)


# ============================================================
# FILTERS
# ============================================================

def rejection_reasons(token, settings, score):
    reasons = []

    if token["liquidity"] < settings["min_liquidity"]:
        reasons.append(
            f"Liquidity too low (${token['liquidity']:,.0f})"
        )

    if token["volume"] < settings["min_volume"]:
        reasons.append(
            f"5m volume too low (${token['volume']:,.0f})"
        )

    if token["transactions"] < settings["min_transactions"]:
        reasons.append(
            f"Transactions too low ({token['transactions']})"
        )

    if token["buy_ratio"] < settings["min_buy_ratio"]:
        reasons.append(
            f"Buy ratio too low ({token['buy_ratio']:.1f}%)"
        )

    # Existing price movement filter.
    if token["price_change"] > 15:
        reasons.append("5m price increase too high")

    if token["price_change"] < -10:
        reasons.append("5m price decrease too large")

    # IMPORTANT: Display Score is a real buying filter.
    if score < settings["min_score"]:
        reasons.append(
            f"Score too low ({score}/100; minimum "
            f"{settings['min_score']})"
        )

    return reasons


# ============================================================
# PAPER TRADING
# ============================================================

def get_open_position_count():
    with db_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM positions"
        ).fetchone()
        return int(row["total"])


def paper_buy(token, settings, score):
    address = token["address"]

    if get_open_position_count() >= settings["max_positions"]:
        return False, "Maximum open positions reached"

    if get_cooldown(address):
        return False, "Token is in cooldown"

    with db_connection() as conn:
        existing = conn.execute(
            "SELECT id FROM positions WHERE token_address=?",
            (address,)
        ).fetchone()

        if existing:
            return False, "Already holding this token"

        cash_row = conn.execute(
            "SELECT cash FROM account WHERE id=1"
        ).fetchone()

        cash = float(cash_row["cash"])

        amount = float(settings["trade_amount"])
        costs = amount * (
            settings["fee_percent"] + settings["slippage_percent"]
        ) / 100

        total_cost = amount + costs

        if cash < total_cost:
            return False, "Not enough virtual cash"

        price = token["price"]

        if price <= 0:
            return False, "Invalid token price"

        quantity = amount / price
        invested = total_cost

        conn.execute(
            "UPDATE account SET cash=? WHERE id=1",
            (cash - total_cost,)
        )

        conn.execute("""
            INSERT INTO positions (
                token_address, symbol, quantity, invested,
                entry_price, current_price, score, opened_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            address,
            token["symbol"],
            quantity,
            invested,
            price,
            price,
            score,
            time.time()
        ))

        conn.execute("""
            INSERT INTO trades (
                token_address, symbol, side, price,
                quantity, amount, pnl, reason, timestamp
            )
            VALUES (?, ?, 'BUY', ?, ?, ?, 0, ?, ?)
        """, (
            address,
            token["symbol"],
            price,
            quantity,
            total_cost,
            f"Score {score}/100",
            time.time()
        ))

    return True, "Paper buy completed"


def paper_sell(position, current_price, settings, reason):
    quantity = float(position["quantity"])
    invested = float(position["invested"])

    gross_proceeds = quantity * current_price

    costs = gross_proceeds * (
        settings["fee_percent"] + settings["slippage_percent"]
    ) / 100

    net_proceeds = gross_proceeds - costs
    pnl = net_proceeds - invested

    with db_connection() as conn:
        cash_row = conn.execute(
            "SELECT cash FROM account WHERE id=1"
        ).fetchone()

        cash = float(cash_row["cash"])

        conn.execute(
            "UPDATE account SET cash=? WHERE id=1",
            (cash + net_proceeds,)
        )

        conn.execute(
            "DELETE FROM positions WHERE id=?",
            (position["id"],)
        )

        cooldown_expiry = (
            time.time() + settings["cooldown_hours"] * 3600
        )

        conn.execute("""
            INSERT OR REPLACE INTO cooldowns (
                token_address, expires_at
            )
            VALUES (?, ?)
        """, (
            position["token_address"],
            cooldown_expiry
        ))

        conn.execute("""
            INSERT INTO trades (
                token_address, symbol, side, price,
                quantity, amount, pnl, reason, timestamp
            )
            VALUES (?, ?, 'SELL', ?, ?, ?, ?, ?, ?)
        """, (
            position["token_address"],
            position["symbol"],
            current_price,
            quantity,
            net_proceeds,
            pnl,
            reason,
            time.time()
        ))

    return pnl


# ============================================================
# P/L AND ACCOUNT METRICS
# ============================================================

def calculate_metrics(settings):
    cash = get_cash()
    starting_balance = get_starting_balance()
    positions = get_positions()
    trades = get_trades()

    realized_pnl = sum(
        float(t["pnl"])
        for t in trades
        if t["side"] == "SELL"
    )

    gross_market_value = 0.0
    estimated_exit_costs = 0.0
    unrealized_pnl = 0.0

    for position in positions:
        market_value = (
            float(position["quantity"])
            * float(position["current_price"])
        )

        exit_costs = market_value * (
            settings["fee_percent"] + settings["slippage_percent"]
        ) / 100

        net_market_value = market_value - exit_costs

        gross_market_value += market_value
        estimated_exit_costs += exit_costs

        unrealized_pnl += (
            net_market_value - float(position["invested"])
        )

    estimated_equity = (
        cash + gross_market_value - estimated_exit_costs
    )

    total_pnl = realized_pnl + unrealized_pnl

    pnl_percent = (
        (total_pnl / starting_balance) * 100
        if starting_balance > 0
        else 0
    )

    closed_trades = [
        t for t in trades if t["side"] == "SELL"
    ]

    wins = [
        t for t in closed_trades
        if float(t["pnl"]) > 0
    ]

    win_rate = (
        len(wins) / len(closed_trades) * 100
        if closed_trades
        else 0
    )

    return {
        "cash": cash,
        "starting_balance": starting_balance,
        "market_value": gross_market_value,
        "estimated_equity": estimated_equity,
        "realized_pnl": realized_pnl,
        "unrealized_pnl": unrealized_pnl,
        "total_pnl": total_pnl,
        "pnl_percent": pnl_percent,
        "open_positions": len(positions),
        "closed_trades": len(closed_trades),
        "win_rate": win_rate,
    }


def daily_loss_hit(settings):
    today_start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp()

    with db_connection() as conn:
        row = conn.execute("""
            SELECT COALESCE(SUM(pnl), 0) AS pnl
            FROM trades
            WHERE side='SELL' AND timestamp >= ?
        """, (today_start,)).fetchone()

    realized_today = float(row["pnl"])

    unrealized_today = 0.0

    for position in get_positions():
        market_value = (
            float(position["quantity"])
            * float(position["current_price"])
        )

        exit_costs = market_value * (
            settings["fee_percent"] + settings["slippage_percent"]
        ) / 100

        unrealized_today += (
            market_value
            - exit_costs
            - float(position["invested"])
        )

    total_today = realized_today + unrealized_today

    return total_today <= -abs(settings["daily_loss_limit"])


# ============================================================
# UPDATE OPEN POSITIONS
# ============================================================

def update_positions(settings, heartbeat=None):
    results = []

    for position in get_positions():
        if heartbeat:
            heartbeat()

        pair = get_pair_data(position["token_address"])
        token = parse_token(pair)

        if not token or token["price"] <= 0:
            results.append(
                f"{position['symbol']}: unable to refresh price"
            )
            continue

        current_price = token["price"]

        with db_connection() as conn:
            conn.execute("""
                UPDATE positions
                SET current_price=?
                WHERE id=?
            """, (
                current_price,
                position["id"]
            ))

        entry_price = float(position["entry_price"])

        change_percent = (
            (current_price - entry_price) / entry_price
        ) * 100 if entry_price > 0 else 0

        if change_percent >= settings["take_profit"]:
            pnl = paper_sell(
                position,
                current_price,
                settings,
                "Take profit"
            )
            results.append(
                f"{position['symbol']}: take profit, P/L ${pnl:.2f}"
            )

        elif change_percent <= -abs(settings["stop_loss"]):
            pnl = paper_sell(
                position,
                current_price,
                settings,
                "Stop loss"
            )
            results.append(
                f"{position['symbol']}: stop loss, P/L ${pnl:.2f}"
            )

    return results


# ============================================================
# SCAN ENGINE
# ============================================================

def run_scan(settings, heartbeat=None):
    result = {
        "found": 0,
        "passed": 0,
        "bought": 0,
        "rejected": 0,
        "rejections": [],
        "buys": [],
        "position_updates": [],
        "errors": [],
        "message": "",
    }

    try:
        result["position_updates"] = update_positions(
            settings, heartbeat
        )

        tokens, errors = discover_tokens(heartbeat)

        result["errors"] = errors
        result["found"] = len(tokens)

        loss_limit_hit = daily_loss_hit(settings)

        for token in tokens:
            if heartbeat:
                heartbeat()

            score = score_token(token)
            reasons = rejection_reasons(
                token, settings, score
            )

            token_row = {
                "Symbol": token["symbol"],
                "Score": score,
                "Liquidity": token["liquidity"],
                "5m Volume": token["volume"],
                "Transactions": token["transactions"],
                "Buy Ratio": token["buy_ratio"],
                "5m Change %": token["price_change"],
                "Result": "",
                "Reason": "",
            }

            if reasons:
                token_row["Result"] = "REJECTED"
                token_row["Reason"] = "; ".join(reasons)
                result["rejected"] += 1
                result["rejections"].append(token_row)
                continue

            result["passed"] += 1

            if loss_limit_hit:
                token_row["Result"] = "NOT BOUGHT"
                token_row["Reason"] = "Daily loss limit reached"
                result["rejections"].append(token_row)
                continue

            success, message = paper_buy(
                token, settings, score
            )

            if success:
                result["bought"] += 1
                result["buys"].append(
                    f"{token['symbol']} bought | Score {score}/100"
                )
                token_row["Result"] = "BOUGHT"
                token_row["Reason"] = message
            else:
                token_row["Result"] = "NOT BOUGHT"
                token_row["Reason"] = message
                result["rejections"].append(token_row)

        result["message"] = (
            f"Scan complete: {result['found']} found, "
            f"{result['passed']} passed, "
            f"{result['bought']} bought."
        )

    except Exception as exc:
        result["errors"].append(str(exc))
        result["message"] = f"Scan error: {str(exc)}"

    return result


# ============================================================
# BOT CONTROLLER
# ============================================================

class BotController:

    def __init__(self):
        self.lock = threading.RLock()
        self.running = False
        self.thread = None
        self.stop_event = threading.Event()

        self.settings = DEFAULTS.copy()

        self.last_scan_started = None
        self.last_scan_completed = None
        self.last_heartbeat = None
        self.next_scan_at = None

        self.last_result = None
        self.last_error = None

    def heartbeat(self):
        with self.lock:
            self.last_heartbeat = time.time()

    def snapshot(self):
        with self.lock:
            return {
                "running": self.running,
                "last_scan_started": self.last_scan_started,
                "last_scan_completed": self.last_scan_completed,
                "last_heartbeat": self.last_heartbeat,
                "next_scan_at": self.next_scan_at,
                "last_result": self.last_result,
                "last_error": self.last_error,
                "settings": self.settings.copy(),
            }

    def apply_settings(self, settings):
        with self.lock:
            self.settings = settings.copy()

    def start(self, settings):
        with self.lock:
            if self.running:
                return

            self.settings = settings.copy()
            self.running = True
            self.last_error = None
            self.stop_event.clear()

            self.thread = threading.Thread(
                target=self.loop,
                daemon=True
            )
            self.thread.start()

    def stop(self):
        with self.lock:
            self.running = False
            self.stop_event.set()
            self.next_scan_at = None

    def loop(self):
        while not self.stop_event.is_set():

            with self.lock:
                if not self.running:
                    break

                settings = self.settings.copy()
                self.last_scan_started = time.time()
                self.last_heartbeat = time.time()

            try:
                result = run_scan(
                    settings,
                    heartbeat=self.heartbeat
                )

                with self.lock:
                    self.last_scan_completed = time.time()
                    self.last_heartbeat = time.time()
                    self.last_result = result
                    self.last_error = None

            except Exception as exc:
                with self.lock:
                    self.last_error = str(exc)
                    self.last_scan_completed = time.time()
                    self.last_heartbeat = time.time()

            with self.lock:
                if not self.running:
                    break

                delay = max(
                    5,
                    int(self.settings["scan_seconds"])
                )

                self.next_scan_at = time.time() + delay

            # Wait in small intervals so STOP responds quickly.
            for _ in range(delay):
                if self.stop_event.is_set():
                    break

                self.heartbeat()
                self.stop_event.wait(1)

        with self.lock:
            self.running = False
            self.next_scan_at = None


# ============================================================
# STREAMLIT SESSION CONTROLLER
# ============================================================

if "bot_controller" not in st.session_state:
    st.session_state.bot_controller = BotController()

bot = st.session_state.bot_controller

# ============================================================
# SIDEBAR SETTINGS
# ============================================================

st.sidebar.title("⚙️ Bot Settings")

st.sidebar.caption(
    "Changes take effect when you press APPLY SETTINGS."
)

starting_balance = st.sidebar.number_input(
    "Starting virtual balance ($)",
    min_value=100.0,
    max_value=100000.0,
    value=float(get_starting_balance()),
    step=100.0
)

trade_amount = st.sidebar.number_input(
    "Trade amount ($)",
    min_value=5.0,
    max_value=10000.0,
    value=float(DEFAULTS["trade_amount"]),
    step=5.0
)

max_positions = st.sidebar.number_input(
    "Maximum open positions",
    min_value=1,
    max_value=20,
    value=int(DEFAULTS["max_positions"]),
    step=1
)

take_profit = st.sidebar.number_input(
    "Take profit (%)",
    min_value=1.0,
    max_value=500.0,
    value=float(DEFAULTS["take_profit"]),
    step=1.0
)

stop_loss = st.sidebar.number_input(
    "Stop loss (%)",
    min_value=1.0,
    max_value=100.0,
    value=float(DEFAULTS["stop_loss"]),
    step=1.0
)

daily_loss_limit = st.sidebar.number_input(
    "Daily loss limit ($)",
    min_value=1.0,
    max_value=10000.0,
    value=float(DEFAULTS["daily_loss_limit"]),
    step=5.0
)

cooldown_hours = st.sidebar.number_input(
    "Cooldown (hours)",
    min_value=0,
    max_value=720,
    value=int(DEFAULTS["cooldown_hours"]),
    step=1
)

st.sidebar.divider()
st.sidebar.subheader("Token Filters")

min_liquidity = st.sidebar.number_input(
    "Minimum liquidity ($)",
    min_value=0.0,
    value=float(DEFAULTS["min_liquidity"]),
    step=1000.0
)

min_volume = st.sidebar.number_input(
    "Minimum 5m volume ($)",
    min_value=0.0,
    value=float(DEFAULTS["min_volume"]),
    step=500.0
)

min_transactions = st.sidebar.number_input(
    "Minimum 5m transactions",
    min_value=0,
    value=int(DEFAULTS["min_transactions"]),
    step=1
)

min_buy_ratio = st.sidebar.slider(
    "Minimum buy ratio (%)",
    min_value=0,
    max_value=100,
    value=int(DEFAULTS["min_buy_ratio"])
)

min_score = st.sidebar.slider(
    "Minimum Display Score",
    min_value=0,
    max_value=100,
    value=int(DEFAULTS["min_score"]),
    help="Tokens below this score will NOT be purchased."
)

st.sidebar.divider()
st.sidebar.subheader("Scanner")

scan_seconds = st.sidebar.number_input(
    "Scan interval (seconds)",
    min_value=5,
    max_value=300,
    value=int(DEFAULTS["scan_seconds"]),
    step=5
)

fee_percent = st.sidebar.number_input(
    "Estimated fee (%)",
    min_value=0.0,
    max_value=5.0,
    value=float(DEFAULTS["fee_percent"]),
    step=0.1
)

slippage_percent = st.sidebar.number_input(
    "Estimated slippage (%)",
    min_value=0.0,
    max_value=20.0,
    value=float(DEFAULTS["slippage_percent"]),
    step=0.1
)

settings = {
    "starting_balance": starting_balance,
    "trade_amount": trade_amount,
    "max_positions": int(max_positions),
    "take_profit": take_profit,
    "stop_loss": stop_loss,
    "daily_loss_limit": daily_loss_limit,
    "cooldown_hours": int(cooldown_hours),
    "min_liquidity": min_liquidity,
    "min_volume": min_volume,
    "min_transactions": int(min_transactions),
    "min_buy_ratio": int(min_buy_ratio),
    "min_score": int(min_score),
    "scan_seconds": int(scan_seconds),
    "fee_percent": fee_percent,
    "slippage_percent": slippage_percent,
}

# ============================================================
# HEADER AND CONTROLS
# ============================================================

st.title("🤖 Solana Memecoin Paper Trading Bot")

st.caption(
    "Simulated trading dashboard — no real cryptocurrency transactions."
)

snapshot = bot.snapshot()

status_col, scan_col, next_col = st.columns(3)

with status_col:
    if not snapshot["running"]:
        st.error("🔴 BOT STOPPED")
    elif (
        snapshot["last_heartbeat"]
        and time.time() - snapshot["last_heartbeat"] > 90
    ):
        st.warning("🟠 BOT NOT RESPONDING")
    else:
        st.success("🟢 BOT RUNNING")

with scan_col:
    st.metric(
        "Last completed scan",
        utc_time(snapshot["last_scan_completed"])
    )

with next_col:
    if snapshot["next_scan_at"] and snapshot["running"]:
        seconds_left = max(
            0,
            int(snapshot["next_scan_at"] - time.time())
        )
        st.metric("Next scan in", f"{seconds_left}s")
    else:
        st.metric("Next scan in", "—")

run_col, stop_col, apply_col = st.columns(3)

with run_col:
    if st.button(
        "▶ RUN BOT",
        type="primary",
        use_container_width=True,
        disabled=snapshot["running"]
    ):
        bot.start(settings)
        st.rerun()

with stop_col:
    if st.button(
        "⏹ STOP BOT",
        use_container_width=True,
        disabled=not snapshot["running"]
    ):
        bot.stop()
        st.rerun()

with apply_col:
    if st.button(
        "Apply Settings",
        use_container_width=True
    ):
        bot.apply_settings(settings)
        st.success("Settings applied.")

st.divider()

# ============================================================
# PERFORMANCE DASHBOARD
# ============================================================

metrics = calculate_metrics(settings)

st.subheader("📊 Performance")

pnl_color = (
    "normal"
)

pnl_col1, pnl_col2, pnl_col3, pnl_col4 = st.columns(4)

with pnl_col1:
    st.metric(
        "Total P/L",
        f"${metrics['total_pnl']:+,.2f}",
        f"{metrics['pnl_percent']:+.2f}%"
    )

with pnl_col2:
    st.metric(
        "Realized P/L",
        f"${metrics['realized_pnl']:+,.2f}"
    )

with pnl_col3:
    st.metric(
        "Unrealized P/L",
        f"${metrics['unrealized_pnl']:+,.2f}"
    )

with pnl_col4:
    st.metric(
        "Estimated equity",
        f"${metrics['estimated_equity']:,.2f}"
    )

cash_col, market_col, positions_col, win_col = st.columns(4)

with cash_col:
    st.metric(
        "Virtual cash",
        f"${metrics['cash']:,.2f}"
    )

with market_col:
    st.metric(
        "Open position value",
        f"${metrics['market_value']:,.2f}"
    )

with positions_col:
    st.metric(
        "Open positions",
        metrics["open_positions"]
    )

with win_col:
    st.metric(
        "Win rate",
        f"{metrics['win_rate']:.1f}%"
    )

st.caption(
    "Estimated equity includes estimated exit fees and slippage. "
    "Unrealized P/L changes as token prices update."
)

st.divider()

# ============================================================
# SCAN RESULTS
# ============================================================

snapshot = bot.snapshot()
last_result = snapshot["last_result"]

st.subheader("🔎 Scanner Results")

if last_result:
    a, b, c, d = st.columns(4)

    a.metric("Tokens found", last_result["found"])
    b.metric("Passed filters", last_result["passed"])
    c.metric("Paper buys", last_result["bought"])
    d.metric("Rejected", last_result["rejected"])

    st.info(last_result["message"])

    if last_result["buys"]:
        st.success("Recent paper buys")
        for item in last_result["buys"]:
            st.write("•", item)

    if last_result["position_updates"]:
        st.write("Position updates")
        for item in last_result["position_updates"]:
            st.write("•", item)

    if last_result["rejections"]:
        st.subheader("Rejected / Not Bought Tokens")

        rejected_df = pd.DataFrame(
            last_result["rejections"]
        )

        st.dataframe(
            rejected_df,
            use_container_width=True,
            hide_index=True
        )

    if last_result["errors"]:
        with st.expander("Scanner warnings"):
            for error in last_result["errors"]:
                st.warning(error)

else:
    st.info(
        "No scan has completed yet. Press RUN BOT to start."
    )

if snapshot["last_error"]:
    st.error(snapshot["last_error"])

st.divider()

# ============================================================
# OPEN POSITIONS
# ============================================================

st.subheader("📈 Open Positions")

positions = get_positions()

if positions:
    position_rows = []

    for position in positions:
        entry = float(position["entry_price"])
        current = float(position["current_price"])
        quantity = float(position["quantity"])

        market_value = current * quantity

        change = (
            ((current - entry) / entry) * 100
            if entry > 0
            else 0
        )

        estimated_costs = market_value * (
            settings["fee_percent"] + settings["slippage_percent"]
        ) / 100

        estimated_pnl = (
            market_value
            - estimated_costs
            - float(position["invested"])
        )

        position_rows.append({
            "Token": position["symbol"],
            "Entry Price": entry,
            "Current Price": current,
            "Change %": change,
            "Estimated P/L": estimated_pnl,
            "Score": position["score"],
            "Invested": position["invested"],
            "Opened": utc_time(position["opened_at"]),
        })

    st.dataframe(
        pd.DataFrame(position_rows),
        use_container_width=True,
        hide_index=True
    )

else:
    st.info("No open positions.")

st.divider()

# ============================================================
# TRADE HISTORY
# ============================================================

st.subheader("📜 Trade History")

trades = get_trades()

if trades:
    trade_rows = []

    for trade in trades:
        trade_rows.append({
            "Time": utc_time(trade["timestamp"]),
            "Token": trade["symbol"],
            "Side": trade["side"],
            "Price": trade["price"],
            "Quantity": trade["quantity"],
            "Amount": trade["amount"],
            "P/L": trade["pnl"],
            "Reason": trade["reason"],
        })

    st.dataframe(
        pd.DataFrame(trade_rows),
        use_container_width=True,
        hide_index=True
    )

else:
    st.info("No trades have been made yet.")

st.divider()

# ============================================================
# ACCOUNT RESET
# ============================================================

with st.expander("⚠️ Reset paper trading account"):
    st.warning(
        "This permanently clears the current virtual positions "
        "and trade history in this app's database."
    )

    confirm_reset = st.checkbox(
        "I understand that this will erase my paper trading history."
    )

    if st.button(
        "RESET PAPER ACCOUNT",
        disabled=not confirm_reset or snapshot["running"]
    ):
        reset_account(starting_balance)
        st.success("Paper account reset.")
        st.rerun()

st.divider()

# ============================================================
# ACTIVE SETTINGS
# ============================================================

with st.expander("View active bot settings"):
    active_settings = bot.snapshot()["settings"]

    st.json(active_settings)

st.caption(
    "Paper trading only. DexScreener data can be delayed or unavailable. "
    "Streamlit Cloud may sleep or restart, so this is not an "
    "always-on trading service. P/L is simulated and does not predict "
    "real trading results."
)

# ============================================================
# AUTO REFRESH
# ============================================================

if bot.snapshot()["running"]:
    time.sleep(3)
    st.rerun()
