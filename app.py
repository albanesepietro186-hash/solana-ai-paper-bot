
import os
import time
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

import requests
import streamlit as st
from streamlit_autorefresh import st_autorefresh

# ============================================================
# SOLANA MEMECOIN PAPER TRADING BOT
# PAPER TRADING ONLY
# ============================================================

DB_PATH = os.environ.get("BOT_DB_PATH", "paper_bot.sqlite3")
DB_LOCK = threading.RLock()

DEX = "https://api.dexscreener.com"

DEFAULTS = {
    "starting_balance": 1000.0,
    "trade_size": 50.0,
    "max_positions": 2,
    "take_profit_pct": 20.0,
    "stop_loss_pct": 10.0,
    "daily_loss_limit": 30.0,
    "min_liquidity": 20000.0,
    "min_volume_5m": 3000.0,
    "min_buys_5m": 5,
    "min_buy_ratio": 50.0,
    "min_change_5m": 0.0,
    "max_change_5m": 1000.0,
    "max_token_age_hours": 24.0,
    "scan_interval": 30,
    "slippage_pct": 1.0,
    "fee_pct": 0.1,
    "new_launches": True,
    "trending_tokens": True,
}


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def safe_float(value, default=0.0):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return default


# ============================================================
# DATABASE
# ============================================================

@contextmanager
def database():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA journal_mode=WAL")

    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db():
    with DB_LOCK, database() as con:

        con.execute("""
            CREATE TABLE IF NOT EXISTS account (
                id INTEGER PRIMARY KEY CHECK(id=1),
                cash REAL NOT NULL,
                realized_today REAL NOT NULL,
                day TEXT NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS positions (
                address TEXT PRIMARY KEY,
                symbol TEXT NOT NULL,
                entry REAL NOT NULL,
                quantity REAL NOT NULL,
                cost REAL NOT NULL,
                strategy TEXT NOT NULL,
                opened_at TEXT NOT NULL
            )
        """)

        con.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT NOT NULL,
                action TEXT NOT NULL,
                symbol TEXT NOT NULL,
                address TEXT NOT NULL,
                price REAL NOT NULL,
                pnl REAL NOT NULL,
                reason TEXT NOT NULL
            )
        """)

        today = datetime.now(timezone.utc).date().isoformat()

        account = con.execute(
            "SELECT * FROM account WHERE id=1"
        ).fetchone()

        if account is None:
            con.execute("""
                INSERT INTO account (
                    id, cash, realized_today, day
                ) VALUES (1, ?, 0, ?)
            """, (DEFAULTS["starting_balance"], today))

        elif account["day"] != today:
            con.execute("""
                UPDATE account
                SET realized_today=0, day=?
                WHERE id=1
            """, (today,))


def get_account():
    with DB_LOCK, database() as con:
        return con.execute(
            "SELECT * FROM account WHERE id=1"
        ).fetchone()


def get_positions():
    with DB_LOCK, database() as con:
        return con.execute(
            "SELECT * FROM positions ORDER BY opened_at DESC"
        ).fetchall()


def get_trades(limit=100):
    with DB_LOCK, database() as con:
        return con.execute("""
            SELECT * FROM trades
            ORDER BY id DESC
            LIMIT ?
        """, (limit,)).fetchall()


def reset_daily_if_needed(con):
    today = datetime.now(timezone.utc).date().isoformat()

    account = con.execute(
        "SELECT day FROM account WHERE id=1"
    ).fetchone()

    if account and account["day"] != today:
        con.execute("""
            UPDATE account
            SET realized_today=0, day=?
            WHERE id=1
        """, (today,))


# ============================================================
# DEXSCREENER DATA
# ============================================================

def api_get(path):
    response = requests.get(
        DEX + path,
        timeout=15,
        headers={"User-Agent": "SolanaPaperBot/3.0"}
    )
    response.raise_for_status()
    return response.json()


def discover_tokens(settings):
    found = {}
    feeds = []

    if settings["new_launches"]:
        feeds.append((
            "/token-profiles/latest/v1",
            "new launch"
        ))

    if settings["trending_tokens"]:
        feeds.append((
            "/token-boosts/top/v1",
            "trending"
        ))

    for endpoint, strategy in feeds:
        try:
            data = api_get(endpoint)

            if not isinstance(data, list):
                continue

            for item in data:
                if (
                    item.get("chainId") == "solana"
                    and item.get("tokenAddress")
                ):
                    address = item["tokenAddress"]
                    found.setdefault(address, strategy)

        except requests.RequestException:
            continue

    return found


def fetch_pairs(addresses):
    pairs = []

    for start in range(0, len(addresses), 30):
        batch = addresses[start:start + 30]

        if not batch:
            continue

        try:
            data = api_get(
                "/tokens/v1/solana/" + ",".join(batch)
            )

            if isinstance(data, list):
                pairs.extend(data)

        except requests.RequestException:
            continue

    best_pairs = {}

    for pair in pairs:
        token = pair.get("baseToken") or {}
        address = token.get("address")

        if not address:
            continue

        liquidity = safe_float(
            (pair.get("liquidity") or {}).get("usd")
        )

        if (
            address not in best_pairs
            or liquidity > best_pairs[address][0]
        ):
            best_pairs[address] = (liquidity, pair)

    return {
        address: item[1]
        for address, item in best_pairs.items()
    }


def get_metrics(pair):
    price = safe_float(pair.get("priceUsd"))

    liquidity = safe_float(
        (pair.get("liquidity") or {}).get("usd")
    )

    volume = safe_float(
        (pair.get("volume") or {}).get("m5")
    )

    change = safe_float(
        (pair.get("priceChange") or {}).get("m5")
    )

    txns = (pair.get("txns") or {}).get("m5") or {}

    buys = int(safe_float(txns.get("buys")))
    sells = int(safe_float(txns.get("sells")))

    total = buys + sells

    buy_ratio = (
        buys / total * 100
        if total > 0 else 0
    )

    created = pair.get("pairCreatedAt")
    age = None

    if created:
        age = max(
            0,
            (time.time() - safe_float(created) / 1000) / 3600
        )

    return {
        "price": price,
        "liquidity": liquidity,
        "volume": volume,
        "change": change,
        "buys": buys,
        "sells": sells,
        "buy_ratio": buy_ratio,
        "age": age,
    }


# ============================================================
# FILTERS
# ============================================================

def check_filters(pair, strategy, settings):
    metrics = get_metrics(pair)
    reasons = []

    if metrics["price"] <= 0:
        reasons.append("Invalid price")

    if metrics["liquidity"] < settings["min_liquidity"]:
        reasons.append("Liquidity too low")

    if metrics["volume"] < settings["min_volume_5m"]:
        reasons.append("5m volume too low")

    if metrics["buys"] < settings["min_buys_5m"]:
        reasons.append("Not enough 5m buys")

    if metrics["buy_ratio"] < settings["min_buy_ratio"]:
        reasons.append("Buy ratio too low")

    if metrics["change"] < settings["min_change_5m"]:
        reasons.append("5m change too low")

    if metrics["change"] > settings["max_change_5m"]:
        reasons.append("5m change too high")

    if strategy == "new launch":
        if metrics["age"] is None:
            reasons.append("Token age unavailable")
        elif metrics["age"] > settings["max_token_age_hours"]:
            reasons.append("Token too old")

    return (
        len(reasons) == 0,
        "Passed all filters" if not reasons else ", ".join(reasons),
        metrics
    )


# ============================================================
# PAPER BUY / SELL
# ============================================================

def paper_buy(address, pair, strategy, settings):
    token = pair.get("baseToken") or {}
    symbol = token.get("symbol") or "UNKNOWN"

    market_price = safe_float(pair.get("priceUsd"))

    if market_price <= 0:
        return False, "Invalid price"

    trade_size = float(settings["trade_size"])

    fill_price = market_price * (
        1 + float(settings["slippage_pct"]) / 100
    )

    fee = trade_size * float(settings["fee_pct"]) / 100
    quantity = (trade_size - fee) / fill_price

    with DB_LOCK, database() as con:
        reset_daily_if_needed(con)

        account = con.execute(
            "SELECT * FROM account WHERE id=1"
        ).fetchone()

        open_count = con.execute(
            "SELECT COUNT(*) AS n FROM positions"
        ).fetchone()["n"]

        existing = con.execute(
            "SELECT 1 FROM positions WHERE address=?",
            (address,)
        ).fetchone()

        if existing:
            return False, "Already holding"

        if open_count >= int(settings["max_positions"]):
            return False, "Max positions reached"

        if account["cash"] < trade_size:
            return False, "Insufficient virtual cash"

        con.execute(
            "UPDATE account SET cash=cash-? WHERE id=1",
            (trade_size,)
        )

        con.execute("""
            INSERT INTO positions (
                address, symbol, entry, quantity,
                cost, strategy, opened_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            address,
            symbol,
            fill_price,
            quantity,
            trade_size,
            strategy,
            now_utc()
        ))

        con.execute("""
            INSERT INTO trades (
                time, action, symbol, address,
                price, pnl, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            now_utc(),
            "BUY",
            symbol,
            address,
            fill_price,
            0,
            "Paper entry: " + strategy
        ))

    return True, "Paper buy opened"


def paper_sell(address, market_price, reason, settings):
    if market_price <= 0:
        return False

    with DB_LOCK, database() as con:
        reset_daily_if_needed(con)

        position = con.execute(
            "SELECT * FROM positions WHERE address=?",
            (address,)
        ).fetchone()

        if not position:
            return False

        fill_price = market_price * (
            1 - float(settings["slippage_pct"]) / 100
        )

        gross = position["quantity"] * fill_price
        fee = gross * float(settings["fee_pct"]) / 100
        proceeds = gross - fee

        pnl = proceeds - position["cost"]

        con.execute("""
            UPDATE account
            SET cash=cash+?,
                realized_today=realized_today+?
            WHERE id=1
        """, (proceeds, pnl))

        con.execute(
            "DELETE FROM positions WHERE address=?",
            (address,)
        )

        con.execute("""
            INSERT INTO trades (
                time, action, symbol, address,
                price, pnl, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            now_utc(),
            "SELL",
            position["symbol"],
            address,
            fill_price,
            pnl,
            reason
        ))

    return True


# ============================================================
# PORTFOLIO
# ============================================================

def calculate_portfolio(pair_map):
    account = get_account()
    positions = get_positions()

    equity = float(account["cash"])
    unrealized = 0.0
    position_data = {}

    for position in positions:
        pair = pair_map.get(position["address"])

        current_price = (
            safe_float(pair.get("priceUsd"))
            if pair else float(position["entry"])
        )

        if current_price <= 0:
            current_price = float(position["entry"])

        value = float(position["quantity"]) * current_price
        pnl = value - float(position["cost"])

        equity += value
        unrealized += pnl

        position_data[position["address"]] = {
            "price": current_price,
            "value": value,
            "pnl": pnl
        }

    return account, positions, equity, unrealized, position_data


# ============================================================
# BACKGROUND WORKER
# ============================================================

class BotWorker:

    def __init__(self):
        self.stop_event = threading.Event()

        self.thread = None

        self.lock = threading.RLock()
        self.settings_lock = threading.RLock()

        self.settings = DEFAULTS.copy()

        self.status = "Stopped"
        self.last_message = "Ready"
        self.last_scan = None
        self.started_at = None

        # Always initialize this attribute.
        self.last_rows = []

    def set_settings(self, settings):
        with self.settings_lock:
            self.settings = settings.copy()

    def get_settings(self):
        with self.settings_lock:
            return self.settings.copy()

    def snapshot(self):
        with self.lock:
            return {
                "status": self.status,
                "last_message": self.last_message,
                "last_scan": self.last_scan,
                "started_at": self.started_at,
                "last_rows": list(self.last_rows),
            }

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return

            self.stop_event.clear()
            self.status = "Running"
            self.started_at = now_utc()
            self.last_message = "Scanner starting..."

            self.thread = threading.Thread(
                target=self.run,
                daemon=True
            )

            self.thread.start()

    def stop(self):
        self.stop_event.set()

        with self.lock:
            if self.status == "Running":
                self.status = "Stopping"

            self.last_message = "Stop requested..."

    def run(self):

        while not self.stop_event.is_set():

            settings = self.get_settings()

            try:
                candidates = discover_tokens(settings)

                existing_positions = get_positions()

                addresses = list(candidates.keys())[:90]

                for position in existing_positions:
                    if position["address"] not in addresses:
                        addresses.append(position["address"])

                pair_map = fetch_pairs(addresses)

                rows = []

                # Manage existing positions.
                for position in get_positions():

                    pair = pair_map.get(position["address"])

                    if not pair:
                        continue

                    market_price = safe_float(
                        pair.get("priceUsd")
                    )

                    if market_price <= 0:
                        continue

                    entry = float(position["entry"])

                    return_pct = (
                        (market_price - entry) / entry
                    ) * 100

                    if return_pct >= settings["take_profit_pct"]:
                        paper_sell(
                            position["address"],
                            market_price,
                            "Take profit",
                            settings
                        )

                    elif return_pct <= -settings["stop_loss_pct"]:
                        paper_sell(
                            position["address"],
                            market_price,
                            "Stop loss",
                            settings
                        )

                account = get_account()

                # Pause new buys after the daily loss limit.
                if (
                    float(account["realized_today"])
                    <= -float(settings["daily_loss_limit"])
                ):
                    rows.append({
                        "Token": "—",
                        "Strategy": "Risk control",
                        "Result": "Daily loss limit reached",
                        "Liquidity": 0,
                        "5m Volume": 0,
                        "5m Change %": 0,
                        "Buys": 0,
                        "Buy ratio %": 0
                    })

                else:
                    open_addresses = {
                        p["address"] for p in get_positions()
                    }

                    for address, strategy in candidates.items():

                        if self.stop_event.is_set():
                            break

                        pair = pair_map.get(address)

                        if not pair:
                            rows.append({
                                "Token": address[:10] + "...",
                                "Strategy": strategy,
                                "Result": "No market pair found",
                                "Liquidity": 0,
                                "5m Volume": 0,
                                "5m Change %": 0,
                                "Buys": 0,
                                "Buy ratio %": 0
                            })
                            continue

                        passed, reason, metrics = check_filters(
                            pair,
                            strategy,
                            settings
                        )

                        result = reason

                        if passed and address in open_addresses:
                            result = "Already holding"

                        elif passed:
                            success, result = paper_buy(
                                address,
                                pair,
                                strategy,
                                settings
                            )

                            if success:
                                open_addresses.add(address)

                        rows.append({
                            "Token": (
                                (pair.get("baseToken") or {}).get("symbol")
                                or address[:10]
                            ),
                            "Strategy": strategy,
                            "Result": result,
                            "Liquidity": round(metrics["liquidity"], 2),
                            "5m Volume": round(metrics["volume"], 2),
                            "5m Change %": round(metrics["change"], 2),
                            "Buys": metrics["buys"],
                            "Buy ratio %": round(metrics["buy_ratio"], 1)
                        })

                with self.lock:
                    self.last_rows = rows
                    self.last_scan = now_utc()

                    self.last_message = (
                        f"Found {len(candidates)} candidates. "
                        f"Retrieved {len(pair_map)} markets. "
                        f"Evaluated {len(rows)} results."
                    )

            except Exception as exc:
                with self.lock:
                    self.last_message = (
                        f"Scanner error: {type(exc).__name__}: {exc}"
                    )

            interval = max(
                5,
                int(settings.get("scan_interval", 30))
            )

            # Wait in small increments so STOP responds quickly.
            for _ in range(interval * 2):
                if self.stop_event.wait(0.5):
                    break

        with self.lock:
            self.status = "Stopped"
            self.last_message = "Bot stopped."


# ============================================================
# STREAMLIT APP
# ============================================================

st.set_page_config(
    page_title="Solana Paper Bot",
    page_icon="🪙",
    layout="wide"
)

init_db()

# Versioned cache key forces a fresh worker instance.
@st.cache_resource
def worker_singleton(version):
    return BotWorker()


worker = worker_singleton("paper-bot-v4")

if "bot_settings" not in st.session_state:
    st.session_state.bot_settings = DEFAULTS.copy()

# Ensure the worker has the current settings.
worker.set_settings(st.session_state.bot_settings)

st.title("Solana Memecoin Paper-Trading Bot")

st.caption(
    "Automated scanner • simulated trades • paper portfolio"
)

st.warning(
    "PAPER TRADING ONLY. This app does not connect to a wallet "
    "or make real cryptocurrency transactions."
)


# ============================================================
# SIDEBAR SETTINGS
# ============================================================

with st.sidebar:

    st.header("Bot settings")

    with st.form("settings_form"):

        st.subheader("Token discovery")

        new_launches = st.checkbox(
            "Scan new launches",
            value=st.session_state.bot_settings["new_launches"]
        )

        trending_tokens = st.checkbox(
            "Scan trending tokens",
            value=st.session_state.bot_settings["trending_tokens"]
        )

        st.subheader("Entry filters")

        min_liquidity = st.number_input(
            "Minimum liquidity ($)",
            min_value=0.0,
            step=1000.0,
            value=float(st.session_state.bot_settings["min_liquidity"])
        )

        min_volume_5m = st.number_input(
            "Minimum 5-minute volume ($)",
            min_value=0.0,
            step=500.0,
            value=float(st.session_state.bot_settings["min_volume_5m"])
        )

        min_buys_5m = st.number_input(
            "Minimum 5-minute buys",
            min_value=0,
            step=1,
            value=int(st.session_state.bot_settings["min_buys_5m"])
        )

        min_buy_ratio = st.slider(
            "Minimum buy ratio (%)",
            min_value=0.0,
            max_value=100.0,
            value=float(st.session_state.bot_settings["min_buy_ratio"])
        )

        min_change_5m = st.number_input(
            "Minimum 5-minute price change (%)",
            step=1.0,
            value=float(st.session_state.bot_settings["min_change_5m"])
        )

        max_change_5m = st.number_input(
            "Maximum 5-minute price change (%)",
            step=5.0,
            value=float(st.session_state.bot_settings["max_change_5m"])
        )

        max_token_age_hours = st.number_input(
            "Maximum token age (hours)",
            min_value=1.0,
            step=1.0,
            value=float(st.session_state.bot_settings["max_token_age_hours"])
        )

        st.subheader("Paper trading")

        trade_size = st.number_input(
            "Trade size ($)",
            min_value=5.0,
            step=5.0,
            value=float(st.session_state.bot_settings["trade_size"])
        )

        max_positions = st.number_input(
            "Maximum open positions",
            min_value=1,
            max_value=20,
            step=1,
            value=int(st.session_state.bot_settings["max_positions"])
        )

        take_profit_pct = st.number_input(
            "Take profit (%)",
            min_value=0.1,
            step=1.0,
            value=float(st.session_state.bot_settings["take_profit_pct"])
        )

        stop_loss_pct = st.number_input(
            "Stop loss (%)",
            min_value=0.1,
            step=1.0,
            value=float(st.session_state.bot_settings["stop_loss_pct"])
        )

        daily_loss_limit = st.number_input(
            "Daily realized-loss limit ($)",
            min_value=0.0,
            step=5.0,
            value=float(st.session_state.bot_settings["daily_loss_limit"])
        )

        slippage_pct = st.number_input(
            "Simulated slippage (%)",
            min_value=0.0,
            max_value=25.0,
            step=0.1,
            value=float(st.session_state.bot_settings["slippage_pct"])
        )

        fee_pct = st.number_input(
            "Simulated fee per side (%)",
            min_value=0.0,
            max_value=10.0,
            step=0.05,
            value=float(st.session_state.bot_settings["fee_pct"])
        )

        scan_interval = st.number_input(
            "Scan interval (seconds)",
            min_value=5,
            max_value=300,
            step=5,
            value=int(st.session_state.bot_settings["scan_interval"])
        )

        save_settings = st.form_submit_button(
            "SAVE SETTINGS",
            use_container_width=True
        )

    if save_settings:

        if min_change_5m > max_change_5m:
            st.error(
                "Minimum price change cannot exceed maximum price change."
            )

        else:
            new_settings = {
                "starting_balance": st.session_state.bot_settings[
                    "starting_balance"
                ],
                "trade_size": trade_size,
                "max_positions": max_positions,
                "take_profit_pct": take_profit_pct,
                "stop_loss_pct": stop_loss_pct,
                "daily_loss_limit": daily_loss_limit,
                "min_liquidity": min_liquidity,
                "min_volume_5m": min_volume_5m,
                "min_buys_5m": min_buys_5m,
                "min_buy_ratio": min_buy_ratio,
                "min_change_5m": min_change_5m,
                "max_change_5m": max_change_5m,
                "max_token_age_hours": max_token_age_hours,
                "scan_interval": scan_interval,
                "slippage_pct": slippage_pct,
                "fee_pct": fee_pct,
                "new_launches": new_launches,
                "trending_tokens": trending_tokens,
            }

            st.session_state.bot_settings = new_settings.copy()
            worker.set_settings(new_settings)

            st.success("Settings saved!")


# ============================================================
# RUN / STOP
# ============================================================

st.subheader("Bot controls")

col1, col2 = st.columns(2)

with col1:
    if st.button(
        "▶ RUN BOT",
        type="primary",
        use_container_width=True
    ):
        worker.set_settings(st.session_state.bot_settings)
        worker.start()

with col2:
    if st.button(
        "■ STOP BOT",
        use_container_width=True
    ):
        worker.stop()


# ============================================================
# STATUS
# ============================================================

st_autorefresh(
    interval=4000,
    key="dashboard_refresh"
)

state = worker.snapshot()

if state["status"] == "Running":
    st.success("🟢 BOT IS RUNNING")

elif state["status"] == "Stopping":
    st.warning("🟠 BOT IS STOPPING")

else:
    st.info("⚪ BOT IS STOPPED")

st.write(state["last_message"])

if state["last_scan"]:
    st.caption(
        "Last scan UTC: " + state["last_scan"][:19]
    )


# ============================================================
# PORTFOLIO
# ============================================================

positions_for_marks = get_positions()

addresses = [
    position["address"]
    for position in positions_for_marks
]

pair_map = fetch_pairs(addresses) if addresses else {}

account, positions, equity, unrealized, position_data = (
    calculate_portfolio(pair_map)
)

st.subheader("Portfolio performance")

a, b, c, d = st.columns(4)

a.metric(
    "Virtual equity",
    f"${equity:,.2f}"
)

b.metric(
    "Available cash",
    f"${account['cash']:,.2f}"
)

c.metric(
    "Unrealized P/L",
    f"${unrealized:+,.2f}"
)

d.metric(
    "Realized P/L today",
    f"${account['realized_today']:+,.2f}"
)


# ============================================================
# OPEN POSITIONS
# ============================================================

st.subheader("Open positions")

if positions:

    for position in positions:

        info = position_data.get(
            position["address"],
            {
                "price": position["entry"],
                "value": position["cost"],
                "pnl": 0
            }
        )

        with st.container(border=True):

            left, right = st.columns(2)

            left.markdown(
                f"**{position['symbol']}** "
                f"({position['strategy']})"
            )

            right.metric(
                "Position P/L",
                f"${info['pnl']:+,.2f}"
            )

            st.write(
                f"Entry price: ${position['entry']:.10g}"
            )

            st.write(
                f"Current price: ${info['price']:.10g}"
            )

            st.write(
                f"Position value: ${info['value']:,.2f}"
            )

            st.caption(position["address"])

else:
    st.info("No open paper positions yet.")


# ============================================================
# SCANNER RESULTS
# ============================================================

st.subheader("Scanner results")

scanner_rows = state.get("last_rows", [])

if scanner_rows:

    st.dataframe(
        scanner_rows,
        use_container_width=True,
        hide_index=True
    )

else:
    st.info(
        "No scanner results yet. Press RUN BOT to begin scanning."
    )


# ============================================================
# TRADE HISTORY
# ============================================================

st.subheader("Paper trade history")

trades = get_trades(100)

if trades:

    history = []

    for trade in trades:
        history.append({
            "Time UTC": trade["time"][:19].replace("T", " "),
            "Action": trade["action"],
            "Token": trade["symbol"],
            "Price": trade["price"],
            "P/L": trade["pnl"],
            "Reason": trade["reason"]
        })

    st.dataframe(
        history,
        use_container_width=True,
        hide_index=True
    )

else:
    st.info("No paper trades have been recorded yet.")


# ============================================================
# FOOTER
# ============================================================

st.divider()

st.caption(
    "Market data provided by DexScreener. Market data may be "
    "delayed, incomplete, or unavailable. Simulated fills, fees, "
    "and slippage are estimates. Paper results do not predict "
    "real trading results. This application does not place "
    "real cryptocurrency orders."
)
