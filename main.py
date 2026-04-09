from flask import Flask, jsonify, render_template
import MetaTrader5 as mt5
from datetime import datetime

app = Flask(__name__)

# ==========================================================
# CONNECT TO MT5
# ==========================================================

def initialize_mt5():
    if not mt5.initialize():
        print("❌ MT5 Initialization Failed")
        print(mt5.last_error())
        return False
    print("✅ MT5 Connected")
    return True


# ==========================================================
# FRONTEND
# ==========================================================

@app.route("/")
def index():
    return render_template("index_mt5.html")


# ==========================================================
# GET OPEN POSITIONS (Toolbox → Trade tab)
# ==========================================================

@app.route("/api/trades")
def get_trades():

    positions = mt5.positions_get()

    if positions is None:
        return jsonify([])

    trade_list = []

    for pos in positions:

        trade_list.append({
            "symbol": pos.symbol,
            "ticket": pos.ticket,
            "time": datetime.fromtimestamp(pos.time).strftime("%Y-%m-%d %H:%M:%S"),
            "type": "BUY" if pos.type == 0 else "SELL",
            "volume": pos.volume,
            "price": pos.price_open,
            "sl": pos.sl,
            "tp": pos.tp,
            "current_price": pos.price_current,
            "profit": pos.profit
        })

    return jsonify(trade_list)


# ==========================================================
if __name__ == "__main__":
    print("🚀 MT5 Direct Connector Running")
    initialize_mt5()
    app.run(debug=False, host="127.0.0.1", port=5000)