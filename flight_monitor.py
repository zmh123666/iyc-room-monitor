#!/usr/bin/env python3
"""Twice-daily flight price tracker & trend recorder for CJB -> CAN / XIY (Feb-Mar 2027)."""

from __future__ import annotations

import base64
import csv
import datetime as dt
import os
import re
import smtplib
import ssl
import sys
from collections import defaultdict
from email.message import EmailMessage
from pathlib import Path

from playwright.sync_api import sync_playwright

HISTORY_FILE = Path("flight_history.csv")

# Target routes and representative return dates after Samyama (ends Feb 3, 2027)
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
        reader = csv.DictReader(f)
        for row in reader:
            try:
                key = (row["origin"], row["dest"], row["flight_date"])
                price = int(row["lowest_cny"])
                hist[key].append((row["recorded_at"], price))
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


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | 0x80 if n else b)
        if not n:
            break
    return bytes(out)


def _fv(num: int, val: int) -> bytes:
    return _varint((num << 3) | 0) + _varint(val)


def _fb(num: int, b: str | bytes) -> bytes:
    raw = b.encode("utf-8") if isinstance(b, str) else b
    return _varint((num << 3) | 2) + _varint(len(raw)) + raw


def make_google_flights_url(origin: str, dest: str, date_iso: str) -> str:
    src = _fv(1, 1) + _fb(2, origin)
    dst = _fv(1, 1) + _fb(2, dest)
    leg = _fb(2, date_iso) + _fb(13, src) + _fb(14, dst)
    msg = _fv(1, 28) + _fv(2, 2) + _fb(3, leg) + _fv(8, 1) + _fv(9, 1) + _fv(19, 2)
    tfs = base64.urlsafe_b64encode(msg).decode("ascii").rstrip("=")
    return f"https://www.google.com/travel/flights/search?tfs={tfs}&curr=CNY&hl=en"


def scrape_google_flights(targets: list[tuple[str, str, str, str, int]]) -> list[dict]:
    results: list[dict] = []
    now_bj = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            locale="en-US",
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        for origin, dest, fdate, note, threshold in targets:
            url = make_google_flights_url(origin, dest, fdate)
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
                # Accept Google consent page if redirected to consent.google.com
                if "consent.google" in page.url:
                    for sel in ["button:has-text('Accept all')", "button:has-text('Reject all')", "form button[type='submit']"]:
                        try:
                            b = page.locator(sel).first
                            if b.is_visible(timeout=1500):
                                b.click()
                                page.wait_for_load_state("domcontentloaded", timeout=10000)
                                break
                        except Exception:
                            pass

                page.wait_for_function(
                    "() => /(?:CN¥|¥|CNY\\s*)[\\d,]{3,}|No options matching|unusual traffic/i.test(document.body.innerText)",
                    timeout=18000,
                )
                page.wait_for_timeout(1200)
                body = page.inner_text("body")

                if "unusual traffic" in body.lower() or "sorry/index" in page.url:
                    print(f"  BLOCKED by Google anti-bot on runner IP ({page.url})", file=sys.stderr)
                    break

                if "No options matching" in body:
                    print(f"  {origin}->{dest} {fdate}: no options")
                    continue

                prices = sorted(
                    {
                        int(m.replace(",", ""))
                        for m in re.findall(r"(?:CN¥|¥|CNY\s*)([\d,]{3,6})", body)
                        if 400 <= int(m.replace(",", "")) <= 50000
                    }
                )
                if not prices:
                    print(f"  {origin}->{dest} {fdate}: no prices parsed (url={page.url}, title={page.title()})")
                    continue

                lowest = prices[0]
                # Try to capture airline & duration near first flight result
                airline = "Unknown"
                duration = ""
                for candidate in [
                    "IndiGo", "Scoot", "Air India", "Singapore Airlines",
                    "Cathay Pacific", "China Southern", "China Eastern",
                    "Air China", "Batik Air", "AirAsia", "Malaysia Airlines", "Thai Airways",
                ]:
                    if candidate in body:
                        airline = candidate
                        break
                dur_m = re.search(r"(\d+\s*hr(?:\s*\d+\s*min)?)", body)
                if dur_m:
                    duration = dur_m.group(1)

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
                print(
                    f"  ERROR {origin}->{dest} {fdate}: {exc} (url={page.url}, title={page.title()})",
                    file=sys.stderr,
                )

        browser.close()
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
    is_weekly_digest = (now_bj.weekday() == 6 and now_bj.hour >= 18)  # Sunday evening Beijing time

    hist = load_history()
    print(f"[{now_bj.strftime('%Y-%m-%d %H:%M')} 北京时间] Checking {len(TARGETS)} flight targets...")
    latest = scrape_google_flights(TARGETS)
    if not latest:
        print("No flight prices fetched this run.")
        return 0

    # Analyze drops / new lows / threshold hits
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

    should_email = force_report or bool(alerts) or is_weekly_digest
    if not should_email:
        print("History updated. No significant price drop or weekly digest trigger.")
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
