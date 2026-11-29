
import streamlit as st
import requests
import sqlite3
import threading
import time
import pandas as pd
from datetime import datetime, timezone
from contextlib import contextmanager

# ============================================================
# APP CONFIG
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

PROFILE_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
BOOST_URL = "https://api.dexscreener.com/token-boosts/top/v1"
PAIRS_URL = "https://api.dexscreener.com/token-pairs/v1/solana/{}"


# ============================================================
# DATABASE AND AUTOMATIC MIGRATIONS
# ============================================================

@contextmanager
def db_connection():
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        yield conn
        conn.commit()
    finally:
        conn.close()


def add_missing_columns(conn, table, columns):
    existing = {
        row["name"]
        for row in conn.execute(
            f"PRAGMA table_info({table})"
        ).fetchall()
    }

    for name, definition in columns.items():
        if name not in existing:
            conn.execute(
                f"ALTER TABLE {table} ADD COLUMN {name} {definition}"
            )


def init_db():
    with db_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS account (
                id INTEGER PRIMARY KEY,
                cash REAL NOT NULL DEFAULT 1000
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS account_meta (
                id INTEGER PRIMARY KEY,
                starting_balance REAL NOT NULL DEFAULT 1000
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_address TEXT UNIQUE,
                symbol TEXT,
                quantity REAL DEFAULT 0,
                invested REAL DEFAULT 0,
                entry_price REAL DEFAULT 0,
                current_price REAL DEFAULT 0,
                score REAL DEFAULT 0,
                opened_at REAL DEFAULT 0
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_address TEXT,
                symbol TEXT,
                side TEXT,
                price REAL DEFAULT 0,
                quantity REAL DEFAULT 0,
                amount REAL DEFAULT 0,
                pnl REAL DEFAULT 0,
                reason TEXT,
                timestamp REAL DEFAULT 0
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS cooldowns (
                token_address TEXT PRIMARY KEY,
                expires_at REAL NOT NULL
            )
        """)

        # Upgrade older account tables.
        add_missing_columns(conn, "account", {
            "cash": "REAL DEFAULT 1000"
        })

        # Upgrade older position tables.
        add_missing_columns(conn, "positions", {
            "token_address": "TEXT",
            "symbol": "TEXT",
            "quantity": "REAL DEFAULT 0",
            "invested": "REAL DEFAULT 0",
            "entry_price": "REAL DEFAULT 0",
            "current_price": "REAL DEFAULT 0",
            "score": "REAL DEFAULT 0",
            "opened_at": "REAL DEFAULT 0",
        })

        # Upgrade older trade tables. This fixes the missing
        # 'side' column that caused the KeyError.
        add_missing_columns(conn, "trades", {
            "token_address": "TEXT",
            "symbol": "TEXT",
            "side": "TEXT",
            "price": "REAL DEFAULT 0",
            "quantity": "REAL DEFAULT 0",
            "amount": "REAL DEFAULT 0",
            "pnl": "REAL DEFAULT 0",
            "reason": "TEXT",
            "timestamp": "REAL DEFAULT 0",
        })

        # If an older version used another name for trade direction,
        # copy it into the new side column.
        trade_columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(trades)"
            ).fetchall()
        }

        for old_name in (
            "action",
            "type",
            "trade_type",
            "transaction_type"
        ):
            if old_name in trade_columns:
                conn.execute(f"""
                    UPDATE trades
                    SET side = UPPER({old_name})
                    WHERE side IS NULL OR side = ''
                """)
                break

        # Normalize common older trade labels.
        conn.execute("""
            UPDATE trades
            SET side = 'BUY'
            WHERE UPPER(COALESCE(side, '')) IN ('PURCHASE', 'BOUGHT')
        """)

        conn.execute("""
            UPDATE trades
            SET side = 'SELL'
            WHERE UPPER(COALESCE(side, '')) IN ('SOLD', 'SALE')
        """)

        conn.execute("""
            INSERT OR IGNORE INTO account (id, cash)
            VALUES (1, ?)
        """, (DEFAULTS["starting_balance"],))

        conn.execute("""
            INSERT OR IGNORE INTO account_meta (id, starting_balance)
            VALUES (1, ?)
        """, (DEFAULTS["starting_balance"],))


init_db()


# ============================================================
# DATABASE HELPERS
# ============================================================

def get_cash():
    with db_connection() as conn:
        row = conn.execute(
            "SELECT cash FROM account WHERE id=1"
        ).fetchone()
        return float(row["cash"]) if row else 0.0


def get_starting_balance():
    with db_connection() as conn:
        row = conn.execute(
            "SELECT starting_balance FROM account_meta WHERE id=1"
        ).fetchone()
        return float(row["starting_balance"]) if row else 1000.0


def get_positions():
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM positions ORDER BY opened_at DESC"
        ).fetchall()
        return [dict(row) for row in rows]


def get_trades():
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM trades ORDER BY timestamp DESC, id DESC"
        ).fetchall()
        return [dict(row) for row in rows]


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


def get_open_position_count():
    with db_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM positions"
        ).fetchone()
        return int(row["total"])


def is_in_cooldown(address):
    with db_connection() as conn:
        row = conn.execute(
            "SELECT expires_at FROM cooldowns WHERE token_address=?",
            (address,)
        ).fetchone()

        if not row:
            return False

        if float(row["expires_at"] or 0) <= time.time():
            conn.execute(
                "DELETE FROM cooldowns WHERE token_address=?",
                (address,)
            )
            return False

        return True


# ============================================================
# GENERAL HELPERS
# ============================================================

def number(value, default=0.0):
    try:
        return float(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def utc_label(timestamp):
    if not timestamp:
        return "Never"

    return datetime.fromtimestamp(
        timestamp, timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S UTC")


# ============================================================
# DEXSCREENER DATA
# ============================================================

def fetch_pair(address):
    try:
        response = requests.get(
            PAIRS_URL.format(address),
            timeout=12
        )

        if response.status_code != 200:
            return None

        pairs = response.json()

        if not isinstance(pairs, list):
            return None

        pairs = [
            p for p in pairs
            if p.get("chainId") == "solana"
        ]

        if not pairs:
            return None

        pairs.sort(
            key=lambda p: number(
                (p.get("liquidity") or {}).get("usd")
            ),
            reverse=True
        )

        return pairs[0]

    except Exception:
        return None


def parse_pair(pair):
    if not pair:
        return None

    base = pair.get("baseToken") or {}
    volume = pair.get("volume") or {}
    txns = pair.get("txns") or {}
    m5 = txns.get("m5") or {}
    liquidity = pair.get("liquidity") or {}
    price_change = pair.get("priceChange") or {}

    buys = number(m5.get("buys"))
    sells = number(m5.get("sells"))
    total = buys + sells

    buy_ratio = buys / total * 100 if total else 0

    return {
        "address": base.get("address", ""),
        "symbol": base.get("symbol", "UNKNOWN"),
        "price": number(pair.get("priceUsd")),
        "liquidity": number(liquidity.get("usd")),
        "volume": number(volume.get("m5")),
        "transactions": int(total),
        "buy_ratio": buy_ratio,
        "price_change": number(price_change.get("m5")),
        "url": pair.get("url", ""),
    }


def discover_tokens(heartbeat=None):
    addresses = set()
    errors = []

    for label, url in (
        ("Token profiles", PROFILE_URL),
        ("Top boosts", BOOST_URL),
    ):
        try:
            response = requests.get(url, timeout=12)

            if response.status_code != 200:
                errors.append(
                    f"{label}: HTTP {response.status_code}"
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
            errors.append(f"{label}: {str(exc)[:120]}")

    tokens = []

    for address in list(addresses)[:40]:
        if heartbeat:
            heartbeat()

        pair = fetch_pair(address)
        token = parse_pair(pair)

        if token and token["address"] and token["price"] > 0:
            tokens.append(token)

    return tokens, errors


# ============================================================
# DISPLAY SCORE
# ============================================================

def score_token(token):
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

    if change <= 0:
        momentum_score = max(0, 7.5 + change * 0.5)
    elif change <= 10:
        momentum_score = 7.5 + change * 0.75
    else:
        momentum_score = max(0, 15 - (change - 10) * 0.75)

    momentum_score = min(momentum_score, 15)

    score = (
        liquidity_score
        + volume_score
        + transaction_score
        + buy_ratio_score
        + momentum_score
    )

    return round(max(0, min(score, 100)), 1)


# ============================================================
# FILTERS
# ============================================================

def rejection_reasons(token, settings, score):
    reasons = []

    if token["liquidity"] < settings["min_liquidity"]:
        reasons.append(
            f"Liquidity ${token['liquidity']:,.0f} "
            f"is below ${settings['min_liquidity']:,.0f}"
        )

    if token["volume"] < settings["min_volume"]:
        reasons.append(
            f"5m volume ${token['volume']:,.0f} "
            f"is below ${settings['min_volume']:,.0f}"
        )

    if token["transactions"] < settings["min_transactions"]:
        reasons.append(
            f"Transactions {token['transactions']} "
            f"is below {settings['min_transactions']}"
        )

    if token["buy_ratio"] < settings["min_buy_ratio"]:
        reasons.append(
            f"Buy ratio {token['buy_ratio']:.1f}% "
            f"is below {settings['min_buy_ratio']}%"
        )

    if token["price_change"] > 15:
        reasons.append("5m price increase is above 15%")

    if token["price_change"] < -10:
        reasons.append("5m price decrease is below -10%")

    # REAL DISPLAY SCORE FILTER:
    if score < settings["min_score"]:
        reasons.append(
            f"Display Score {score}/100 is below "
            f"the minimum {settings['min_score']}/100"
        )

    return reasons


# ============================================================
# PAPER BUY AND SELL
# ============================================================

def paper_buy(token, settings, score):
    address = token["address"]

    if get_open_position_count() >= settings["max_positions"]:
        return False, "Maximum open positions reached"

    if is_in_cooldown(address):
        return False, "Token is in cooldown"

    with db_connection() as conn:
        existing = conn.execute(
            "SELECT id FROM positions WHERE token_address=?",
            (address,)
        ).fetchone()

        if existing:
            return False, "Already holding this token"

        row = conn.execute(
            "SELECT cash FROM account WHERE id=1"
        ).fetchone()

        cash = float(row["cash"])

        amount = float(settings["trade_amount"])
        cost_percent = (
            settings["fee_percent"]
            + settings["slippage_percent"]
        ) / 100

        total_cost = amount * (1 + cost_percent)

        if cash < total_cost:
            return False, "Not enough virtual cash"

        price = token["price"]

        if price <= 0:
            return False, "Invalid token price"

        quantity = amount / price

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
            total_cost,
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
            f"Paper buy | Display Score {score}/100",
            time.time()
        ))

    return True, "Paper buy completed"


def paper_sell(position, current_price, settings, reason):
    quantity = float(position["quantity"])
    invested = float(position["invested"])

    gross = quantity * current_price

    cost_percent = (
        settings["fee_percent"]
        + settings["slippage_percent"]
    ) / 100

    exit_costs = gross * cost_percent
    proceeds = gross - exit_costs
    pnl = proceeds - invested

    with db_connection() as conn:
        row = conn.execute(
            "SELECT cash FROM account WHERE id=1"
        ).fetchone()

        cash = float(row["cash"])

        conn.execute(
            "UPDATE account SET cash=? WHERE id=1",
            (cash + proceeds,)
        )

        conn.execute(
            "DELETE FROM positions WHERE id=?",
            (position["id"],)
        )

        conn.execute("""
            INSERT OR REPLACE INTO cooldowns (
                token_address, expires_at
            )
            VALUES (?, ?)
        """, (
            position["token_address"],
            time.time() + settings["cooldown_hours"] * 3600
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
            proceeds,
            pnl,
            reason,
            time.time()
        ))

    return pnl


# ============================================================
# POSITION UPDATES
# ============================================================

def update_positions(settings, heartbeat=None):
    messages = []

    for position in get_positions():
        if heartbeat:
            heartbeat()

        pair = fetch_pair(position["token_address"])
        token = parse_pair(pair)

        if not token or token["price"] <= 0:
            messages.append(
                f"{position['symbol']}: price unavailable"
            )
            continue

        current_price = token["price"]

        with db_connection() as conn:
            conn.execute("""
                UPDATE positions
                SET current_price=?
                WHERE id=?
            """, (current_price, position["id"]))

        entry = float(position["entry_price"])

        change = (
            (current_price - entry) / entry * 100
            if entry > 0 else 0
        )

        if change >= settings["take_profit"]:
            pnl = paper_sell(
                position,
                current_price,
                settings,
                "Take profit"
            )
            messages.append(
                f"{position['symbol']}: take profit, P/L ${pnl:+.2f}"
            )

        elif change <= -abs(settings["stop_loss"]):
            pnl = paper_sell(
                position,
                current_price,
                settings,
                "Stop loss"
            )
            messages.append(
                f"{position['symbol']}: stop loss, P/L ${pnl:+.2f}"
            )

    return messages


# ============================================================
# P/L CALCULATIONS
# ============================================================

def calculate_metrics(settings):
    cash = get_cash()
    starting = get_starting_balance()
    positions = get_positions()
    trades = get_trades()

    realized = sum(
        number(t.get("pnl"))
        for t in trades
        if str(t.get("side") or "").upper() == "SELL"
    )

    market_value = 0.0
    exit_costs = 0.0
    unrealized = 0.0

    for p in positions:
        value = (
            number(p.get("quantity"))
            * number(p.get("current_price"))
        )

        costs = value * (
            settings["fee_percent"]
            + settings["slippage_percent"]
        ) / 100

        market_value += value
        exit_costs += costs
        unrealized += (
            value - costs - number(p.get("invested"))
        )

    equity = cash + market_value - exit_costs
    total_pnl = realized + unrealized

    pnl_percent = (
        total_pnl / starting * 100
        if starting > 0 else 0
    )

    closed = [
        t for t in trades
        if str(t.get("side") or "").upper() == "SELL"
    ]

    wins = [
        t for t in closed
        if number(t.get("pnl")) > 0
    ]

    win_rate = (
        len(wins) / len(closed) * 100
        if closed else 0
    )

    return {
        "cash": cash,
        "starting_balance": starting,
        "market_value": market_value,
        "equity": equity,
        "realized": realized,
        "unrealized": unrealized,
        "total_pnl": total_pnl,
        "pnl_percent": pnl_percent,
        "open_positions": len(positions),
        "closed_trades": len(closed),
        "win_rate": win_rate,
    }


def daily_loss_hit(settings):
    day_start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp()

    with db_connection() as conn:
        row = conn.execute("""
            SELECT COALESCE(SUM(pnl), 0) AS pnl
            FROM trades
            WHERE UPPER(COALESCE(side, ''))='SELL'
            AND timestamp >= ?
        """, (day_start,)).fetchone()

    realized_today = number(row["pnl"])
    unrealized_today = 0.0

    for p in get_positions():
        value = (
            number(p.get("quantity"))
            * number(p.get("current_price"))
        )

        costs = value * (
            settings["fee_percent"]
            + settings["slippage_percent"]
        ) / 100

        unrealized_today += (
            value - costs - number(p.get("invested"))
        )

    return (
        realized_today + unrealized_today
        <= -abs(settings["daily_loss_limit"])
    )


# ============================================================
# SCANNER
# ============================================================

def run_scan(settings, heartbeat=None):
    result = {
        "found": 0,
        "passed": 0,
        "bought": 0,
        "rejected": 0,
        "rows": [],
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

        loss_limit_reached = daily_loss_hit(settings)

        for token in tokens:
            if heartbeat:
                heartbeat()

            score = score_token(token)
            reasons = rejection_reasons(
                token, settings, score
            )

            row = {
                "Symbol": token["symbol"],
                "Score": score,
                "Liquidity": token["liquidity"],
                "5m Volume": token["volume"],
                "Transactions": token["transactions"],
                "Buy Ratio %": round(token["buy_ratio"], 1),
                "5m Change %": token["price_change"],
                "Result": "",
                "Reason": "",
            }

            if reasons:
                row["Result"] = "REJECTED"
                row["Reason"] = "; ".join(reasons)
                result["rejected"] += 1
                result["rows"].append(row)
                continue

            result["passed"] += 1

            if loss_limit_reached:
                row["Result"] = "NOT BOUGHT"
                row["Reason"] = "Daily loss limit reached"
                result["rows"].append(row)
                continue

            success, message = paper_buy(
                token, settings, score
            )

            if success:
                result["bought"] += 1
                result["buys"].append(
                    f"{token['symbol']} | Score {score}/100"
                )
                row["Result"] = "BOUGHT"
                row["Reason"] = message
            else:
                row["Result"] = "NOT BOUGHT"
                row["Reason"] = message

            result["rows"].append(row)

        result["message"] = (
            f"Scan complete: {result['found']} found, "
            f"{result['passed']} passed, "
            f"{result['bought']} bought."
        )

    except Exception as exc:
        result["errors"].append(str(exc))
        result["message"] = f"Scan failed: {str(exc)}"

    return result


# ============================================================
# BOT CONTROLLER
# ============================================================

class BotController:

    def __init__(self):
        self.lock = threading.RLock()
        self.running = False
        self.stop_event = threading.Event()
        self.thread = None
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

                current_settings = self.settings.copy()
                self.last_scan_started = time.time()
                self.last_heartbeat = time.time()

            try:
                result = run_scan(
                    current_settings,
                    heartbeat=self.heartbeat
                )

                with self.lock:
                    self.last_result = result
                    self.last_scan_completed = time.time()
                    self.last_heartbeat = time.time()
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

            for _ in range(delay):
                if self.stop_event.is_set():
                    break

                self.heartbeat()
                self.stop_event.wait(1)

        with self.lock:
            self.running = False
            self.next_scan_at = None


# ============================================================
# STREAMLIT CONTROLLER
# ============================================================

if "bot_controller" not in st.session_state:
    st.session_state.bot_controller = BotController()

bot = st.session_state.bot_controller


# ============================================================
# SIDEBAR SETTINGS
# ============================================================

st.sidebar.title("⚙️ Bot Settings")
st.sidebar.caption("Paper trading configuration")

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
    value=int(DEFAULTS["max_positions"])
)

take_profit = st.sidebar.number_input(
    "Take profit (%)",
    min_value=1.0,
    max_value=500.0,
    value=float(DEFAULTS["take_profit"])
)

stop_loss = st.sidebar.number_input(
    "Stop loss (%)",
    min_value=1.0,
    max_value=100.0,
    value=float(DEFAULTS["stop_loss"])
)

daily_loss_limit = st.sidebar.number_input(
    "Daily loss limit ($)",
    min_value=1.0,
    max_value=10000.0,
    value=float(DEFAULTS["daily_loss_limit"])
)

cooldown_hours = st.sidebar.number_input(
    "Cooldown (hours)",
    min_value=0,
    max_value=720,
    value=int(DEFAULTS["cooldown_hours"])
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
    value=int(DEFAULTS["min_transactions"])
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
    help="Tokens below this score cannot be purchased."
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
# HEADER AND BOT CONTROLS
# ============================================================

st.title("🤖 Solana Memecoin Paper Trading Bot")
st.caption(
    "Simulated trading only. No wallet connection or real transactions."
)

snapshot = bot.snapshot()

status_col, last_col, next_col = st.columns(3)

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

with last_col:
    st.metric(
        "Last completed scan",
        utc_label(snapshot["last_scan_completed"])
    )

with next_col:
    if snapshot["next_scan_at"] and snapshot["running"]:
        remaining = max(
            0,
            int(snapshot["next_scan_at"] - time.time())
        )
        st.metric("Next scan in", f"{remaining} seconds")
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
        st.success("Settings applied to the running bot.")

st.divider()


# ============================================================
# PERFORMANCE / P&L
# ============================================================

st.subheader("📊 Performance Dashboard")

metrics = calculate_metrics(settings)

p1, p2, p3, p4 = st.columns(4)

p1.metric(
    "Total P/L",
    f"${metrics['total_pnl']:+,.2f}",
    f"{metrics['pnl_percent']:+.2f}%"
)

p2.metric(
    "Realized P/L",
    f"${metrics['realized']:+,.2f}"
)

p3.metric(
    "Unrealized P/L",
    f"${metrics['unrealized']:+,.2f}"
)

p4.metric(
    "Estimated equity",
    f"${metrics['equity']:,.2f}"
)

p5, p6, p7, p8 = st.columns(4)

p5.metric("Virtual cash", f"${metrics['cash']:,.2f}")
p6.metric("Open position value", f"${metrics['market_value']:,.2f}")
p7.metric("Open positions", metrics["open_positions"])
p8.metric("Win rate", f"{metrics['win_rate']:.1f}%")

st.caption(
    "P/L is simulated. Estimated equity includes estimated exit costs. "
    "Unrealized P/L changes when the scanner refreshes token prices."
)

st.divider()


# ============================================================
# SCAN RESULTS
# ============================================================

st.subheader("🔎 Scanner Results")

snapshot = bot.snapshot()
last_result = snapshot["last_result"]

if last_result:
    a, b, c, d = st.columns(4)

    a.metric("Tokens found", last_result["found"])
    b.metric("Passed filters", last_result["passed"])
    c.metric("Paper buys", last_result["bought"])
    d.metric("Rejected", last_result["rejected"])

    st.info(last_result["message"])

    if last_result["buys"]:
        st.success("Paper buys")
        for item in last_result["buys"]:
            st.write("•", item)

    if last_result["position_updates"]:
        st.write("Position updates")
        for item in last_result["position_updates"]:
            st.write("•", item)

    if last_result["rows"]:
        st.subheader("Token Filter Results")
        st.dataframe(
            pd.DataFrame(last_result["rows"]),
            use_container_width=True,
            hide_index=True
        )

    if last_result["errors"]:
        with st.expander("Scanner warnings"):
            for error in last_result["errors"]:
                st.warning(error)

else:
    st.info("No scan completed yet. Press RUN BOT to begin.")

if snapshot["last_error"]:
    st.error(snapshot["last_error"])

st.divider()


# ============================================================
# OPEN POSITIONS
# ============================================================

st.subheader("📈 Open Positions")

positions = get_positions()

if positions:
    rows = []

    for p in positions:
        entry = number(p.get("entry_price"))
        current = number(p.get("current_price"))
        quantity = number(p.get("quantity"))
        invested = number(p.get("invested"))

        market_value = quantity * current

        costs = market_value * (
            settings["fee_percent"]
            + settings["slippage_percent"]
        ) / 100

        estimated_pnl = market_value - costs - invested

        change = (
            (current - entry) / entry * 100
            if entry > 0 else 0
        )

        rows.append({
            "Token": p.get("symbol"),
            "Entry Price": entry,
            "Current Price": current,
            "Change %": round(change, 2),
            "Estimated P/L": round(estimated_pnl, 2),
            "Display Score": p.get("score"),
            "Invested": invested,
            "Opened": utc_label(p.get("opened_at")),
        })

    st.dataframe(
        pd.DataFrame(rows),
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
    rows = []

    for t in trades:
        rows.append({
            "Time": utc_label(t.get("timestamp")),
            "Token": t.get("symbol"),
            "Side": t.get("side") or "UNKNOWN",
            "Price": number(t.get("price")),
            "Quantity": number(t.get("quantity")),
            "Amount": number(t.get("amount")),
            "P/L": number(t.get("pnl")),
            "Reason": t.get("reason") or "",
        })

    st.dataframe(
        pd.DataFrame(rows),
        use_container_width=True,
        hide_index=True
    )

else:
    st.info("No trades recorded yet.")

st.divider()


# ============================================================
# RESET PAPER ACCOUNT
# ============================================================

with st.expander("⚠️ Reset paper trading account"):
    st.warning(
        "This clears open positions, trade history, and cooldowns."
    )

    confirm_reset = st.checkbox(
        "I understand this will erase my paper trading history."
    )

    if st.button(
        "RESET PAPER ACCOUNT",
        disabled=not confirm_reset or snapshot["running"]
    ):
        reset_account(starting_balance)
        st.success("Paper account reset.")
        st.rerun()


# ============================================================
# ACTIVE SETTINGS
# ============================================================

with st.expander("View active bot settings"):
    st.json(bot.snapshot()["settings"])


# ============================================================
# FOOTER AND REFRESH
# ============================================================

st.caption(
    "Paper trading only. Market data is supplied by DexScreener and "
    "may be delayed, incomplete, or unavailable. Streamlit Cloud may "
    "sleep or restart; this app is not an always-on service. "
    "Simulated results do not predict real trading performance."
)

if bot.snapshot()["running"]:
    time.sleep(3)
    st.rerun()
