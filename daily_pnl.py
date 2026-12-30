"""
daily_pnl.py
──────────────────────────────────────────────────────────────
평일 아침 한 번, 미국주식·한국주식(비트코인은 INCLUDE_BTC) 자동매매의 '지난 리포트 이후' 수익을 텔레그램으로 보냅니다.
(EC2 크론 `50 23 * * 0-4` = 평일 08:50 KST — 서버가 06:30~08:40 KST·주말에 꺼져 있어서 켜진 직후)

  미국주식 : trades_us.jsonl (monitor.py가 포지션 종료 때 기록) → 기간 안에 끝난 거래의 실현손익
             + SSM /scanner/positions 의 보유 종목 평가손익 (토스 현재가)
  한국주식 : trades_kr.jsonl (monitor_kr.py 기록) + SSM /scanner-kr/positions — 미국과 같은 방식
  비트코인 : (INCLUDE_BTC=True 일 때만, 2026-12-22 중단) ~/btc-bot/state_live.json 의 원화·BTC 수량 × 업비트 현재가 = 평가금액
             → 지난 리포트 대비 증감, 시작 예산 대비 누적 수익률, 기간 안 매매 내역(logs/trades_live.csv)

  · 주식 실현손익은 토스 주문 내역(GET /api/v1/orders)의 실제 체결 금액·수수료·세금으로 계산
    조회 실패·수량 불일치면 기록된 추정치(종료 감지 시점 현재가)를 쓰고 '추정'으로 표시
  · 리포트를 보낸 시각과 비트코인 평가금액을 daily_pnl_state.json 에 저장 → 다음 리포트의 기준

환경변수 (서버 .env): TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, TOSS_CLIENT_ID, TOSS_CLIENT_SECRET, AWS_REGION

실행
  python daily_pnl.py             # 실제 발송 (크론)
  python daily_pnl.py --dry-run   # 텔레그램·상태 저장 없이 메시지만 출력
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "daily_pnl_state.json")
US_TRADES = os.path.join(HERE, "trades_us.jsonl")
KR_TRADES = os.path.join(HERE, "trades_kr.jsonl")
BTC_DIR = os.path.expanduser("~/btc-bot")
INCLUDE_BTC = False   # 비트코인 자동매매 중단(2026-12-22) → 리포트에서 제외. 재개하면 True
KST = ZoneInfo("Asia/Seoul")
HELD = ("OPEN", "BREAKEVEN")
WAITING = ("APPROVED", "PENDING")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}Z] {msg}", flush=True)


def parse_utc(iso: str) -> datetime:
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def signed(x: float, unit: str) -> str:
    """+$12.34 / -1,234원 형태."""
    sign = "+" if x >= 0 else "-"
    return f"{sign}${abs(x):,.2f}" if unit == "$" else f"{sign}{abs(x):,.0f}원"


def pct(now: float, base: float) -> str:
    return f"{(now / base - 1) * 100:+.1f}%" if base else "-"


# ════════════════════════════════════════════════════════════
# 상태 (지난 리포트 시각·비트코인 평가금액)
# ════════════════════════════════════════════════════════════
def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save_state(st: dict) -> None:
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


# ════════════════════════════════════════════════════════════
# 주식 (미국·한국 공통)
# ════════════════════════════════════════════════════════════
def closed_trades(path: str, start: datetime, end: datetime) -> list[dict]:
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    t = parse_utc(rec["closed_at"])
                except (ValueError, KeyError):
                    continue
                if start < t <= end:
                    out.append(rec)
    except FileNotFoundError:
        pass
    return out


def actual_trade(rec: dict, orders: list[dict]) -> dict | None:
    """종료 기록 1건에 맞는 실제 체결을 찾아 pnl(수수료·세금 뺀 값)·cost(매수 금액)를 계산. 못 맞추면 None."""
    limit = parse_utc(rec["closed_at"]) + timedelta(minutes=2)
    fills = []
    for o in orders:
        ex = o.get("execution") or {}
        if o.get("symbol") != rec["symbol"] or float(ex.get("filledQuantity") or 0) <= 0:
            continue
        t = datetime.fromisoformat(ex["filledAt"])
        if t <= limit:
            fills.append((t, o["side"], float(ex["filledQuantity"]), float(ex["filledAmount"]),
                          float(ex["commission"]) + float(ex["tax"])))
    buys = [f for f in fills if f[1] == "BUY"]
    if not buys:
        return None
    buy = max(buys)
    sells = [f for f in fills if f[1] == "SELL" and f[0] > buy[0]]      # 나눠서 팔린 경우 합산
    qty = float(rec["qty"])
    if abs(buy[2] - qty) > 1e-6 or abs(sum(f[2] for f in sells) - qty) > 1e-6:
        return None
    pnl = sum(f[3] - f[4] for f in sells) - buy[3] - buy[4]
    return {**rec, "pnl": pnl, "cost": buy[3], "actual": True}


def with_actual_fills(trades: list[dict], orders_of) -> list[dict]:
    """실제 체결로 바꾼 거래 목록. 실패한 거래는 기록된 추정치 그대로."""
    out = []
    for rec in trades:
        real = None
        try:
            real = actual_trade(rec, orders_of(rec["symbol"], parse_utc(rec["closed_at"])))
            if real is None:
                log(f"{rec['symbol']} 실제 체결을 맞추지 못함 → 추정치 사용")
        except Exception as e:
            log(f"{rec.get('symbol')} 체결 내역 조회 실패 → 추정치 사용: {type(e).__name__}: {e}")
        out.append(real or rec)
    return out


def stock_section(title: str, unit: str, trades: list[dict], positions: dict | None,
                  price_of) -> tuple[list[str], float]:
    """(메시지 줄들, 실현손익 합계). price_of(symbol) → 현재가 (실패 시 예외)."""
    lines = [title]
    realized = sum(t["pnl"] for t in trades if t.get("pnl") is not None)
    if trades:
        about = "" if all(t.get("actual") for t in trades) else "약 "
        lines.append(f" 실현손익 {about}{signed(realized, unit)} ({len(trades)}건)")
        for t in trades:
            name = t.get("name") or t["symbol"]
            if t.get("pnl") is None:
                lines.append(f"  · {name}: 매도가 확인 실패 (토스 앱에서 확인)")
            else:
                cost = t.get("cost") or float(t["buy_price"]) * float(t["qty"])
                est = "" if t.get("actual") else " (추정)"
                lines.append(f"  · {name} {pct(cost + t['pnl'], cost)} {signed(t['pnl'], unit)}{est}")
    else:
        lines.append(" 실현손익: 종료된 거래 없음")

    if positions is None:
        lines.append(" 보유 종목: 조회 실패")
        return lines, realized
    held = {s: p for s, p in positions.items() if p.get("status") in HELD}
    waiting = [s for s, p in positions.items() if p.get("status") in WAITING]
    if held:
        unreal_total = 0.0
        rows = []
        for sym, p in held.items():
            name = p.get("name") or sym
            buy, qty = float(p.get("buy_price") or 0), float(p.get("quantity") or 0)
            try:
                cur = price_of(sym)
            except Exception as e:
                log(f"{sym} 현재가 조회 실패: {e}")
                rows.append(f"  · {name} {qty:g}주: 현재가 조회 실패")
                continue
            unreal = (cur - buy) * qty
            unreal_total += unreal
            rows.append(f"  · {name} {qty:g}주 {pct(cur, buy)} ({signed(unreal, unit)})")
        lines.append(f" 보유 평가손익 {signed(unreal_total, unit)} ({len(held)}종목)")
        lines += rows
    else:
        lines.append(" 보유 종목: 없음")
    if waiting:
        lines.append(f" 매수 대기: {', '.join(positions[s].get('name') or s for s in waiting)}")
    return lines, realized


def load_ssm_positions(key: str) -> dict | None:
    try:
        import boto3
        ssm = boto3.client("ssm", region_name=os.environ.get("AWS_REGION", "ap-northeast-2"))
        value = ssm.get_parameter(Name=key)["Parameter"]["Value"]
        return json.loads(value) if value.strip() else {}
    except Exception as e:
        if type(e).__name__ == "ParameterNotFound":
            return {}
        log(f"SSM {key} 조회 실패: {type(e).__name__}: {e}")
        return None


# ════════════════════════════════════════════════════════════
# 비트코인 (업비트 봇 상태 파일 + 공개 시세)
# ════════════════════════════════════════════════════════════
def upbit_price(market: str = "KRW-BTC") -> float:
    url = "https://api.upbit.com/v1/ticker?" + urllib.parse.urlencode({"markets": market})
    with urllib.request.urlopen(url, timeout=10) as r:
        return float(json.loads(r.read())[0]["trade_price"])


def btc_trades(start: datetime, end: datetime) -> list[list[str]]:
    path = os.path.join(BTC_DIR, "logs", "trades_live.csv")
    out = []
    try:
        with open(path, encoding="utf-8-sig") as f:
            for row in list(csv.reader(f))[1:]:
                try:
                    t = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
                except (ValueError, IndexError):
                    continue
                if start < t <= end and row[1] != "점검":
                    out.append(row)
    except FileNotFoundError:
        pass
    return out


def btc_section(prev_equity: float | None, start: datetime, end: datetime) -> tuple[list[str], float | None]:
    lines = ["₿ 비트코인"]
    try:
        with open(os.path.join(BTC_DIR, "state_live.json"), encoding="utf-8") as f:
            st = json.load(f)
        price = upbit_price()
    except Exception as e:
        lines.append(f" 조회 실패: {type(e).__name__}: {e}")
        return lines, None
    krw, btc, budget = float(st.get("krw") or 0), float(st.get("btc") or 0), float(st.get("budget") or 0)
    equity = krw + btc * price
    if prev_equity is not None:
        lines.append(f" 지난 리포트 대비 {signed(equity - prev_equity, '원')} ({pct(equity, prev_equity)})")
    lines.append(f" 평가금액 {equity:,.0f}원 · 시작 예산 대비 {pct(equity, budget)}")
    lines.append(f" 보유 {'BTC ' + format(btc, '.6f') + ' (비중 ' + format(btc * price / equity * 100, '.0f') + '%)' if btc > 0 and equity else '없음 (전액 현금)'}")
    if st.get("halted"):
        lines.append(" ⚠️ 손실 한도로 정지된 상태")
    for row in btc_trades(start, end):
        lines.append(f"  · {row[0][5:16]} {row[1]} {float(row[3]):,.0f}원 @ {float(row[2]):,.0f}")
    return lines, equity


# ════════════════════════════════════════════════════════════
# 메인
# ════════════════════════════════════════════════════════════
def send(text: str) -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("TELEGRAM_TOKEN / TELEGRAM_CHAT_ID 없음")
    data = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": text}).encode()
    urllib.request.urlopen(
        urllib.request.Request(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", data=data),
        timeout=15)


def build_report(now: datetime, state: dict, price_getter, orders_getter) -> tuple[str, float | None]:
    start = parse_utc(state["last_report"]) if state.get("last_report") else now - timedelta(days=1)
    k0, k1 = start.astimezone(KST), now.astimezone(KST)
    wd = "월화수목금토일"
    head = [f"📒 일일 수익 리포트 ({k1:%m/%d}({wd[k1.weekday()]}) {k1:%H:%M})",
            f"기간: {k0:%m/%d %H:%M} ~ {k1:%m/%d %H:%M}", ""]

    us = with_actual_fills(closed_trades(US_TRADES, start, now), orders_getter)
    kr = with_actual_fills(closed_trades(KR_TRADES, start, now), orders_getter)
    us_lines, _ = stock_section("🇺🇸 미국주식", "$", us,
                                load_ssm_positions("/scanner/positions"), price_getter)
    kr_lines, _ = stock_section("🇰🇷 한국주식", "원", kr,
                                load_ssm_positions("/scanner-kr/positions"), price_getter)
    body = us_lines + [""] + kr_lines
    equity = None
    if INCLUDE_BTC:
        btc_lines, equity = btc_section(state.get("btc_equity"), start, now)
        body += [""] + btc_lines
    note = "※ 실현손익은 실제 체결 금액에서 수수료와 세금을 뺀 값이에요."
    if not all(t.get("actual") for t in us + kr):
        note += " '추정'은 체결 내역을 확인하지 못한 거래라 토스 앱에서 확인해주세요."
    foot = ["", note]
    return "\n".join(head + body + foot), equity


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="텔레그램·상태 저장 없이 메시지만 출력")
    args = ap.parse_args()

    now = datetime.now(timezone.utc).replace(microsecond=0)
    state = load_state()

    toss_holder: dict = {}

    def toss():                                  # 필요할 때만 토스 로그인
        if "t" not in toss_holder:
            import monitor
            toss_holder["t"] = monitor.Toss()
        return toss_holder["t"]

    def price_of(symbol: str) -> float:
        return toss().last_price(symbol)

    def orders_of(symbol: str, closed: datetime) -> list[dict]:
        """종료 전 90일간 해당 종목의 끝난 주문 (조회 전용). from·to 를 모두 줘야 최근 주문이 빠지지 않음."""
        import monitor
        t, day = toss(), closed.astimezone(KST)
        q = {"status": "CLOSED", "symbol": symbol, "limit": 100,
             "from": f"{day - timedelta(days=90):%Y-%m-%d}", "to": f"{day + timedelta(days=1):%Y-%m-%d}"}
        orders: list[dict] = []
        for _ in range(10):
            res = monitor.toss_request("GET", "/api/v1/orders?" + urllib.parse.urlencode(q),
                                       t.token, t.account_seq)["result"]
            orders += res["orders"]
            if not res.get("hasNext"):
                return orders
            q["cursor"] = res["nextCursor"]
        raise RuntimeError("주문 내역이 너무 많음")

    text, equity = build_report(now, state, price_of, orders_of)
    print(text)
    if args.dry_run:
        log("(dry-run) 발송·상태 저장 생략")
        return
    try:
        send(text)
    except Exception as e:
        log(f"텔레그램 전송 실패: {type(e).__name__}: {e}")
        sys.exit(1)                              # 기준 시각을 옮기지 않아 다음 실행에서 같은 기간을 다시 보고
    new_state = {"last_report": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    new_state["btc_equity"] = equity if equity is not None else state.get("btc_equity")
    save_state(new_state)
    log("리포트 발송 완료")


if __name__ == "__main__":
    main()
