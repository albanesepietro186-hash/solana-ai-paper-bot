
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
# SOLANA MEMECOIN PAPER-TRADING BOT
# PAPER ONLY: no wallet, private keys, signing, or live orders.
# ============================================================

DB_PATH = os.environ.get("BOT_DB_PATH", "paper_bot.sqlite3")
DEX = "https://api.dexscreener.com"
DB_LOCK = threading.RLock()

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


@contextmanager
def db():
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
    with DB_LOCK, db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS account (
            id INTEGER PRIMARY KEY CHECK(id=1), cash REAL NOT NULL,
            realized_today REAL NOT NULL, day TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS positions (
            address TEXT PRIMARY KEY, symbol TEXT NOT NULL, entry REAL NOT NULL,
            quantity REAL NOT NULL, cost REAL NOT NULL, strategy TEXT NOT NULL,
            opened_at TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT NOT NULL,
            action TEXT NOT NULL, symbol TEXT NOT NULL, address TEXT NOT NULL,
            price REAL NOT NULL, pnl REAL NOT NULL, reason TEXT NOT NULL)""")
        today = datetime.now(timezone.utc).date().isoformat()
        row = con.execute("SELECT * FROM account WHERE id=1").fetchone()
        if row is None:
            con.execute(
                "INSERT INTO account(id,cash,realized_today,day) VALUES(1,?,?,?)",
                (DEFAULTS["starting_balance"], 0.0, today)
            )
        elif row["day"] != today:
            con.execute(
                "UPDATE account SET realized_today=0, day=? WHERE id=1",
                (today,)
            )


def api_get(path):
    response = requests.get(
        DEX + path,
        timeout=15,
        headers={"User-Agent": "SolanaPaperBot/2.0"}
    )
    response.raise_for_status()
    return response.json()


def discover(settings):
    found = {}
    feeds = []

    if settings["new_launches"]:
        feeds.append(("/token-profiles/latest/v1", "new launch"))

    if settings["trending_tokens"]:
        feeds.append(("/token-boosts/top/v1", "trending"))

    for path, label in feeds:
        try:
            data = api_get(path)
            if isinstance(data, list):
                for item in data:
                    if (
                        item.get("chainId") == "solana"
                        and item.get("tokenAddress")
                    ):
                        found.setdefault(item["tokenAddress"], label)
        except requests.RequestException:
            continue

    return found


def fetch_pairs(addresses):
    all_pairs = []

    for start in range(0, len(addresses), 30):
        batch = addresses[start:start + 30]

        if not batch:
            continue

        try:
            data = api_get(
                "/tokens/v1/solana/" + ",".join(batch)
            )
            if isinstance(data, list):
                all_pairs.extend(data)
        except requests.RequestException:
            continue

    best = {}

    for pair in all_pairs:
        address = (pair.get("baseToken") or {}).get("address")

        if not address:
            continue

        try:
            liquidity = float(
                (pair.get("liquidity") or {}).get("usd") or 0
            )
        except (TypeError, ValueError):
            liquidity = 0.0

        if address not in best or liquidity > best[address][0]:
            best[address] = (liquidity, pair)

    return {
        address: item[1]
        for address, item in best.items()
    }


def safe_float(value, default=0.0):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return default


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
        buys / total * 100.0
        if total else 0.0
    )

    created = pair.get("pairCreatedAt")
    age = None

    if created:
        age = max(
            0.0,
            (time.time() - safe_float(created) / 1000.0) / 3600.0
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


def check_filters(pair, strategy, settings):
    m = get_metrics(pair)
    reasons = []

    if m["price"] <= 0:
        reasons.append("No valid price")

    if m["liquidity"] < settings["min_liquidity"]:
        reasons.append("Liquidity too low")

    if m["volume"] < settings["min_volume_5m"]:
        reasons.append("5m volume too low")

    if m["buys"] < settings["min_buys_5m"]:
        reasons.append("Not enough 5m buys")

    if m["buy_ratio"] < settings["min_buy_ratio"]:
        reasons.append("Buy ratio too low")

    if m["change"] < settings["min_change_5m"]:
        reasons.append("5m change below minimum")

    if m["change"] > settings["max_change_5m"]:
        reasons.append("5m change above maximum")

    if strategy == "new launch":
        if (
            m["age"] is None
            or m["age"] > settings["max_token_age_hours"]
        ):
            reasons.append("Token too old / age unavailable")

    return (
        len(reasons) == 0,
        "Passed all filters" if not reasons else ", ".join(reasons),
        m
    )


def get_account():
    with DB_LOCK, db() as con:
        return con.execute(
            "SELECT * FROM account WHERE id=1"
        ).fetchone()


def get_positions():
    with DB_LOCK, db() as con:
        return con.execute(
            "SELECT * FROM positions ORDER BY opened_at DESC"
        ).fetchall()


def get_trades(limit=100):
    with DB_LOCK, db() as con:
        return con.execute(
            "SELECT * FROM trades ORDER BY id DESC LIMIT ?",
            (limit,)
        ).fetchall()


def daily_reset(con):
    today = datetime.now(timezone.utc).date().isoformat()

    row = con.execute(
        "SELECT day FROM account WHERE id=1"
    ).fetchone()

    if row and row["day"] != today:
        con.execute(
            "UPDATE account SET realized_today=0, day=? WHERE id=1",
            (today,)
        )


def paper_buy(address, pair, strategy, settings):
    symbol = (
        (pair.get("baseToken") or {}).get("symbol")
        or "UNKNOWN"
    )

    market_price = safe_float(pair.get("priceUsd"))

    if market_price <= 0:
        return False, "Invalid price"

    trade_size = float(settings["trade_size"])

    fill = market_price * (
        1.0 + float(settings["slippage_pct"]) / 100.0
    )

    fee = trade_size * float(settings["fee_pct"]) / 100.0
    quantity = (trade_size - fee) / fill

    with DB_LOCK, db() as con:
        daily_reset(con)

        account = con.execute(
            "SELECT * FROM account WHERE id=1"
        ).fetchone()

        count = con.execute(
            "SELECT COUNT(*) AS n FROM positions"
        ).fetchone()["n"]

        exists = con.execute(
            "SELECT 1 FROM positions WHERE address=?",
            (address,)
        ).fetchone()

        if exists:
            return False, "Already holding"

        if count >= int(settings["max_positions"]):
            return False, "Max positions reached"

        if account["cash"] < trade_size:
            return False, "Insufficient virtual cash"

        con.execute(
            "UPDATE account SET cash=cash-? WHERE id=1",
            (trade_size,)
        )

        con.execute("""
            INSERT INTO positions(
                address,symbol,entry,quantity,cost,strategy,opened_at
            ) VALUES(?,?,?,?,?,?,?)
        """, (
            address,
            symbol,
            fill,
            quantity,
            trade_size,
            strategy,
            now_utc()
        ))

        con.execute("""
            INSERT INTO trades(
                time,action,symbol,address,price,pnl,reason
            ) VALUES(?,?,?,?,?,?,?)
        """, (
            now_utc(),
            "BUY",
            symbol,
            address,
            fill,
            0.0,
            "paper entry: " + strategy
        ))

    return True, "Paper buy opened"


def paper_sell(address, market_price, reason, settings):
    if market_price <= 0:
        return False

    with DB_LOCK, db() as con:
        daily_reset(con)

        position = con.execute(
            "SELECT * FROM positions WHERE address=?",
            (address,)
        ).fetchone()

        if not position:
            return False

        fill = market_price * (
            1.0 - float(settings["slippage_pct"]) / 100.0
        )

        gross = position["quantity"] * fill
        fee = gross * float(settings["fee_pct"]) / 100.0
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
            INSERT INTO trades(
                time,action,symbol,address,price,pnl,reason
            ) VALUES(?,?,?,?,?,?,?)
        """, (
            now_utc(),
            "SELL",
            position["symbol"],
            address,
            fill,
            pnl,
            reason
        ))

    return True


def portfolio(pair_map):
    account = get_account()
    positions = get_positions()
    equity = float(account["cash"])
    values = {}

    for position in positions:
        pair = pair_map.get(position["address"])

        market_price = (
            safe_float(pair.get("priceUsd"))
            if pair else float(position["entry"])
        )

        if market_price <= 0:
            market_price = float(position["entry"])

        mark = float(position["quantity"]) * market_price
        pnl = mark - float(position["cost"])
        equity += mark

        values[position["address"]] = (
            market_price,
            mark,
            pnl
        )

    return account, positions, equity, values


class BotWorker:
    """Background scanner. Never reads Streamlit session_state."""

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
        self.last_rows = []

    def set_settings(self, settings):
        with self.settings_lock:
            self.settings = settings.copy()

    def settings_snapshot(self):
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
            settings = self.settings_snapshot()

            try:
                candidates = discover(settings)
                positions = get_positions()

                addresses = list(candidates.keys())[:90]

                for position in positions:
                    if position["address"] not in addresses:
                        addresses.append(position["address"])

                pair_map = fetch_pairs(addresses)
                rows = []

                # Manage existing paper positions first.
                for position in get_positions():
                    pair = pair_map.get(position["address"])

                    if not pair:
                        continue

                    market_price = safe_float(pair.get("priceUsd"))

                    if market_price <= 0:
                        continue

                    ret_pct = (
                        (market_price - float(position["entry"]))
                        / float(position["entry"])
                        * 100.0
                    )

                    if ret_pct >= float(settings["take_profit_pct"]):
                        paper_sell(
                            position["address"],
                            market_price,
                            "take profit",
                            settings
                        )

                    elif ret_pct <= -float(settings["stop_loss_pct"]):
                        paper_sell(
                            position["address"],
                            market_price,
                            "stop loss",
                            settings
                        )

                account = get_account()

                if (
                    float(account["realized_today"])
                    > -float(settings["daily_loss_limit"])
                ):
                    open_addresses = {
                        p["address"] for p in get_positions()
                    }

                    for address, strategy in candidates.items():
                        if self.stop_event.is_set():
                            break

                        pair = pair_map.get(address)

                        if not pair:
                            rows.append({
                                "Token": address[:10] + "…",
                                "Strategy": strategy,
                                "Result": "No market pair",
                                "Liquidity": 0,
                                "5m Volume": 0,
                                "5m Change %": 0,
                                "Buys": 0,
                                "Buy ratio %": 0
                            })
                            continue

                        passed, reason, m = check_filters(
                            pair,
                            strategy,
                            settings
                        )

                        result = reason

                        if passed and address in open_addresses:
                            result = "Already holding"

                        elif passed:
                            ok, result = paper_buy(
                                address,
                                pair,
                                strategy,
                                settings
                            )

                            if ok:
                                open_addresses.add(address)

                        rows.append({
                            "Token": (
                                (pair.get("baseToken") or {}).get("symbol")
                                or address[:10]
                            ),
                            "Strategy": strategy,
                            "Result": result,
                            "Liquidity": round(m["liquidity"], 2),
                            "5m Volume": round(m["volume"], 2),
                            "5m Change %": round(m["change"], 2),
                            "Buys": m["buys"],
                            "Buy ratio %": round(m["buy_ratio"], 1),
                        })

                else:
                    rows.append({
                        "Token": "—",
                        "Strategy": "Risk control",
                        "Result": (
                            "Daily loss limit reached; "
                            "new buys paused"
                        ),
                        "Liquidity": 0,
                        "5m Volume": 0,
                        "5m Change %": 0,
                        "Buys": 0,
                        "Buy ratio %": 0
                    })

                with self.lock:
                    self.last_rows = rows
                    self.last_scan = now_utc()
                    self.last_message = (
                        f"Found {len(candidates)} candidates; "
                        f"retrieved {len(pair_map)} markets; "
                        f"evaluated {len(rows)} rows."
                    )

            except Exception as exc:
                with self.lock:
                    self.last_message = (
                        f"Scan error: {type(exc).__name__}: {exc}"
                    )

            interval = max(
                5,
                int(settings.get("scan_interval", 30))
            )

            # Short waits keep STOP responsive.
            for _ in range(interval * 2):
                if self.stop_event.wait(0.5):
                    break

        with self.lock:
            self.status = "Stopped"
            self.last_message = (
                "Bot stopped. Paper positions and trade history are saved."
            )


@st.cache_resource
def worker_singleton():
    return BotWorker()


# ============================================================
# STREAMLIT DASHBOARD
# ============================================================

st.set_page_config(
    page_title="Solana Paper Bot",
    page_icon="🪙",
    layout="wide"
)

init_db()
worker = worker_singleton()

if "bot_settings" not in st.session_state:
    st.session_state.bot_settings = DEFAULTS.copy()

worker.set_settings(st.session_state.bot_settings)

st.title("🪙 Solana Memecoin Paper-Trading Bot")

st.caption(
    "On-demand scanner • simulated trades only • "
    "no wallet or real transactions"
)

st.warning(
    "PAPER MODE ONLY — this app cannot connect a wallet, "
    "sign transactions, or place real trades."
)


# ============================================================
# SETTINGS SIDEBAR
# ============================================================

with st.sidebar:
    st.header("Strategy settings")

    with st.form("settings_form"):

        st.subheader("Discovery")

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
            value=float(
                st.session_state.bot_settings["min_liquidity"]
            )
        )

        min_volume_5m = st.number_input(
            "Minimum 5-minute volume ($)",
            min_value=0.0,
            step=500.0,
            value=float(
                st.session_state.bot_settings["min_volume_5m"]
            )
        )

        min_buys_5m = st.number_input(
            "Minimum 5-minute buys",
            min_value=0,
            step=1,
            value=int(
                st.session_state.bot_settings["min_buys_5m"]
            )
        )

        min_buy_ratio = st.slider(
            "Minimum buy ratio (%)",
            min_value=0.0,
            max_value=100.0,
            value=float(
                st.session_state.bot_settings["min_buy_ratio"]
            )
        )

        min_change_5m = st.number_input(
            "Minimum 5-minute price change (%)",
            step=1.0,
            value=float(
                st.session_state.bot_settings["min_change_5m"]
            )
        )

        max_change_5m = st.number_input(
            "Maximum 5-minute price change (%)",
            step=5.0,
            value=float(
                st.session_state.bot_settings["max_change_5m"]
            )
        )

        max_token_age_hours = st.number_input(
            "Maximum new-token age (hours)",
            min_value=1.0,
            step=1.0,
            value=float(
                st.session_state.bot_settings["max_token_age_hours"]
            )
        )

        st.subheader("Paper risk controls")

        trade_size = st.number_input(
            "Trade size ($)",
            min_value=5.0,
            step=5.0,
            value=float(
                st.session_state.bot_settings["trade_size"]
            )
        )

        max_positions = st.number_input(
            "Maximum open positions",
            min_value=1,
            max_value=20,
            step=1,
            value=int(
                st.session_state.bot_settings["max_positions"]
            )
        )

        take_profit_pct = st.number_input(
            "Take profit (%)",
            min_value=0.1,
            step=1.0,
            value=float(
                st.session_state.bot_settings["take_profit_pct"]
            )
        )

        stop_loss_pct = st.number_input(
            "Stop loss (%)",
            min_value=0.1,
            step=1.0,
            value=float(
                st.session_state.bot_settings["stop_loss_pct"]
            )
        )

        daily_loss_limit = st.number_input(
            "Daily realized-loss limit ($)",
            min_value=0.0,
            step=5.0,
            value=float(
                st.session_state.bot_settings["daily_loss_limit"]
            )
        )

        slippage_pct = st.number_input(
            "Simulated slippage (%)",
            min_value=0.0,
            max_value=25.0,
            step=0.1,
            value=float(
                st.session_state.bot_settings["slippage_pct"]
            )
        )

        fee_pct = st.number_input(
            "Simulated fee per side (%)",
            min_value=0.0,
            max_value=10.0,
            step=0.05,
            value=float(
                st.session_state.bot_settings["fee_pct"]
            )
        )

        scan_interval = st.number_input(
            "Scan interval (seconds)",
            min_value=5,
            max_value=300,
            step=5,
            value=int(
                st.session_state.bot_settings["scan_interval"]
            )
        )

        st.caption(
            "Starting balance is set only when the paper "
            "database is first created."
        )

        save_settings = st.form_submit_button(
            "Save settings",
            use_container_width=True
        )

    if save_settings:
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

        if min_change_5m > max_change_5m:
            st.error(
                "Minimum 5-minute change cannot be greater than maximum."
            )
        else:
            st.session_state.bot_settings = new_settings.copy()
            worker.set_settings(new_settings)
            st.success(
                "Settings saved. They apply on the next scan."
            )


# ============================================================
# RUN / STOP CONTROLS
# ============================================================

left, right = st.columns(2)

with left:
    if st.button(
        "▶ RUN BOT",
        type="primary",
        use_container_width=True
    ):
        worker.set_settings(st.session_state.bot_settings)
        worker.start()

with right:
    if st.button(
        "■ STOP",
        use_container_width=True
    ):
        worker.stop()


# ============================================================
# LIVE STATUS
# ============================================================

st_autorefresh(
    interval=4000,
    key="dashboard_refresh"
)

state = worker.snapshot()

if state["status"] == "Running":
    st.success("🟢 RUNNING — scanner is active")

elif state["status"] == "Stopping":
    st.warning("🟠 STOPPING — waiting for current request")

else:
    st.info("⚪ STOPPED — press RUN BOT to start")

st.caption(state["last_message"])

if state["last_scan"]:
    st.caption(
        "Last scan (UTC): "
        + state["last_scan"].replace("T", " ")[:19]
    )


# ============================================================
# PORTFOLIO / PROFIT AND LOSS
# ============================================================

positions_for_marks = get_positions()

mark_addresses = [
    p["address"] for p in positions_for_marks
]

mark_pairs = (
    fetch_pairs(mark_addresses)
    if mark_addresses else {}
)

account, positions, equity, values = portfolio(mark_pairs)

unrealized = sum(
    values.get(
        p["address"],
        (p["entry"], p["cost"], 0)
    )[2]
    for p in positions
)

realized_today = float(account["realized_today"])

st.subheader("Performance")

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
    f"${realized_today:+,.2f}"
)


# ============================================================
# OPEN PAPER POSITIONS
# ============================================================

st.subheader("Open paper positions")

if positions:
    for position in positions:

        price, value, pnl = values.get(
            position["address"],
            (
                position["entry"],
                position["cost"],
                0.0
            )
        )

        with st.container(border=True):

            x, y = st.columns([2, 1])

            x.markdown(
                f"**{position['symbol']}** · "
                f"{position['strategy']}"
            )

            y.metric(
                "Position P/L",
                f"${pnl:+,.2f}"
            )

            st.write(
                f"Entry: ${position['entry']:.10g} · "
                f"Current: ${price:.10g}"
            )

            st.write(
                f"Position value: ${value:,.2f} · "
                f"Cost: ${position['cost']:,.2f}"
            )

            st.caption(position["address"])

else:
    st.info(
        "No open paper positions yet. "
        "Start the bot to scan for candidates."
    )


# ============================================================
# LATEST SCANNER RESULTS
# ============================================================

st.subheader("Latest scanner results")

scanner_rows = state.get("last_rows", [])

if scanner_rows:
    st.dataframe(
        scanner_rows,
        use_container_width=True,
        hide_index=True
    )
else:
    st.caption(
        "No scan results yet. Press RUN BOT and wait "
        "for the first scan."
    )


# ============================================================
# PAPER TRADE HISTORY
# ============================================================

st.subheader("Paper trade history")

trades = get_trades(100)

if trades:
    st.dataframe(
        [{
            "Time (UTC)": trade["time"][:19].replace("T", " "),
            "Action": trade["action"],
            "Token": trade["symbol"],
            "Price": trade["price"],
            "P/L": trade["pnl"],
            "Reason": trade["reason"],
        } for trade in trades],
        use_container_width=True,
        hide_index=True
    )

else:
    st.caption(
        "Simulated buys and sells will appear here."
    )


st.caption(
    "Market data: DexScreener public endpoints. "
    "Data can be delayed, incomplete, manipulated, or unavailable. "
    "Paper fills, slippage, and fees are estimates; "
    "results do not predict real trading outcomes."
)
