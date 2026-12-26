#!/usr/bin/env python3
"""24/7 Isha Yoga Center (Coimbatore) cottage availability monitor for Jan 22-27, 2027."""

from __future__ import annotations

import datetime as dt
import hashlib
import http.cookiejar
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.request
from email.message import EmailMessage

HOME_URL = "https://cottage.isha.in/"
API_URL = "https://cottage.isha.in/booking/fetch_prices_availability"
BOOK_URL = "https://visit.isha.in/cottages"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

FALLBACK_VISIBLE_IDS = {
    "12380", "12381", "12382", "12384", "12385",
    "12386", "12387", "12388", "12392", "12393", "12394",
}

# Step 1: Always check the 4 individual nights (lightweight: 4 requests/round)
# Tuple: (day_key, label, checkin, checkout, alert_on_single_night)
SINGLE_NIGHTS = [
    ("22", "单晚 1/22 晚（22→23）", "22-01-2027", "23-01-2027", False),
    ("23", "单晚 1/23 晚（23→24）", "23-01-2027", "24-01-2027", True),
    ("24", "单晚 1/24 晚（24→25）", "24-01-2027", "25-01-2027", True),
    ("25", "单晚 1/25 晚（25→26）", "25-01-2027", "26-01-2027", True),
]

# Step 2: Only query multi-night stretches if all required single nights have rooms
MULTI_NIGHTS = [
    ("整段 1/22–1/26（4晚连住，最理想）", "22-01-2027", "26-01-2027", {"22", "23", "24", "25"}, True),
    ("整段 1/22–1/27（5晚连住）", "22-01-2027", "27-01-2027", {"22", "23", "24", "25"}, True),
    ("后三晚 1/23–1/26（3晚连住，直连已订1/22！）", "23-01-2027", "26-01-2027", {"23", "24", "25"}, True),
    ("前段 1/22–1/24（2晚连住）", "22-01-2027", "24-01-2027", {"22", "23"}, False),
    ("后段 1/24–1/26（2晚连住）", "24-01-2027", "26-01-2027", {"24", "25"}, False),
]


def make_opener() -> urllib.request.OpenerDirector:
    cj = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))


def fetch_visible_room_ids(opener: urllib.request.OpenerDirector) -> set[str]:
    req = urllib.request.Request(HOME_URL, headers={"User-Agent": UA, "Connection": "close"})
    with opener.open(req, timeout=25) as resp:
        html = resp.read().decode("utf-8", errors="ignore")
    ids = set(re.findall(r'data-roomid="(\d+)"', html))
    return ids if ids else set(FALLBACK_VISIBLE_IDS)


def query_window(
    opener: urllib.request.OpenerDirector,
    visible_ids: set[str],
    checkin_dmy: str,
    checkout_dmy: str,
) -> list[dict]:
    payload = json.dumps(
        {
            "checkin": f"{checkin_dmy} 13:00:00",
            "checkout": f"{checkout_dmy} 11:00:00",
        }
    ).encode("utf-8")
    last_err: Exception | None = None
    data = None
    for attempt in range(3):
        req = urllib.request.Request(
            API_URL,
            data=payload,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "User-Agent": UA,
                "Origin": "https://cottage.isha.in",
                "Referer": HOME_URL,
                "X-Requested-With": "XMLHttpRequest",
                "Connection": "close",
            },
        )
        try:
            with opener.open(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            break
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(2.0 * (attempt + 1))
    if data is None:
        raise RuntimeError(f"Failed after 3 attempts for {checkin_dmy}->{checkout_dmy}: {last_err}")

    if not data.get("success"):
        raise RuntimeError(f"API returned unsuccessful for {checkin_dmy}->{checkout_dmy}")

    rmap = (data.get("data") or {}).get("roomTypeMap") or {}
    found: list[dict] = []
    for rid, info in rmap.items():
        if rid not in visible_ids:
            continue
        combos = info.get("combos") or []
        avail = (combos[0].get("availableRooms") if combos else 0) or 0
        if avail <= 0:
            continue

        rates = []
        default_occ = str(info.get("defaultOccupancy") or "1")
        for r in (combos[0].get("rates") or []):
            rname = r.get("ratePlanName") or ""
            if "DO NOT USE" in rname.upper():
                continue
            base = float(r.get("price") or 0)
            taxes = r.get("taxes") or {}
            tax = float(taxes.get(default_occ) or taxes.get("1") or 0)
            rates.append((base + tax, rname))
        rates.sort(key=lambda x: x[0])
        min_price = rates[0][0] if rates else 999999.0
        min_price_str = (
            f"₹{min_price:,.2f}".rstrip("0").rstrip(".") + f" ({rates[0][1]})"
            if rates
            else "见官网"
        )
        found.append(
            {
                "id": rid,
                "name": info.get("roomTypeName") or rid,
                "avail": int(avail),
                "min_price": min_price_str,
                "min_price_num": min_price,
            }
        )

    found.sort(key=lambda x: (x["min_price_num"], -x["avail"], x["name"]))
    return found


def send_email(subject: str, text_body: str, html_body: str) -> None:
    smtp_host = os.environ.get("SMTP_HOST", "smtp.163.com").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "465").strip())
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    to_email = os.environ.get("TO_EMAIL", smtp_user).strip()

    if not smtp_user or not smtp_pass or not to_email:
        raise RuntimeError("Missing SMTP_USER / SMTP_PASS / TO_EMAIL environment variables")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"IYC Room Monitor <{smtp_user}>"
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


def write_gh_output(key: str, value: str) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if out_path:
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def run_once(opener: urllib.request.OpenerDirector, visible_ids: set[str]) -> list[tuple[str, bool, list[dict]]]:
    hits: list[tuple[str, bool, list[dict]]] = []
    avail_days: set[str] = set()

    for day_key, label, ci, co, alert_single in SINGLE_NIGHTS:
        try:
            rooms = query_window(opener, visible_ids, ci, co)
            print(f"  {label}: {[(r['name'], r['avail']) for r in rooms]}")
            if rooms:
                avail_days.add(day_key)
                if alert_single:
                    hits.append((label, False, rooms))
        except Exception as exc:
            print(f"  ERROR {label}: {exc}", file=sys.stderr)
        time.sleep(1.5)

    # Smart pruning: only check multi-night windows whose component nights all had availability
    multi_hits: list[tuple[str, bool, list[dict]]] = []
    for label, ci, co, req_days, is_priority in MULTI_NIGHTS:
        if not req_days.issubset(avail_days):
            continue
        try:
            rooms = query_window(opener, visible_ids, ci, co)
            print(f"  {label}: {[(r['name'], r['avail']) for r in rooms]}")
            if rooms:
                multi_hits.append((label, is_priority, rooms))
        except Exception as exc:
            print(f"  ERROR {label}: {exc}", file=sys.stderr)
        time.sleep(1.5)

    return multi_hits + hits


def main() -> int:
    today = dt.datetime.now(dt.timezone.utc).date()
    force_test = os.environ.get("SEND_TEST_EMAIL", "").lower() in ("1", "true", "yes")
    if today > dt.date(2027, 1, 26) and not force_test:
        print("Past monitoring end date (2027-01-26), skipping.")
        return 0

    rounds = max(1, int(os.environ.get("POLL_ROUNDS", "1")))
    interval_sec = max(60, int(os.environ.get("POLL_INTERVAL_SECONDS", "120")))

    prev_sig = os.environ.get("LAST_ALERT_SIG", "").strip()
    if not prev_sig and os.path.exists(".last_alert_sig"):
        prev_sig = open(".last_alert_sig", encoding="utf-8").read().strip()

    opener = make_opener()
    visible_ids = fetch_visible_room_ids(opener)

    for round_idx in range(1, rounds + 1):
        now_bj = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S (北京时间)")
        print(f"[{now_bj}] Round {round_idx}/{rounds} (tracking {len(visible_ids)} public room types)")
        hits = run_once(opener, visible_ids)

        sig_payload = [
            (label, [(r["id"], r["avail"] > 0) for r in rooms])
            for label, _, rooms in hits
        ]
        current_sig = (
            hashlib.sha256(json.dumps(sig_payload, sort_keys=True).encode()).hexdigest()[:16]
            if hits
            else "EMPTY"
        )
        write_gh_output("current_sig", current_sig)
        if os.environ.get("WRITE_STATE_FILE", "").lower() in ("1", "true", "yes"):
            with open(".last_alert_sig", "w", encoding="utf-8") as f:
                f.write(current_sig + "\n")

        if force_test:
            subject = "[测试] Isha 中心 1/22–26 退订房云端监控已上线"
            text_lines = [
                f"监控测试成功！检查时间：{now_bj}",
                f"当前 1/22–26 命中窗口数：{len(hits)}",
                f"海外订房入口：{BOOK_URL}",
            ]
            send_email(subject, "\n".join(text_lines), "<br>".join(text_lines))
            print("Sent test email successfully.")
            return 0

        if hits and current_sig != prev_sig:
            has_priority = any(is_p for _, is_p, _ in hits)
            has_budget = any(r["min_price_num"] <= 1800 for _, _, rooms in hits for r in rooms)
            if has_priority and has_budget:
                prefix = "🔥🔥【整段平价房放出！】"
            elif has_budget:
                prefix = "🔥【平价房放出！】"
            elif has_priority:
                prefix = "🏠【整段有房！】"
            else:
                prefix = "🏠【空房提醒】"

            first_label, _, first_rooms = hits[0]
            subject = f"{prefix} Isha 中心 {first_label}（{first_rooms[0]['name']} {first_rooms[0]['min_price']}）"

            text_lines = [
                "Isha Yoga Center (Coimbatore) 检测到退订空房！",
                f"检测时间：{now_bj}",
                "",
                f"立刻去海外通道抢房：{BOOK_URL}",
                f"官网余量查看：{HOME_URL}",
                "",
                "=== 当前可用房源 ===",
            ]
            html_sections = [
                f"<h2>{prefix} Isha 中心放出空房！</h2>",
                f"<p><b>检测时间：</b>{now_bj}</p>",
                f'<p><a href="{BOOK_URL}" style="display:inline-block;padding:10px 18px;background:#d97706;color:#fff;text-decoration:none;border-radius:6px;font-weight:bold;">立刻打开 visit.isha.in 抢房</a> &nbsp; <a href="{HOME_URL}">查看 cottage.isha.in</a></p>',
            ]
            for label, is_p, rooms in hits:
                star = "★ " if is_p else ""
                text_lines.append(f"\n{star}{label}")
                html_sections.append(f"<h3>{star}{label}</h3><ul>")
                for r in rooms:
                    line = f"{r['name']}：剩余 {r['avail']} 间｜最低 {r['min_price']}"
                    text_lines.append(f"  - {line}")
                    html_sections.append(f"<li><b>{r['name']}</b>：剩余 <b>{r['avail']}</b> 间｜最低 {r['min_price']}</li>")
                html_sections.append("</ul>")
            html_sections.append("<p style='color:#666;font-size:13px;'>提示：海外通道提交后为 In Process 人工审核，收到邮件请尽快登录提交！</p>")

            send_email(
                subject,
                "\n".join(text_lines),
                f"<div style='font-family:-apple-system,BlinkMacSystemFont,sans-serif;line-height:1.6'>{''.join(html_sections)}</div>",
            )
            print(f"Alert email sent! New sig={current_sig}")
            prev_sig = current_sig

        if round_idx < rounds:
            time.sleep(interval_sec)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
