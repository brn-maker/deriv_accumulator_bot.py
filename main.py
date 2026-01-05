# deriv_accumulator_bot.py
import json
import time
import threading
from websocket import WebSocketApp

# === USER CONFIG ===
API_TOKEN = "CFSvhszg2r9z8FA"          # <<< replace with your VIRTUAL account token
SYMBOL = "R_100"                           # Volatility 100 (1s)
STAKE = 1000                            # USD per trade
GROWTH_RATE = 0.04                         # Growth rate per tick (0.01 = 1%, up to 0.05 = 5%)
TARGET_PROFIT_USD = 100                # cash out when profit (USD) reaches this
COOLDOWN_SECONDS = 2                       # minimal seconds between trades
MOMENTUM_TICKS = 5                         # number of ticks to check for momentum
MAX_CONSECUTIVE_LOSSES_BEFORE_PAUSE = 3
PAUSE_SECONDS_AFTER_LOSS_STREAK = 60       # cooldown after hitting loss streak
# ====================

class AccumulatorBot:
    def __init__(self):
        self.ws = None
        self.last_ticks = []              # list of floats (last tick prices)
        self.trade_open = False
        self.current_contract_id = None
        self.last_trade_time = 0
        self.consecutive_losses = 0
        self.total_profit_today = 0.0
        self.running = True

    def on_open(self, ws):
        print("[open] Connected -> authorizing...")
        ws.send(json.dumps({"authorize": API_TOKEN}))

    def on_message(self, ws, message):
        try:
            data = json.loads(message)
        except Exception as e:
            print("[msg] Failed to parse message:", e)
            return

        msg_type = data.get("msg_type")

        if msg_type == "authorize":
            print("[authorize] Authorized. Subscribing to ticks for", SYMBOL)
            ws.send(json.dumps({"ticks": SYMBOL, "subscribe": 1}))

        elif msg_type == "tick":
            tick = data.get("tick")
            if tick and tick.get("symbol") == SYMBOL:
                quote = float(tick["quote"])
                print(f"[tick] Received tick: {quote}, trade_open={self.trade_open}")
                self.handle_new_tick(quote)

        elif msg_type == "proposal":
            if "error" in data:
                print("[proposal][error]", data["error"].get("message"))
                # Reset trade state on proposal error to allow retries
                self.trade_open = False
                self.current_contract_id = None
            else:
                prop = data.get("proposal")
                if prop:
                    self.buy_proposal(ws, prop)

        elif msg_type == "buy":
            buy = data.get("buy")
            if buy:
                contract_id = buy.get("contract_id")
                print(f"[buy] Bought contract_id={contract_id}. Subscribing to open contract updates.")
                self.trade_open = True
                self.current_contract_id = contract_id
                ws.send(json.dumps({"proposal_open_contract": 1, "contract_id": contract_id, "subscribe": 1}))

        elif msg_type == "proposal_open_contract":
            poc = data.get("proposal_open_contract")
            if poc:
                self.handle_open_contract_update(ws, poc)

        elif msg_type == "sell":
            sell = data.get("sell")
            if sell:
                print("[sell] Sell response:", sell)
                self.on_contract_closed(sell)  # Treat sell response as contract closure

        elif msg_type == "error":
            print("[error]", data.get("error"))
            # Reset state on certain errors to prevent stalling
            if "Contract not found" in str(data.get("error")):
                print("[error] Contract not found, resetting trade state.")
                self.trade_open = False
                self.current_contract_id = None

    def on_error(self, ws, error):
        print("[error]", error)

    def on_close(self, ws, close_status_code, close_msg):
        print(f"[close] Connection closed: {close_status_code} - {close_msg}")
        self.trade_open = False  # Ensure trade state resets on disconnect
        self.current_contract_id = None

    def handle_new_tick(self, price):
        self.last_ticks.append(price)
        if len(self.last_ticks) > MOMENTUM_TICKS:
            self.last_ticks.pop(0)

        if not self.trade_open:
            now = time.time()
            if now - self.last_trade_time < COOLDOWN_SECONDS:
                print(f"[cooldown] Waiting {COOLDOWN_SECONDS - (now - self.last_trade_time):.1f}s before next trade.")
                return
            if self.consecutive_losses >= MAX_CONSECUTIVE_LOSSES_BEFORE_PAUSE:
                print("[pause] Loss streak reached. Pausing for", PAUSE_SECONDS_AFTER_LOSS_STREAK, "seconds.")
                time.sleep(PAUSE_SECONDS_AFTER_LOSS_STREAK)
                self.consecutive_losses = 0
                return

            if len(self.last_ticks) >= MOMENTUM_TICKS:
                increasing = all(self.last_ticks[i] < self.last_ticks[i+1] for i in range(len(self.last_ticks)-1))
                decreasing = all(self.last_ticks[i] > self.last_ticks[i+1] for i in range(len(self.last_ticks)-1))
                if increasing:
                    print("[momentum] Detected UP momentum. Attempting accumulator BUY (UP).")
                    self.request_accumulator_proposal(direction="UP")
                elif decreasing:
                    print("[momentum] Detected DOWN momentum. Attempting accumulator BUY (DOWN).")
                    self.request_accumulator_proposal(direction="DOWN")

    def request_accumulator_proposal(self, direction="UP"):
        proposal = {
            "proposal": 1,
            "amount": float(STAKE),
            "basis": "stake",
            "contract_type": "ACCU",
            "currency": "USD",
            "symbol": SYMBOL,
            "growth_rate": GROWTH_RATE,
            "limit_order": {
                "take_profit": TARGET_PROFIT_USD  # Auto-sell at profit target
            }
        }
        print("[proposal] Sending proposal request:", proposal)
        self.ws.send(json.dumps(proposal))

    def buy_proposal(self, ws, proposal):
        try:
            proposal_id = proposal.get("id")
            ask_price = float(proposal.get("ask_price"))
            print(f"[proposal] Received proposal id={proposal_id} ask_price={ask_price}. Buying...")
            buy_request = {"buy": proposal_id, "price": ask_price}
            ws.send(json.dumps(buy_request))
            self.last_trade_time = time.time()
        except Exception as e:
            print("[buy_proposal] Exception:", e)
            self.trade_open = False  # Reset on buy failure

    def handle_open_contract_update(self, ws, poc):
        contract_id = poc.get("contract_id")
        is_sold = poc.get("is_sold", False)
        profit_raw = poc.get("profit")
        try:
            profit = float(profit_raw) if profit_raw is not None else 0.0
        except:
            profit = 0.0

        print(f"[poc] contract_id={contract_id} profit={profit} is_sold={is_sold} status={poc.get('status')}")

        if is_sold:
            print("[poc] Contract closed. Final:", poc)
            self.on_contract_closed(poc)
            return

        # Backup manual sell if take_profit fails (rare with limit_order)
        if profit >= TARGET_PROFIT_USD:
            print(f"[poc] Profit target reached (${profit:.2f}). Selling (cash out)...")
            ws.send(json.dumps({"sell": contract_id}))

    def on_contract_closed(self, poc):
        profit_raw = poc.get("profit")
        try:
            profit = float(profit_raw) if profit_raw is not None else 0.0
        except:
            profit = 0.0

        self.total_profit_today += profit
        if profit <= 0:
            self.consecutive_losses += 1
            print(f"[result] LOSS or zero: {profit}. Consecutive losses: {self.consecutive_losses}")
        else:
            print(f"[result] PROFIT: {profit}. Resetting consecutive losses.")
            self.consecutive_losses = 0

        # Ensure trade state is reset
        self.trade_open = False
        self.current_contract_id = None
        self.last_trade_time = time.time()
        print("[state] Trade state reset, ready for new trade.")

    def start(self):
        url = "wss://ws.derivws.com/websockets/v3?app_id=1089"
        self.ws = WebSocketApp(url,
                               on_open=self.on_open,
                               on_message=self.on_message,
                               on_error=self.on_error,
                               on_close=self.on_close)
        print("[start] Running bot. Press Ctrl+C to stop.")
        try:
            self.ws.run_forever()
        except KeyboardInterrupt:
            print("[stop] Keyboard interrupt received. Stopping.")
            self.running = False
        except Exception as e:
            print("[start] Exception in run_forever:", e)
            self.running = False
            self.trade_open = False  # Reset on crash

if __name__ == "__main__":
    bot = AccumulatorBot()
    bot.start()
