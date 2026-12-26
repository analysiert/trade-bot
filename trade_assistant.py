#!/usr/bin/env python3
"""Crypto trade assistant: says LONG, SHORT or WAIT, with reasons. It never places orders.

    python trade_assistant.py                      # scan the popular coins once (1h candles)
    python trade_assistant.py btc eth sol -i 15m   # your own coins / timeframe
    python trade_assistant.py btc --backtest       # how the rules did on past data
    python trade_assistant.py --watch              # scan again every 5 minutes

Needs Python 3.8+. Nothing to install, no API key.
"""
import argparse
import json
import os
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

SOURCES = {
    "binance": "https://data-api.binance.vision/api/v3/klines",
    "binanceus": "https://api.binance.us/api/v3/klines",
}
FEE = 0.001        # 0.1% per side
SLIPPAGE = 0.0005  # 0.05% per side
STOP_ATR = 1.5     # stop distance in ATRs
REWARD = 2.0       # target = 2x the stop distance
WARMUP = 250       # candles needed before indicators are trustworthy


GREEN, RED, YELLOW, GRAY = "92", "91", "93", "90"


def color(text, code):
    return "\033[%sm%s\033[0m" % (code, text) if sys.stdout.isatty() else text


BANNER = """
████████╗░█████╗░
╚══██╔══╝██╔══██╗
░░░██║░░░███████║
░░░██║░░░██╔══██║
░░░██║░░░██║░░██║
░░░╚═╝░░░╚═╝░░╚═╝
"""


def faded(art):
    """Dark grey at the top, fading to white at the bottom."""
    stops = [(80, 80, 80), (165, 165, 165), (255, 255, 255)]
    lines = art.strip("\n").split("\n")
    out = []
    for n, line in enumerate(lines):
        t = n / max(len(lines) - 1, 1) * (len(stops) - 1)
        i = min(int(t), len(stops) - 2)
        rgb = [round(x + (y - x) * (t - i)) for x, y in zip(stops[i], stops[i + 1])]
        out.append(color(line, "38;2;%d;%d;%d" % tuple(rgb)))
    return "\n".join(out)


def clear():
    if sys.stdout.isatty():
        os.system("cls" if os.name == "nt" else "clear")  # also turns on colors in Windows


def header(subtitle):
    clear()
    print(faded(BANNER))
    print(color("\n\n" + subtitle + "\n", GRAY))


def fetch(symbol, interval, total, source):
    """Return closed candles, oldest first."""
    rows, end = [], None
    while len(rows) < total + 1:
        q = {"symbol": symbol, "interval": interval, "limit": 1000}
        if end is not None:
            q["endTime"] = end
        url = SOURCES[source] + "?" + urllib.parse.urlencode(q)
        with urllib.request.urlopen(url, timeout=20) as r:
            batch = json.load(r)
        if not batch:
            break
        rows = batch + rows
        end = batch[0][0] - 1
        if len(batch) < 1000:
            break
    now = time.time() * 1000
    candles = [
        {"time": k[0], "open": float(k[1]), "high": float(k[2]),
         "low": float(k[3]), "close": float(k[4])}
        for k in rows if k[6] < now  # drop the candle that is still forming
    ]
    return candles[-total:]


def ema(values, n):
    out, a = [values[0]], 2 / (n + 1)
    for v in values[1:]:
        out.append(out[-1] + a * (v - out[-1]))
    return out


def wilder(values, n):
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + (v - out[-1]) / n)
    return out


def indicators(c):
    close = [x["close"] for x in c]
    diff = [0.0] + [close[i] - close[i - 1] for i in range(1, len(close))]
    gain = wilder([max(d, 0) for d in diff], 14)
    loss = wilder([max(-d, 0) for d in diff], 14)
    rsi = [50.0 if g + l == 0 else 100 * g / (g + l) for g, l in zip(gain, loss)]
    tr = [c[0]["high"] - c[0]["low"]] + [
        max(c[i]["high"] - c[i]["low"],
            abs(c[i]["high"] - close[i - 1]),
            abs(c[i]["low"] - close[i - 1]))
        for i in range(1, len(c))
    ]
    return {"ema20": ema(close, 20), "ema50": ema(close, 50),
            "ema200": ema(close, 200), "rsi": rsi, "atr": wilder(tr, 14)}


def signal(c, ind, i):
    """Decide using only candles up to and including i."""
    price, rsi = c[i]["close"], ind["rsi"][i]
    e20, e50, e200 = ind["ema20"][i], ind["ema50"][i], ind["ema200"][i]
    recent = range(i - 3, i + 1)
    dipped = any(c[j]["low"] <= ind["ema20"][j] for j in recent)
    popped = any(c[j]["high"] >= ind["ema20"][j] for j in recent)

    long_checks = [
        ("Big trend up (price above EMA200)", price > e200),
        ("Short trend up (EMA20 above EMA50)", e20 > e50),
        ("Recently pulled back to EMA20", dipped),
        ("Bounced: closed above EMA20 on a green candle", price > e20 and price > c[i]["open"]),
        ("RSI healthy, 45-68 (now %.0f)" % rsi, 45 <= rsi <= 68),
    ]
    short_checks = [
        ("Big trend down (price below EMA200)", price < e200),
        ("Short trend down (EMA20 below EMA50)", e20 < e50),
        ("Recently bounced up to EMA20", popped),
        ("Rejected: closed below EMA20 on a red candle", price < e20 and price < c[i]["open"]),
        ("RSI healthy, 32-55 (now %.0f)" % rsi, 32 <= rsi <= 55),
    ]
    if all(ok for _, ok in long_checks):
        return "LONG", long_checks
    if all(ok for _, ok in short_checks):
        return "SHORT", short_checks
    return "WAIT", long_checks if price > e200 else short_checks


def levels(side, entry, atr):
    d = STOP_ATR * atr
    s = 1 if side == "LONG" else -1
    return entry - s * d, entry + s * REWARD * d


def report(symbol, interval, c, account, risk_pct):
    ind = indicators(c)
    i = len(c) - 1
    side, checks = signal(c, ind, i)
    price = c[i]["close"]
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(c[i]["time"] / 1000))
    print(color("\n%s %s  |  close %.6g  |  candle %s" % (symbol, interval, price, when), GRAY))
    print(color("\n  %s\n" % side, "1;" + {"LONG": GREEN, "SHORT": RED}.get(side, YELLOW)))
    for text, ok in checks:
        print(color("  %s %s" % ("+" if ok else "-", text), GREEN if ok else GRAY))
    if side == "WAIT":
        print("No clean setup. Not trading is a valid choice.")
        return
    stop, target = levels(side, price, ind["atr"][i])
    risk_money = account * risk_pct / 100
    loss_per_coin = abs(price - stop) + price * 2 * (FEE + SLIPPAGE)
    qty = min(risk_money / loss_per_coin, account / price)  # never use leverage
    print("Entry about %.6g | Stop %.6g | Target %.6g" % (price, stop, target))
    print("Size: %.6g coins (%.2f USDT). Loss if stopped: about %.2f USDT"
          % (qty, qty * price, qty * loss_per_coin))
    if side == "SHORT":
        print("Note: you can't short on spot. That needs margin or futures.")


def live_price(symbol, source):
    url = SOURCES[source] + "?" + urllib.parse.urlencode(
        {"symbol": symbol, "interval": "1m", "limit": 1})
    with urllib.request.urlopen(url, timeout=20) as r:
        return float(json.load(r)[-1][4])


def check_position(pos, price, atr):
    """pos is what the user told us: side and entry price. Stop/target are set once."""
    side, entry = pos["side"], pos["entry"]
    if "stop" not in pos:
        pos["stop"], pos["target"] = levels(side, entry, atr)
    s = 1 if side == "LONG" else -1
    print("\nYOUR %s from %.6g | price now %.6g | %+.2f%% before fees"
          % (side, entry, price, s * (price - entry) / entry * 100))
    print("Suggested stop %.6g | target %.6g" % (pos["stop"], pos["target"]))
    if s * (price - pos["stop"]) <= 0:
        print(color("\a!!! PAST THE STOP: the plan says close it.", RED))
    elif s * (price - pos["target"]) >= 0:
        print(color("\a*** TARGET REACHED: the plan says take profit.", GREEN))
    else:
        print("Between stop and target: the plan says hold.")


def ask_position():
    while True:
        side = input("Are you in a trade? (long / short / Enter for no)\n> ").strip().upper()
        if side in ("", "NO", "N"):
            return None
        if side in ("LONG", "SHORT"):
            break
        print("Type long, short, or just press Enter.")
    symbol = []
    while not symbol:
        symbol = pairs(input("Which coin is it?\n> "))
    symbol = symbol[0]
    while True:
        try:
            entry = float(input("What price did you get in at?\n> ").replace(",", "").replace("$", ""))
            if entry > 0:
                return {"symbol": symbol, "side": side, "entry": entry}
        except ValueError:
            pass
        print("Type a number, like 65000")


def backtest(c, risk_pct):
    """Enter at the next candle's open. If stop and target hit in one candle, count the stop."""
    ind = indicators(c)
    equity, peak, max_dd = 1.0, 1.0, 0.0
    results, pos = [], None
    for i in range(WARMUP, len(c)):
        k = c[i]
        if pos is None:
            side, _ = signal(c, ind, i - 1)
            if side == "WAIT":
                continue
            entry = k["open"]
            stop, target = levels(side, entry, ind["atr"][i - 1])
            pos = (side, entry, stop, target)
        side, entry, stop, target = pos
        s = 1 if side == "LONG" else -1
        exit_price = None
        if (k["low"] <= stop) if s == 1 else (k["high"] >= stop):
            # a gap through the stop fills at the open, which is worse
            exit_price = min(stop, k["open"]) if s == 1 else max(stop, k["open"])
        elif (k["high"] >= target) if s == 1 else (k["low"] <= target):
            exit_price = target
        if exit_price is None:
            continue
        cost = (entry + exit_price) * (FEE + SLIPPAGE)
        pnl = s * (exit_price - entry) - cost
        planned = abs(entry - stop) + entry * 2 * (FEE + SLIPPAGE)
        size = min(equity * risk_pct / 100 / planned, equity / entry)
        equity += size * pnl
        results.append((side, pnl))
        peak = max(peak, equity)
        max_dd = max(max_dd, 1 - equity / peak)
        pos = None
    return results, equity, max_dd


def print_backtest(c, risk_pct):
    results, equity, max_dd = backtest(c, risk_pct)
    days = (c[-1]["time"] - c[WARMUP]["time"]) / 86400000
    print("\nBacktest over %.0f days, fees and slippage included" % days)
    for name in ("LONG", "SHORT", None):
        r = [p for side, p in results if name is None or side == name]
        wins = sum(p > 0 for p in r)
        print("  %-5s trades: %4d  win rate: %s"
              % (name or "ALL", len(r), "%.0f%%" % (100 * wins / len(r)) if r else "-"))
    print("  Account change: %+.1f%%   Worst drop: %.1f%%" % ((equity - 1) * 100, max_dd * 100))
    move = c[-1]["close"] / c[WARMUP]["close"] - 1
    print("  Just holding the coin: %+.1f%%" % (move * 100))
    if len(results) < 100:
        print("  Fewer than 100 trades: too few to trust either way.")
    elif equity <= 1:
        print("  These rules LOST money here. Don't trade them with real money.")


def wait_or_stop(seconds):
    """Wait, but return True as soon as Shift+X (a capital X) is pressed."""
    end = time.time() + seconds
    try:
        import msvcrt  # Windows
    except ImportError:
        msvcrt = None
    if msvcrt:
        while msvcrt.kbhit():  # ignore keys pressed before the wait
            msvcrt.getwch()
        while time.time() < end:
            while msvcrt.kbhit():
                if msvcrt.getwch() == "X":
                    return True
            time.sleep(0.1)
        return False
    if not sys.stdin.isatty():
        time.sleep(seconds)
        return False
    import select  # Mac / Linux
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)  # read single keys without needing Enter
        termios.tcflush(fd, termios.TCIFLUSH)
        while time.time() < end:
            if select.select([fd], [], [], 0.2)[0] and b"X" in os.read(fd, 100):
                return True
        return False
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


COINS = "BTC,ETH,SOL,LTC,XRP,BNB,DOGE,ADA,AVAX,LINK,DOT,BCH"


def pairs(text):
    """'btc, eth sol' -> ['BTCUSDT', 'ETHUSDT', 'SOLUSDT']"""
    names = text.upper().replace("/", "").replace(",", " ").split()
    return list(dict.fromkeys(n if n.endswith("USDT") else n + "USDT" for n in names))


def get_data(symbol, interval, total, source):
    """Fetch from the chosen exchange, or the other one if that fails."""
    other = "binanceus" if source == "binance" else "binance"
    try:
        return fetch(symbol, interval, total, source), source
    except (urllib.error.URLError, OSError, ValueError):
        return fetch(symbol, interval, total, other), other


def animate(text, done):
    """Show 'text .', 'text . .', 'text . . .' until done is set."""
    n = 0
    while True:
        dots = " ." * (n % 3 + 1)
        print("\r" + color(text + dots.ljust(6), GRAY), end="", flush=True)
        n += 1
        if done.wait(0.4):
            break
    print()


def scan(symbols, a, position, seen):
    """Check every coin once and print the ones with an entry."""
    found, waiting, failed, mine = [], [], [], None
    text = "Scanning %d coins" % len(symbols)
    done, spinner = threading.Event(), None
    if sys.stdout.isatty():
        spinner = threading.Thread(target=animate, args=(text, done), daemon=True)
        spinner.start()
    else:
        print(text + "...")
    try:
        for symbol in symbols:
            try:
                c, source = get_data(symbol, a.interval, 1000, a.source)
                if len(c) <= WARMUP:
                    raise ValueError("not enough history")
                ind = indicators(c)
                side, _ = signal(c, ind, len(c) - 1)
                holding = position and position["symbol"] == symbol
                if side != "WAIT" or holding:
                    price = live_price(symbol, source)
            except (urllib.error.URLError, OSError, ValueError):
                failed.append(symbol)
                continue
            if holding:
                mine = (price, ind["atr"][-1])
            if side == "WAIT":
                waiting.append(symbol[:-4])
            else:
                found.append((symbol, side, c[-1], ind["atr"][-1], price))
    finally:  # stop the animation even if something goes wrong
        done.set()
        if spinner:
            spinner.join()

    alerts = []
    for symbol, side, candle, atr, price in found:
        entry = candle["close"]
        stop, target = levels(side, entry, atr)
        s = 1 if side == "LONG" else -1
        if s * (price - stop) <= 0 or s * (price - target) >= 0:
            print(color("\n%s had a %s signal but price already moved past it. Skip."
                        % (symbol[:-4], side), GRAY))
            continue
        new = (symbol, side, candle["time"]) not in seen
        seen.add((symbol, side, candle["time"]))
        loss = abs(entry - stop) + entry * 2 * (FEE + SLIPPAGE)
        qty = min(a.account * a.risk / 100 / loss, a.account / entry)
        print(color("\n%s>>> %s: you can %s this coin%s"
                    % ("\a" if new else "", symbol[:-4], side, "  (NEW)" if new else ""),
                    "1;" + (GREEN if side == "LONG" else RED)))
        print("    Entry %.6g  (price now %.6g)" % (entry, price))
        print("    Stop loss %.6g  |  Target %.6g" % (stop, target))
        print("    Size %.6g %s (%.2f USDT)" % (qty, symbol[:-4], qty * entry))
        if side == "SHORT":
            print(color("    Shorting needs futures or margin.", GRAY))
        if new:
            alerts.append("%s **%s: you can %s this coin** (%s)\n"
                          "Entry %.6g | price now %.6g\nStop loss %.6g | Target %.6g"
                          % ("\U0001F7E2" if side == "LONG" else "\U0001F534", symbol[:-4], side,
                             a.interval, entry, price, stop, target))

    if not found:
        print(color("\nNo entries right now.", YELLOW))
    if waiting:
        print(color("\nWaiting: " + " ".join(waiting), GRAY))
    if failed:
        print(color("No data for: " + " ".join(x[:-4] for x in failed), RED))
    if position:
        if mine:
            check_position(position, *mine)
        else:
            print(color("Could not check your %s trade!" % position["symbol"], RED))
    return alerts, len(failed)


def send_discord(text):
    url = os.environ.get("DISCORD_WEBHOOK", "").strip()
    if not url:
        raise SystemExit("DISCORD_WEBHOOK is not set.")
    request = urllib.request.Request(
        url, data=json.dumps({"content": text[:2000],
                         "allowed_mentions": {"parse": ["everyone"]}}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "trade-assistant"})
    try:
        urllib.request.urlopen(request, timeout=20).close()
    except (urllib.error.URLError, ValueError) as e:
        # never print the webhook address: logs can be public
        raise SystemExit("Discord refused the message (%s)" % getattr(e, "code", "network or bad URL"))
    time.sleep(1)  # stay under Discord's rate limit


LOOKBACK = 8  # candles to re-check, so late or skipped runs don't lose entries


def missed_entry(symbol, c, seen):
    """Newest unsent entry in the last LOOKBACK candles that is still open, or None."""
    ind = indicators(c)
    for i in range(len(c) - 1, len(c) - 1 - LOOKBACK, -1):
        side, _ = signal(c, ind, i)
        if side == "WAIT":
            continue
        if (symbol, side, c[i]["time"]) in seen:
            return None  # nothing newer than what was already sent
        entry = c[i]["close"]
        stop, target = levels(side, entry, ind["atr"][i])
        up = side == "LONG"
        over = any((k["low"] <= stop or k["high"] >= target) if up else
                   (k["high"] >= stop or k["low"] <= target) for k in c[i + 1:])
        if over:
            return None  # already hit the stop or target, too late
        return {"side": side, "time": c[i]["time"], "age": len(c) - 1 - i, "entry": entry,
                "stop": stop, "target": target, "rsi": ind["rsi"][i]}
    return None


def describe(symbol, e, price, c, a):
    """The Discord message for one entry."""
    up = e["side"] == "LONG"
    cost = 2 * (FEE + SLIPPAGE) * 100
    win = abs(e["target"] - e["entry"]) / e["entry"] * 100 - cost
    loss = abs(e["entry"] - e["stop"]) / e["entry"] * 100 + cost
    results = backtest(c, a.risk)[0]
    wins = sum(pnl > 0 for _, pnl in results)
    past = ("%d of %d recent trades won" % (wins, len(results))) if results else "no recent trades"
    minutes = {"5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}[a.interval]
    age = "" if e["age"] == 0 else " | found late, about %d min old" % (e["age"] * minutes)
    return ("%s **%s: you can %s this coin** (%s%s)\n"
            "Entry %.6g | price now %.6g\nStop loss %.6g | Target %.6g\n"
            "After fees: win %+.2f%% | loss -%.2f%%\n"
            "Why: %s trend, %s off EMA20, RSI %.0f\nHistory: %s"
            % ("\U0001F7E2" if up else "\U0001F534", symbol[:-4], e["side"], a.interval, age,
               e["entry"], price, e["stop"], e["target"], win, loss,
               "up" if up else "down", "bounce" if up else "rejection", e["rsi"], past))


def discord_run(symbols, a, state_file="seen.json"):
    """One scan. Send entries that have not been sent, plus one status message a day."""
    try:
        with open(state_file) as f:
            data = json.load(f)
        if isinstance(data, list):  # file saved by the older version
            data = {"seen": data, "day": ""}
        seen, day = {tuple(x) for x in data["seen"]}, data["day"]
    except (OSError, ValueError, KeyError):
        seen, day = set(), ""

    def save():
        with open(state_file, "w") as f:
            json.dump({"seen": sorted(seen, key=lambda x: x[2])[-500:], "day": day}, f)

    checked = 0
    for symbol in symbols:
        try:
            c, source = get_data(symbol, a.interval, 1000, a.source)
            if len(c) <= WARMUP:
                raise ValueError("not enough history")
            checked += 1
            e = missed_entry(symbol, c, seen)
            if not e:
                continue
            price = live_price(symbol, source)
        except (urllib.error.URLError, OSError, ValueError) as error:
            print("No data for %s: %s" % (symbol, error))
            continue
        s = 1 if e["side"] == "LONG" else -1
        if s * (price - e["stop"]) <= 0 or s * (price - e["target"]) >= 0:
            continue
        send_discord("@everyone\n" + describe(symbol, e, price, c, a))
        seen.add((symbol, e["side"], e["time"]))
        save()  # save right away so a later failure can't cause a repeat
        print("Sent %s %s" % (symbol, e["side"]))

    if not checked:
        raise SystemExit("Could not get data for any coin.")
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" or today != day:
        send_discord("Trade Assistant is running. Checked %d of %d coins on %s."
                     % (checked, len(symbols), a.interval))
        day = today
    save()
    print("Checked %d coins." % checked)


def main(position=None):
    p = argparse.ArgumentParser(description="LONG / SHORT scanner (no orders are placed)")
    p.add_argument("symbols", nargs="*", help="coins, e.g. btc eth sol (default: a popular list)")
    p.add_argument("-i", "--interval", default="1h", choices=["5m", "15m", "1h", "4h", "1d"])
    p.add_argument("--source", default="binance", choices=list(SOURCES))
    p.add_argument("--account", type=float, default=1000, help="your account size in USDT")
    p.add_argument("--risk", type=float, default=0.5, help="percent risked per trade")
    p.add_argument("--backtest", action="store_true")
    p.add_argument("--candles", type=int, default=5000, help="history length for backtest")
    p.add_argument("--watch", action="store_true", help="update every 5 minutes")
    p.add_argument("--discord", action="store_true", help="scan once, send new entries to Discord")
    a = p.parse_args()
    if not 0 < a.risk <= 1:
        p.error("--risk must be above 0 and at most 1")
    symbols = pairs(" ".join(a.symbols) or COINS)
    if position and position["symbol"] not in symbols:
        symbols.append(position["symbol"])

    if a.backtest:
        for symbol in symbols:
            try:
                c, _ = get_data(symbol, a.interval, max(a.candles, 1000), a.source)
            except (urllib.error.URLError, OSError, ValueError) as e:
                print("No data for %s: %s" % (symbol, e))
                continue
            if len(c) > WARMUP:
                print("\n=== %s ===" % symbol)
                print_backtest(c, a.risk)
        return

    if a.discord:
        discord_run(symbols, a)
        return

    seen = set()
    while True:
        if a.watch:
            header("checked at %s, updates every 5 min" % time.strftime("%H:%M:%S"))
        scan(symbols, a, position, seen)
        if not a.watch:
            return
        print("\nNext scan in 5 minutes. Press Shift+X to stop.")
        if wait_or_stop(300):
            print("\nStopped.")
            return


def run():
    double_clicked = len(sys.argv) == 1  # no options given: ask, and keep the window open
    try:
        if double_clicked:
            header("LONG / SHORT / WAIT helper. It never places orders.")
            coins = input("Coins? (Enter for %s, or type your own)\n> " % COINS.lower()).strip()
            tf = input("Timeframe? 5m 15m 1h 4h 1d (Enter for 1h)\n> ").strip() or "1h"
            sys.argv += (pairs(coins) if coins else []) + ["-i", tf, "--watch"]
            main(ask_position())
        else:
            main()
    except KeyboardInterrupt:
        print("\nStopped.")
    except SystemExit as e:
        if not double_clicked:
            raise
        if isinstance(e.code, str):
            print(e.code)
    except Exception:
        if not double_clicked:
            raise
        traceback.print_exc()
    if double_clicked:
        try:
            input("\nPress Enter to close...")
        except (EOFError, KeyboardInterrupt):
            pass


if __name__ == "__main__":
    run()
