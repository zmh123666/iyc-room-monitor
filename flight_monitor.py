#!/usr/bin/env python3
"""Twice-daily flight price tracker & trend recorder for CJB -> CAN / XIY (Feb-Mar 2027)."""

from __future__ import annotations

import csv
import datetime as dt
import os
import re
import smtplib
import ssl
import sys
import time
from collections import defaultdict
from email.message import EmailMessage
from pathlib import Path

from fast_flights import FlightQuery, Passengers, create_query, get_flights

HISTORY_FILE = Path("flight_history.csv")

TARGETS = [
    ("CJB", "CAN", "2027-02-04", "结课次日/除夕前", 1500),
    ("CJB", "CAN", "2027-02-05", "除夕", 1500),
    ("CJB", "CAN", "2027-02-07", "正月初二", 1500),
    ("CJB", "CAN", "2027-02-10", "正月初五", 1500),
    ("CJB", "CAN", "2027-02-15", "节后错峰", 1500),
    ("CJB", "CAN", "2027-02-20", "2月下旬", 1500),
    ("CJB", "CAN", "2027-03-01", "3月初", 1500),
    ("CJB", "CAN", "2027-03-08", "湿婆节后", 1500),
    ("CJB", "CAN", "2027-03-15", "3月中旬", 1500),
    ("CJB", "XIY", "2027-02-05", "西安转敦煌(除夕)", 2200),
    ("CJB", "XIY", "2027-02-15", "西安转敦煌(节后)", 2000),
    ("CJB", "XIY", "2027-03-08", "西安转敦煌(湿婆节后)", 2000),
]


def load_history() -> dict[tuple[str, str, str], list[tuple[str, int]]]:
    hist: dict[tuple[str, str, str], list[tuple[str, int]]] = defaultdict(list)
    if not HISTORY_FILE.exists():
        return hist
    with HISTORY_FILE.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            try:
                hist[(row["origin"], row["dest"], row["flight_date"])].append(
                    (row["recorded_at"], int(row["lowest_cny"]))
                )
            except Exception:
                continue
    return hist


def append_history(rows: list[dict]) -> None:
    exists = HISTORY_FILE.exists()
    with HISTORY_FILE.open("a", encoding="utf-8", newline="") as f:
        fieldnames = ["recorded_at", "origin", "dest", "flight_date", "lowest_cny", "airline", "duration"]
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not exists:
            writer.writeheader()
        for r in rows:
            writer.writerow(r)


def parse_price(raw) -> int | None:
    if isinstance(raw, (int, float)):
        return int(round(raw))
    m = re.search(r"([\d,]+)", str(raw or ""))
    return int(m.group(1).replace(",", "")) if m else None


def fetch_all(targets: list[tuple[str, str, str, str, int]]) -> list[dict]:
    results: list[dict] = []
    now_bj = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")

    for origin, dest, fdate, note, threshold in targets:
        q = create_query(
            flights=[FlightQuery(date=fdate, from_airport=origin, to_airport=dest)],
            trip="one-way",
            seat="economy",
            passengers=Passengers(adults=1),
            language="en",
            currency="CNY",
        )
        url = q.url()
        try:
            flights = list(get_flights(q) or [])
            parsed = []
            for f in flights:
                p = parse_price(getattr(f, "price", None))
                if p and 400 <= p <= 50000:
                    airlines = getattr(f, "airlines", None) or getattr(f, "name", None) or ""
                    if isinstance(airlines, list):
                        airlines = ", ".join(str(a) for a in airlines)
                    dur = getattr(f, "duration", "")
                    if isinstance(dur, int):
                        dur = f"{dur // 60}h{dur % 60:02d}m"
                    parsed.append((p, str(airlines), str(dur)))
            if not parsed:
                print(f"  {origin}->{dest} {fdate}: 0 flights parsed")
                continue
            parsed.sort(key=lambda x: x[0])
            lowest, airline, duration = parsed[0]
            print(f"  {origin}->{dest} {fdate} ({note}): CN¥{lowest} | {airline} | {duration}")
            results.append(
                {
                    "recorded_at": now_bj,
                    "origin": origin,
                    "dest": dest,
                    "flight_date": fdate,
                    "note": note,
                    "threshold": threshold,
                    "lowest_cny": lowest,
                    "airline": airline,
                    "duration": duration,
                    "url": url,
                }
            )
        except Exception as exc:
            print(f"  ERROR {origin}->{dest} {fdate}: {type(exc).__name__}: {exc}", file=sys.stderr)
        time.sleep(1.5)
    return results


def send_email(subject: str, text_body: str, html_body: str) -> None:
    smtp_host = os.environ.get("SMTP_HOST", "smtp.163.com").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "465").strip())
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    to_email = os.environ.get("TO_EMAIL", smtp_user).strip()

    if not smtp_user or not smtp_pass or not to_email:
        raise RuntimeError("Missing SMTP_USER / SMTP_PASS / TO_EMAIL")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"Flight Price Monitor <{smtp_user}>"
    msg["To"] = to_email
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    context = ssl.create_default_context()
    if smtp_port == 465:
        with smtplib.SMTP_SSL(smtp_host, smtp_port, context=context, timeout=25) as server:
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=25) as server:
            server.starttls(context=context)
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)


def main() -> int:
    today = dt.datetime.now(dt.timezone.utc).date()
    force_report = os.environ.get("SEND_REPORT", "").lower() in ("1", "true", "yes")
    if today > dt.date(2027, 3, 25) and not force_report:
        print("Past monitoring window (2027-03-25), skipping.")
        return 0

    now_bj = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    is_weekly_digest = (now_bj.weekday() == 6 and now_bj.hour >= 18)

    hist = load_history()
    print(f"[{now_bj.strftime('%Y-%m-%d %H:%M')} 北京时间] Checking {len(TARGETS)} flight targets via fast-flights...")
    latest = fetch_all(TARGETS)
    if not latest:
        print("No flight prices fetched this run.", file=sys.stderr)
        return 1

    alerts: list[str] = []
    rows_html: list[str] = []
    rows_text: list[str] = []

    for item in latest:
        key = (item["origin"], item["dest"], item["flight_date"])
        past_prices = [p for _, p in hist.get(key, [])]
        cur = item["lowest_cny"]
        hist_min = min(past_prices) if past_prices else cur
        prev = past_prices[-1] if past_prices else cur
        diff = cur - prev

        tag = ""
        if past_prices and cur <= hist_min - 50:
            tag = "📉 创历史新低"
            alerts.append(f"{item['origin']}→{item['dest']} {item['flight_date']} 跌至 ¥{cur}（历史最低原为 ¥{hist_min}）")
        elif cur <= item["threshold"] and (not past_prices or prev > item["threshold"]):
            tag = "🎯 低于目标价"
            alerts.append(f"{item['origin']}→{item['dest']} {item['flight_date']} 跌破目标价至 ¥{cur}")
        elif diff <= -80:
            tag = f"⬇️ 降 ¥{-diff}"
            alerts.append(f"{item['origin']}→{item['dest']} {item['flight_date']} 较上次降 ¥{-diff} → ¥{cur}")

        diff_str = f"{diff:+d}" if past_prices else "首次"
        rows_text.append(
            f"- {item['origin']}→{item['dest']} {item['flight_date']} ({item['note']}): "
            f"¥{cur} | 历史最低 ¥{min(hist_min, cur)} | 较上次 {diff_str} | {item['airline']} {tag}"
        )
        rows_html.append(
            f"<tr><td>{item['origin']}→{item['dest']}</td>"
            f"<td><a href='{item['url']}'>{item['flight_date']}</a> ({item['note']})</td>"
            f"<td><b>¥{cur}</b></td>"
            f"<td>¥{min(hist_min, cur)}</td>"
            f"<td>{diff_str}</td>"
            f"<td>{item['airline']} {item['duration']}</td>"
            f"<td>{tag}</td></tr>"
        )

    append_history(
        [
            {
                "recorded_at": r["recorded_at"],
                "origin": r["origin"],
                "dest": r["dest"],
                "flight_date": r["flight_date"],
                "lowest_cny": r["lowest_cny"],
                "airline": r["airline"],
                "duration": r["duration"],
            }
            for r in latest
        ]
    )

    if not (force_report or alerts or is_weekly_digest):
        print("History updated. No alert triggered.")
        return 0

    if alerts:
        subject = f"✈️【机票降价提醒】{alerts[0]}"
    elif force_report:
        subject = f"✈️【机票价格日报】哥印拜陀 → 广州/西安（{now_bj.strftime('%m/%d')}）"
    else:
        subject = f"✈️【每周机票趋势汇总】哥印拜陀 → 广州/西安（{now_bj.strftime('%m/%d')}）"

    text_body = (
        f"采样时间：{now_bj.strftime('%Y-%m-%d %H:%M')}（北京时间）\n\n"
        + ("=== 触发提醒 ===\n" + "\n".join(alerts) + "\n\n" if alerts else "")
        + "=== 最新票价与历史对比 ===\n"
        + "\n".join(rows_text)
        + "\n\n注：回敦煌(DNH)需国内中转，建议搭配携程查 CAN/XIY/LHW → DNH 折扣票。"
    )
    html_body = (
        f"<div style='font-family:-apple-system,BlinkMacSystemFont,sans-serif;line-height:1.5'>"
        f"<h3>{subject}</h3>"
        f"<p>采样时间：{now_bj.strftime('%Y-%m-%d %H:%M')}（北京时间）</p>"
        + (
            "<p style='color:#b45309'><b>触发提醒：</b><br>" + "<br>".join(alerts) + "</p>"
            if alerts
            else ""
        )
        + "<table border='1' cellpadding='6' cellspacing='0' style='border-collapse:collapse;font-size:13px'>"
        "<thead><tr><th>航线</th><th>日期</th><th>现价</th><th>历史最低</th><th>较上次</th><th>航司/时长</th><th>提示</th></tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody></table>"
        "<p style='color:#666;font-size:12px'>注：完整历史走势已记录在仓库 flight_history.csv 中；回敦煌建议广州/西安/兰州接国内折扣段。</p>"
        "</div>"
    )
    send_email(subject, text_body, html_body)
    print("Flight report email sent successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
