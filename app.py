from flask import Flask, jsonify, render_template, request
from flask_cors import CORS
import yfinance as yf
import sqlite3
from datetime import datetime, date
import traceback

app = Flask(__name__, template_folder=".")
CORS(app)

DB_FILE = "demat.db"

# ── Smart Trading Config ──────────────────────────────────────
CONFIG = {
    # AUTO-BUY
    "auto_buy_enable":  True,
    "auto_buy_ratio":   1.03,   
    "auto_buy_qty":     1,      

    # AUTO-SELL
    "auto_sell_enable": True,
    "auto_sell_ratio":  0.97,   
    "auto_sell_qty":    1, 

    #risk_management
    "stop_loss_pct": 0.02,
    "profit_target_pct": 0.05
}

DEFAULT_HOLDINGS = [
    ("RELIANCE.NS", "Reliance Industries",  5,  2800.00),
    ("TCS.NS",      "Tata Consultancy",      3,  3700.00),
    ("INFY.NS",     "Infosys Ltd.",          5,  1500.00),
    ("HDFCBANK.NS", "HDFC Bank",             4,  900.00),
    ("AAPL",        "Apple Inc.",            2,   185.00),
    ("MSFT",        "Microsoft Corp.",       2,   415.00),
    ("GOOGL",       "Alphabet Inc.",         1,   165.00),
]


# ════════════════════════════════════════════════════════════════
#  DATABASE
# ════════════════════════════════════════════════════════════════

def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    conn = get_db()
    c    = conn.cursor()

    # Demat holdings
    c.execute("""
        CREATE TABLE IF NOT EXISTS holdings (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol    TEXT NOT NULL UNIQUE,
            name      TEXT NOT NULL,
            qty       INTEGER NOT NULL DEFAULT 0,
            avg_price REAL    NOT NULL DEFAULT 0.0,
            added_on  TEXT NOT NULL
        )
    """)

    # Daily price snapshots with H/L ratio
    c.execute("""
        CREATE TABLE IF NOT EXISTS daily_records (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol     TEXT NOT NULL,
            price      REAL NOT NULL DEFAULT 0,
            day_high   REAL NOT NULL DEFAULT 0,
            day_low    REAL NOT NULL DEFAULT 0,
            hl_ratio   REAL NOT NULL DEFAULT 0.5,
            change_pct REAL NOT NULL DEFAULT 0,
            direction  TEXT NOT NULL DEFAULT 'FLAT',
            recorded   TEXT NOT NULL
        )
    """)

    # Auto-trade log (both buys and sells)
    c.execute("""
        CREATE TABLE IF NOT EXISTS auto_trade_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            action      TEXT NOT NULL,       -- 'BUY' or 'SELL'
            symbol      TEXT NOT NULL,
            name        TEXT NOT NULL,
            qty         INTEGER NOT NULL,
            price       REAL NOT NULL,
            day_high    REAL NOT NULL,
            day_low     REAL NOT NULL,
            hl_ratio    REAL NOT NULL,
            hl_pct      REAL NOT NULL,
            amount      REAL NOT NULL,       -- cost for buy, proceeds for sell
            bal_before  REAL NOT NULL,
            bal_after   REAL NOT NULL,
            trigger_pct REAL NOT NULL,
            reason      TEXT NOT NULL,
            traded_at   TEXT NOT NULL
        )
    """)

    # Full transaction ledger
    c.execute("""
        CREATE TABLE IF NOT EXISTS transactions (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            type     TEXT NOT NULL,
            symbol   TEXT NOT NULL,
            qty      INTEGER NOT NULL,
            price    REAL NOT NULL,
            amount   REAL NOT NULL,
            source   TEXT NOT NULL DEFAULT 'manual',
            done_at  TEXT NOT NULL
        )
    """)

    # Cash balance
    c.execute("""
        CREATE TABLE IF NOT EXISTS account (
            id      INTEGER PRIMARY KEY CHECK (id=1),
            balance REAL NOT NULL DEFAULT 100000.0
        )
    """)

    c.execute("INSERT OR IGNORE INTO account(id,balance) VALUES(1,100000.0)")

    c.execute("SELECT COUNT(*) as n FROM holdings")
    if c.fetchone()["n"] == 0:
        today = date.today().isoformat()
        c.executemany(
            "INSERT INTO holdings(symbol,name,qty,avg_price,added_on) VALUES(?,?,?,?,?)",
            [(s, n, q, p, today) for s, n, q, p in DEFAULT_HOLDINGS]
        )
        print("  ✅ Default holdings seeded.")

    conn.commit()
    conn.close()
    print("  ✅ Database ready:", DB_FILE)


# ════════════════════════════════════════════════════════════════
#  MARKET DATA
# ════════════════════════════════════════════════════════════════

def fetch_quote(symbol: str) -> dict:
    """
    Fetch live price + day high/low.
    hl_ratio: 0.0 = at day LOW, 1.0 = at day HIGH
    """
    try:
        fi  = yf.Ticker(symbol).fast_info
        px  = float(fi.get("last_price")     or fi.get("regularMarketPrice")         or 0)
        pc  = float(fi.get("previous_close") or fi.get("regularMarketPreviousClose") or px)
        hi  = float(fi.get("day_high")       or fi.get("regularMarketDayHigh")       or px)
        lo  = float(fi.get("day_low")        or fi.get("regularMarketDayLow")        or px)
        cur = str(fi.get("currency") or "INR")

        if px == 0:
            hist = yf.Ticker(symbol).history(period="1d", interval="1m")
            if not hist.empty:
                px = float(hist["Close"].iloc[-1])
                hi = float(hist["High"].max())
                lo = float(hist["Low"].min())

        chg     = round(px - pc, 2)
        chg_pct = round((chg / pc) * 100, 2) if pc > 0 else 0.0
        dire    = "UP" if chg > 0 else ("DOWN" if chg < 0 else "FLAT")
        rng     = hi - lo
        ratio   = round((px - lo) / rng, 4) if rng > 0 else 0.5

        return {
            "symbol":     symbol,
            "price":      round(px, 2),
            "prev_close": round(pc, 2),
            "change":     chg,
            "change_pct": chg_pct,
            "direction":  dire,
            "day_high":   round(hi, 2),
            "day_low":    round(lo, 2),
            "hl_ratio":   ratio,
            "hl_pct":     round(ratio * 100, 1),
            "currency":   cur,
            "error":      None,
        }
    except Exception as e:
        print(f"  ⚠ fetch_quote({symbol}): {e}")
        return {
            "symbol": symbol, "price": 0.0, "prev_close": 0.0,
            "change": 0.0, "change_pct": 0.0, "direction": "FLAT",
            "day_high": 0.0, "day_low": 0.0, "hl_ratio": 0.5,
            "hl_pct": 50.0, "currency": "INR", "error": str(e),
        }


def save_snapshot(conn, q):
    today = date.today().isoformat()
    now   = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("DELETE FROM daily_records WHERE symbol=? AND recorded LIKE ?",
                 (q["symbol"], f"{today}%"))
    conn.execute("""INSERT INTO daily_records
        (symbol,price,day_high,day_low,hl_ratio,change_pct,direction,recorded)
        VALUES(?,?,?,?,?,?,?,?)""",
        (q["symbol"], q["price"], q["day_high"], q["day_low"],
         q["hl_ratio"], q["change_pct"], q["direction"], now))


def log_trade(conn, action, symbol, name, qty, price, hi, lo,
              ratio, hl_pct, amount, bal_before, bal_after, trigger_pct, reason):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("""INSERT INTO auto_trade_log
        (action,symbol,name,qty,price,day_high,day_low,hl_ratio,hl_pct,
         amount,bal_before,bal_after,trigger_pct,reason,traded_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (action, symbol, name, qty, price, hi, lo, ratio, hl_pct,
         amount, bal_before, bal_after, trigger_pct, reason, now))
    conn.execute("""INSERT INTO transactions
        (type,symbol,qty,price,amount,source,done_at) VALUES(?,?,?,?,?,?,?)""",
        (action, symbol, qty, price, amount, "auto", now))


# ════════════════════════════════════════════════════════════════
#  🤖 AUTO-BUY ENGINE  —  fires when price is near DAY HIGH
# ════════════════════════════════════════════════════════════════

def run_auto_buy(conn, symbol, name, q):
    """
    🤖 AUTO-BUY ENGINE — BUY at DAY LOW

    Trigger:
        price <= day_low × auto_buy_ratio
        (example: ratio = 1.02 → buy within 2% above day low)

    Action:
        • Buy N shares
        • Deduct cash balance
        • Update / insert holding
        • Log auto-trade
        • Allow only once per symbol per day
    """

    # ── Feature enabled? ───────────────────────────────────────
    if not CONFIG["auto_buy_enable"]:
        return None

    # ── Valid price data? ──────────────────────────────────────
    if q["price"] <= 0 or q["day_low"] <= 0:
        return None

    # ── BUY trigger near DAY LOW ───────────────────────────────
    trigger = round(q["day_low"] * CONFIG["auto_buy_ratio"], 2)

    # If price is ABOVE trigger → NOT near low → don't buy
    if q["price"] > trigger:
        return None

    today = date.today().isoformat()

    # ── Already auto-bought today? ─────────────────────────────
    if conn.execute(
        "SELECT id FROM auto_trade_log WHERE symbol=? AND action='BUY' AND traded_at LIKE ?",
        (symbol, f"{today}%")
    ).fetchone():
        return None

    # ── Prepare trade values ───────────────────────────────────
    qty        = CONFIG["auto_buy_qty"]
    cost       = round(q["price"] * qty, 2)
    bal_before = conn.execute(
        "SELECT balance FROM account WHERE id=1"
    ).fetchone()["balance"]

    # ── Enough balance? ────────────────────────────────────────
    if bal_before < cost:
        print(f"  ⚠ Auto-BUY {symbol}: insufficient funds "
              f"(need ₹{cost:.2f}, have ₹{bal_before:.2f})")
        return None

    # ── Deduct cash balance ────────────────────────────────────
    conn.execute("UPDATE account SET balance=balance-? WHERE id=1", (cost,))

    # ── Upsert holding ─────────────────────────────────────────
    ex = conn.execute(
        "SELECT qty, avg_price FROM holdings WHERE symbol=?",
        (symbol,)
    ).fetchone()

    if ex:
        new_qty = ex["qty"] + qty
        new_avg = round(
            (ex["avg_price"] * ex["qty"] + q["price"] * qty) / new_qty, 2
        )
        conn.execute(
            "UPDATE holdings SET qty=?, avg_price=? WHERE symbol=?",
            (new_qty, new_avg, symbol)
        )
    else:
        conn.execute(
            "INSERT INTO holdings(symbol, name, qty, avg_price, added_on) "
            "VALUES(?,?,?,?,?)",
            (symbol, name, qty, q["price"], today)
        )

    # ── Balance after trade ────────────────────────────────────
    bal_after = conn.execute(
        "SELECT balance FROM account WHERE id=1"
    ).fetchone()["balance"]

    # ── Reason text ────────────────────────────────────────────
    reason = (
        f"BUY near LOW → Price ₹{q['price']} <= trigger ₹{trigger} "
        f"({q['hl_pct']}% of day range, Low=₹{q['day_low']})"
    )

    # ── Log trade ──────────────────────────────────────────────
    log_trade(
        conn,
        "BUY",
        symbol,
        name,
        qty,
        q["price"],
        q["day_high"],
        q["day_low"],
        q["hl_ratio"],
        q["hl_pct"],
        cost,
        bal_before,
        round(bal_after, 2),
        round(CONFIG["auto_buy_ratio"] * 100, 1),
        reason,
    )

    # ── Console output ─────────────────────────────────────────
    print(
        f"  🤖 AUTO-BUY  ✅  {qty}×{symbol} @ ₹{q['price']:,.2f}"
        f" | H/L {q['hl_pct']}% | Cost ₹{cost:,.2f}"
        f" | Bal ₹{bal_before:,.2f}→₹{bal_after:,.2f}"
    )

    # ── Return event for UI toast ──────────────────────────────
    return {
        "action":     "BUY",
        "symbol":     symbol,
        "name":       name,
        "qty":        qty,
        "price":      q["price"],
        "day_high":   q["day_high"],
        "day_low":    q["day_low"],
        "hl_pct":     q["hl_pct"],
        "cost":       cost,
        "bal_before": round(bal_before, 2),
        "bal_after":  round(bal_after, 2),
        "trigger":    trigger,
        "currency":   q["currency"],
    }
# ════════════════════════════════════════════════════════════════
#  🤖 AUTO-SELL ENGINE  —  fires when price is near DAY LOW
# ════════════════════════════════════════════════════════════════

def run_auto_sell(conn, symbol, name, q):
    """
    🤖 AUTO-SELL ENGINE — with:
        • Profit target
        • Stop-loss
        • Day-high exit
    """

    if not CONFIG["auto_sell_enable"]:
        return None

    if q["price"] <= 0:
        return None

    today = date.today().isoformat()

    # Already auto-sold today?
    if conn.execute(
        "SELECT id FROM auto_trade_log WHERE symbol=? AND action='SELL' AND traded_at LIKE ?",
        (symbol, f"{today}%")
    ).fetchone():
        return None

    # Get holding
    holding = conn.execute(
        "SELECT qty, avg_price FROM holdings WHERE symbol=?",
        (symbol,)
    ).fetchone()

    if not holding or holding["qty"] < 1:
        return None

    avg_price = holding["avg_price"]
    qty       = min(CONFIG["auto_sell_qty"], holding["qty"])

    # ─────────────────────────────────────────────
    # 🎯 PROFIT TARGET
    # ─────────────────────────────────────────────
    profit_trigger = round(avg_price * (1 + CONFIG["profit_target_pct"]), 2)

    if q["price"] >= profit_trigger:
        reason_type = "PROFIT TARGET HIT"
        trigger_used = profit_trigger

    else:
        # ─────────────────────────────────────────
        # 🛑 STOP LOSS
        # ─────────────────────────────────────────
        stop_trigger = round(avg_price * (1 - CONFIG["stop_loss_pct"]), 2)

        if q["price"] <= stop_trigger:
            reason_type = "STOP LOSS HIT"
            trigger_used = stop_trigger

        else:
            # ─────────────────────────────────────
            # 📈 DAY HIGH EXIT
            # ─────────────────────────────────────
            if q["day_high"] <= 0:
                return None

            day_high_trigger = round(q["day_high"] * CONFIG["auto_sell_ratio"], 2)

            if q["price"] < day_high_trigger:
                return None

            reason_type = "NEAR DAY HIGH"
            trigger_used = day_high_trigger

    # ─────────────────────────────────────────────
    # Execute SELL
    # ─────────────────────────────────────────────
    proceeds   = round(q["price"] * qty, 2)
    bal_before = conn.execute(
        "SELECT balance FROM account WHERE id=1"
    ).fetchone()["balance"]

    # Credit balance
    conn.execute("UPDATE account SET balance=balance+? WHERE id=1", (proceeds,))

    # Reduce holding
    new_qty = holding["qty"] - qty
    if new_qty == 0:
        conn.execute("DELETE FROM holdings WHERE symbol=?", (symbol,))
    else:
        conn.execute("UPDATE holdings SET qty=? WHERE symbol=?", (new_qty, symbol))

    bal_after = conn.execute(
        "SELECT balance FROM account WHERE id=1"
    ).fetchone()["balance"]

    # ─────────────────────────────────────────────
    # Log reason
    # ─────────────────────────────────────────────
    reason = (
        f"{reason_type} → Price ₹{q['price']} | "
        f"Trigger ₹{trigger_used} | Avg ₹{avg_price}"
    )

    log_trade(
        conn,
        "SELL",
        symbol,
        name,
        qty,
        q["price"],
        q["day_high"],
        q["day_low"],
        q["hl_ratio"],
        q["hl_pct"],
        proceeds,
        bal_before,
        round(bal_after, 2),
        trigger_used,
        reason,
    )

    print(
        f"  🤖 AUTO-SELL ({reason_type}) ✅ {qty}×{symbol} @ ₹{q['price']:,.2f}"
        f" | Bal ₹{bal_before:,.2f}→₹{bal_after:,.2f}"
    )

    return {
        "action": "SELL",
        "symbol": symbol,
        "name": name,
        "qty": qty,
        "price": q["price"],
        "reason": reason_type,
        "proceeds": proceeds,
        "bal_before": round(bal_before, 2),
        "bal_after": round(bal_after, 2),
        "currency": q["currency"],
    }
# ════════════════════════════════════════════════════════════════
#  FLASK ROUTES
# ════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/portfolio")
def api_portfolio():
    try:
        conn     = get_db()
        holdings = conn.execute("SELECT * FROM holdings ORDER BY symbol").fetchall()
        balance  = conn.execute(
            "SELECT balance FROM account WHERE id=1"
        ).fetchone()["balance"]

        rows           = []
        total_invested = 0.0
        total_current  = 0.0
        auto_events    = []

        for h in holdings:
            q = fetch_quote(h["symbol"])
            save_snapshot(conn, q)

            # ── AUTO-BUY: price near HIGH ───────────────────────
            ev = run_auto_buy(conn, h["symbol"], h["name"], q)
            conn.commit()
            if ev:
                auto_events.append(ev)

            # ── AUTO-SELL: price near LOW ───────────────────────
            sv = run_auto_sell(conn, h["symbol"], h["name"], q)
            conn.commit()
            if sv:
                auto_events.append(sv)

            # Refresh holding data after any auto-trade
            updated = conn.execute(
                "SELECT qty, avg_price FROM holdings WHERE symbol=?", (h["symbol"],)
            ).fetchone()
            if updated:
                h_qty = updated["qty"]
                h_avg = updated["avg_price"]
            else:
                h_qty = 0
                h_avg = h["avg_price"]

            # Refresh balance
            balance = conn.execute(
                "SELECT balance FROM account WHERE id=1"
            ).fetchone()["balance"]

            invested = round(h_avg  * h_qty, 2)
            current  = round(q["price"] * h_qty, 2)
            pnl      = round(current - invested, 2)
            pnl_pct  = round((pnl / invested) * 100, 2) if invested else 0.0

            total_invested += invested
            total_current  += current

            rows.append({
                "symbol":     h["symbol"],
                "name":       h["name"],
                "qty":        h_qty,
                "avg_price":  h_avg,
                "price":      q["price"],
                "change":     q["change"],
                "change_pct": q["change_pct"],
                "direction":  q["direction"],
                "day_high":   q["day_high"],
                "day_low":    q["day_low"],
                "hl_ratio":   q["hl_ratio"],
                "hl_pct":     q["hl_pct"],
                "currency":   q["currency"],
                "invested":   invested,
                "current":    current,
                "pnl":        pnl,
                "pnl_pct":    pnl_pct,
                "error":      q["error"],
            })

        conn.close()
        total_pnl     = round(total_current - total_invested, 2)
        total_pnl_pct = round((total_pnl / total_invested) * 100, 2) if total_invested else 0.0

        return jsonify({
            "status":         "ok",
            "holdings":       rows,
            "cash_balance":   round(balance, 2),
            "total_invested": round(total_invested, 2),
            "total_current":  round(total_current, 2),
            "total_pnl":      total_pnl,
            "total_pnl_pct":  total_pnl_pct,
            "auto_events":    auto_events,
            "last_updated":   datetime.now().strftime("%d %b %Y, %I:%M:%S %p"),
        })

    except Exception as e:
        traceback.print_exc()
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/auto-trade-log")
def api_auto_trade_log():
    try:
        conn = get_db()
        rows = conn.execute(
            "SELECT * FROM auto_trade_log ORDER BY traded_at DESC LIMIT 40"
        ).fetchall()
        conn.close()
        return jsonify({"status": "ok", "logs": [dict(r) for r in rows]})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/transactions")
def api_transactions():
    try:
        conn = get_db()
        rows = conn.execute(
            "SELECT * FROM transactions ORDER BY done_at DESC LIMIT 50"
        ).fetchall()
        conn.close()
        return jsonify({"status": "ok", "txns": [dict(r) for r in rows]})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/config")
def api_config():
    return jsonify({"status": "ok", **CONFIG})


@app.route("/api/settings", methods=["POST"])
def api_settings():
    try:
        d = request.get_json(force=True)
        if "auto_buy_enable"  in d: CONFIG["auto_buy_enable"]  = bool(d["auto_buy_enable"])
        if "auto_buy_ratio"   in d: CONFIG["auto_buy_ratio"]   = max(1.0, min(1.20, float(d["auto_buy_ratio"])))
        if "auto_buy_qty"     in d: CONFIG["auto_buy_qty"]     = max(1, int(d["auto_buy_qty"]))
        if "auto_sell_enable" in d: CONFIG["auto_sell_enable"] = bool(d["auto_sell_enable"])
        if "auto_sell_ratio"  in d: CONFIG["auto_sell_ratio"]  = max(0.80, min(1.0, float(d["auto_sell_ratio"])))
        if "auto_sell_qty"    in d: CONFIG["auto_sell_qty"]    = max(1, int(d["auto_sell_qty"]))
        print(f"  ⚙ Config updated → {CONFIG}")
        return jsonify({"status": "ok", **CONFIG})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/buy", methods=["POST"])
def api_buy():
    try:
        d      = request.get_json(force=True)
        symbol = str(d.get("symbol", "")).upper().strip()
        qty    = int(d.get("qty", 0))
        if not symbol or qty <= 0:
            return jsonify({"status":"error","error":"Invalid symbol or quantity."}), 400

        q = fetch_quote(symbol)
        if q["price"] == 0:
            return jsonify({"status":"error","error":
                f"Cannot fetch price for '{symbol}'. Use .NS for NSE (e.g. INFY.NS)"}), 400

        cost = round(q["price"] * qty, 2)
        conn = get_db()
        bal  = conn.execute("SELECT balance FROM account WHERE id=1").fetchone()["balance"]
        if bal < cost:
            conn.close()
            return jsonify({"status":"error","error":
                f"Insufficient funds. Need ₹{cost:,.2f}, have ₹{bal:,.2f}"}), 400

        ex    = conn.execute("SELECT qty,avg_price FROM holdings WHERE symbol=?", (symbol,)).fetchone()
        today = date.today().isoformat()
        now   = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if ex:
            nq = ex["qty"] + qty
            na = round((ex["avg_price"] * ex["qty"] + q["price"] * qty) / nq, 2)
            conn.execute("UPDATE holdings SET qty=?,avg_price=? WHERE symbol=?", (nq, na, symbol))
        else:
            try:    name = yf.Ticker(symbol).info.get("longName", symbol)
            except: name = symbol
            conn.execute(
                "INSERT INTO holdings(symbol,name,qty,avg_price,added_on) VALUES(?,?,?,?,?)",
                (symbol, name, qty, q["price"], today)
            )
        conn.execute("UPDATE account SET balance=balance-? WHERE id=1", (cost,))
        conn.execute(
            "INSERT INTO transactions(type,symbol,qty,price,amount,source,done_at) VALUES(?,?,?,?,?,?,?)",
            ("BUY", symbol, qty, q["price"], cost, "manual", now)
        )
        conn.commit()
        new_bal = conn.execute("SELECT balance FROM account WHERE id=1").fetchone()["balance"]
        conn.close()
        return jsonify({"status":"ok","message":f"Bought {qty}×{symbol} @ ₹{q['price']:,.2f}",
                        "cost":cost,"balance":round(new_bal,2)})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"status":"error","error":str(e)}), 500


@app.route("/api/sell", methods=["POST"])
def api_sell():
    try:
        d      = request.get_json(force=True)
        symbol = str(d.get("symbol", "")).upper().strip()
        qty    = int(d.get("qty", 0))
        if not symbol or qty <= 0:
            return jsonify({"status":"error","error":"Invalid symbol or quantity."}), 400

        conn = get_db()
        ex   = conn.execute("SELECT qty,avg_price FROM holdings WHERE symbol=?", (symbol,)).fetchone()
        if not ex:
            conn.close()
            return jsonify({"status":"error","error":f"You don't hold {symbol}."}), 400
        if ex["qty"] < qty:
            conn.close()
            return jsonify({"status":"error","error":f"Only {ex['qty']} shares of {symbol} held."}), 400

        q        = fetch_quote(symbol)
        proceeds = round(q["price"] * qty, 2)
        new_qty  = ex["qty"] - qty
        now      = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if new_qty == 0:
            conn.execute("DELETE FROM holdings WHERE symbol=?", (symbol,))
        else:
            conn.execute("UPDATE holdings SET qty=? WHERE symbol=?", (new_qty, symbol))
        conn.execute("UPDATE account SET balance=balance+? WHERE id=1", (proceeds,))
        conn.execute(
            "INSERT INTO transactions(type,symbol,qty,price,amount,source,done_at) VALUES(?,?,?,?,?,?,?)",
            ("SELL", symbol, qty, q["price"], proceeds, "manual", now)
        )
        conn.commit()
        new_bal = conn.execute("SELECT balance FROM account WHERE id=1").fetchone()["balance"]
        conn.close()
        return jsonify({"status":"ok","message":f"Sold {qty}×{symbol} @ ₹{q['price']:,.2f}",
                        "proceeds":proceeds,"balance":round(new_bal,2)})
    except Exception as e:
        traceback.print_exc()
        return jsonify({"status":"error","error":str(e)}), 500

# ════════════════════════════════════════════════════════════════
#  MT5 SIGNAL API  (USED BY EXPERT ADVISOR)
# ════════════════════════════════════════════════════════════════
# ════════════════════════════════════════════════════════════════
#  MT5 LIVE TRADE UPDATE API
# ════════════════════════════════════════════════════════════════

@app.route("/api/mt5-update", methods=["POST"])
def api_mt5_update():
    try:
        data = request.get_json(force=True)

        symbol = str(data.get("symbol","")).upper()
        action = str(data.get("action","")).upper()
        price  = float(data.get("price",0))
        volume = float(data.get("volume",0))
        profit = float(data.get("profit",0))

        if not symbol or price<=0:
            return jsonify({"status":"error"})

        conn = get_db()
        now  = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        conn.execute("""
            INSERT INTO transactions(type,symbol,qty,price,amount,source,done_at)
            VALUES(?,?,?,?,?,?,?)
        """,(action,symbol,volume,price,price*volume,"mt5",now))

        conn.commit()
        conn.close()

        print(f"📡 MT5 → {symbol} | {action} | {price}")

        return jsonify({"status":"ok"})

    except Exception as e:
        print("MT5 update error:",e)
        return jsonify({"status":"error"})
    
@app.route("/api/mt5-signal/<symbol>")
def api_mt5_signal(symbol):
    """
    Returns: BUY / SELL / HOLD
    Used by MetaTrader 5 EA
    """

    try:
        symbol = symbol.upper().strip()
        conn   = get_db()

        q = fetch_quote(symbol)

        # If price invalid → HOLD
        if q["price"] <= 0:
            return "HOLD"

        # ───────────────── BUY CONDITION ─────────────────
        if CONFIG["auto_buy_enable"] and q["day_low"] > 0:
            buy_trigger = q["day_low"] * CONFIG["auto_buy_ratio"]

            if q["price"] <= buy_trigger:
                return "BUY"

        # ───────────────── SELL CONDITIONS ───────────────
        holding = conn.execute(
            "SELECT qty, avg_price FROM holdings WHERE symbol=?",
            (symbol,)
        ).fetchone()

        if holding and holding["qty"] > 0:

            avg_price = holding["avg_price"]

            # 🎯 Profit target
            if q["price"] >= avg_price * (1 + CONFIG["profit_target_pct"]):
                return "SELL"

            # 🛑 Stop loss
            if q["price"] <= avg_price * (1 - CONFIG["stop_loss_pct"]):
                return "SELL"

            # 📈 Near day high
            if q["day_high"] > 0:
                sell_trigger = q["day_high"] * CONFIG["auto_sell_ratio"]
                if q["price"] >= sell_trigger:
                    return "SELL"

        return "HOLD"

    except Exception as e:
        print("MT5 signal error:", e)
        return "HOLD"

@app.route("/api/add-funds", methods=["POST"])
def api_add_funds():
    try:
        d      = request.get_json(force=True)
        amount = float(d.get("amount", 0))
        if amount <= 0:
            return jsonify({"status":"error","error":"Amount must be positive."}), 400
        conn = get_db()
        conn.execute("UPDATE account SET balance=balance+? WHERE id=1", (amount,))
        conn.commit()
        bal = conn.execute("SELECT balance FROM account WHERE id=1").fetchone()["balance"]
        conn.close()
        return jsonify({"status":"ok","balance":round(bal,2)})
    except Exception as e:
        return jsonify({"status":"error","error":str(e)}), 500


# ════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    print("\n" + "="*60)
    print("  📈  Smart Demat Tracker — Auto Buy & Sell Engine")
    print("="*60)
    init_db()
    print(f"  🤖 AUTO-BUY  : {'ON' if CONFIG['auto_buy_enable'] else 'OFF'}"
      f"  → BUY near DAY LOW (≤ {int(CONFIG['auto_buy_ratio']*100)}% of Low)")
    print(f"  🤖 AUTO-SELL : {'ON' if CONFIG['auto_sell_enable'] else 'OFF'}"
      f"  → SELL via Profit / Stop-loss / Near DAY HIGH")
    print(f"\n  🌐  http://127.0.0.1:5000")
    print(f"  🛑  Stop: Ctrl+C")
    print("="*60 + "\n")
    app.run(debug=False, host="127.0.0.1", port=5000)