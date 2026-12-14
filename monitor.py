#!/usr/bin/env python3
"""Azure 公開狀態頁 RSS 監控。

流程：讀 RSS -> 與上次狀態比對 -> 有新事件 / 更新 / 解除 / 提醒才通知
（LINE Messaging API + Email）-> 通知成功後才寫回狀態。

只使用 Python 標準函式庫（3.9+）。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import html
import json
import logging
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

log = logging.getLogger("azure-status-monitor")

DEFAULT_FEED = "https://azure.status.microsoft/status/feed/"
FOOTER = "來源：Azure 公開狀態頁（僅含大範圍事件；只影響特定訂閱的事件不在此列）"
RETENTION_DAYS = 30

# 標題看起來像「已解除」的樣式。官方格式尚未用真實事件驗證，故同時保留「項目消失」的偵測。
RESOLVED_RE = re.compile(r"^\s*(resolved|mitigated)\b|[-–—:]\s*(resolved|mitigated)\b", re.I)


# --------------------------------------------------------------------------- 設定
def _csv(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


@dataclass
class Config:
    feed_url: str = DEFAULT_FEED
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("Asia/Taipei"))
    recent_hours: float = 24      # 第一次看到就已解除的事件，若在此時數內發生才通知
    remind_hours: float = 2       # 事件未解除時，距上次通知超過此時數就提醒
    missing_runs: int = 2         # 項目連續消失幾次就視為已解除
    failure_alert_runs: int = 3   # 連續讀取失敗幾次就警示
    heartbeat_hour: int = 9       # 每日心跳最早的當地小時
    line_token: str = ""
    line_to: list[str] = field(default_factory=list)
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_pass: str = ""
    mail_from: str = ""
    mail_to: list[str] = field(default_factory=list)
    healthcheck_url: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get
        return cls(
            feed_url=e("FEED_URL") or DEFAULT_FEED,
            tz=ZoneInfo(e("TIMEZONE") or "Asia/Taipei"),
            recent_hours=float(e("RECENT_HOURS") or 24),
            remind_hours=float(e("REMIND_HOURS") or 2),
            missing_runs=int(e("MISSING_RUNS") or 2),
            failure_alert_runs=int(e("FAILURE_ALERT_RUNS") or 3),
            heartbeat_hour=int(e("HEARTBEAT_HOUR") or 9),
            line_token=e("LINE_CHANNEL_ACCESS_TOKEN") or "",
            line_to=_csv(e("LINE_TO") or ""),
            smtp_host=e("SMTP_HOST") or "",
            smtp_port=int(e("SMTP_PORT") or 465),
            smtp_user=e("SMTP_USER") or "",
            smtp_pass=e("SMTP_PASSWORD") or "",
            mail_from=e("MAIL_FROM") or e("SMTP_USER") or "",
            mail_to=_csv(e("MAIL_TO") or ""),
            healthcheck_url=e("HEALTHCHECK_URL") or "",
        )

    @property
    def line_ready(self) -> bool:
        return bool(self.line_token and self.line_to)

    @property
    def email_ready(self) -> bool:
        return bool(self.smtp_host and self.mail_from and self.mail_to)


# --------------------------------------------------------------------------- RSS
@dataclass
class Item:
    key: str
    title: str
    link: str
    published: Optional[datetime]
    description: str

    @property
    def resolved(self) -> bool:
        return bool(RESOLVED_RE.search(self.title))

    @property
    def digest(self) -> str:
        return hashlib.sha256(f"{self.title}\n{self.description}".encode()).hexdigest()[:16]


def _clean(text: str) -> str:
    text = re.sub(r"<\s*(br|/p|/li|/div)\s*/?>", "\n", text or "", flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _parse_date(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_feed(data: bytes) -> list[Item]:
    """解析 RSS。結構不是 RSS 時丟出 ValueError（視為讀取失敗）。"""
    root = ET.fromstring(data)
    if root.tag.lower() != "rss" or root.find("channel") is None:
        raise ValueError(f"不是預期的 RSS 結構：根元素為 {root.tag!r}")
    items = []
    for node in root.findall("./channel/item"):
        def text(tag: str) -> str:
            el = node.find(tag)
            return (el.text or "").strip() if el is not None and el.text else ""
        title, link = text("title"), text("link")
        key = text("guid") or link or title
        if not key:
            continue
        items.append(Item(key, _clean(title), link, _parse_date(text("pubDate")),
                          _clean(text("description"))))
    return items


def fetch_feed(url: str, retries: int = 3, sleep: Callable[[float], None] = time.sleep) -> bytes:
    last: Exception = RuntimeError("未知錯誤")
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "azure-status-monitor/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            log.warning("讀取 RSS 失敗（第 %d 次）：%s", attempt + 1, exc)
            if attempt < retries - 1:
                sleep(2 ** (attempt + 1))
    raise last


# --------------------------------------------------------------------------- 狀態
def empty_state() -> dict:
    return {"events": {}, "failures": 0, "failure_alerted": False, "last_heartbeat": ""}


def load_state(path: Path) -> dict:
    if not path.exists():
        return empty_state()
    state = json.loads(path.read_text(encoding="utf-8"))
    for k, v in empty_state().items():
        state.setdefault(k, v)
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


# --------------------------------------------------------------------------- 比對
@dataclass
class Note:
    key: str
    kind: str
    subject: str
    body: str


LABELS = {
    "new": "🔴 新事件",
    "update": "🟠 事件更新",
    "resolved": "🟢 已解除",
    "gone": "🟢 已從狀態頁移除（推定已解除）",
    "reminder": "⏰ 仍未解除",
}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _make_note(kind: str, key: str, title: str, link: str, published: str,
               description: str, cfg: Config) -> Note:
    pub = ""
    if published:
        pub = datetime.fromisoformat(published).astimezone(cfg.tz).strftime("%Y-%m-%d %H:%M (%Z)")
    lines = [f"{LABELS[kind]}", f"標題：{title}"]
    if pub:
        lines.append(f"發布時間：{pub}")
    if description:
        lines.append(f"內容：{description[:1200]}")
    if link:
        lines.append(f"連結：{link}")
    lines += ["", FOOTER]
    return Note(key, kind, f"[Azure Status] {LABELS[kind]}：{title}"[:150], "\n".join(lines))


def evaluate(items: list[Item], state: dict, now: datetime, cfg: Config) -> tuple[dict, list[Note]]:
    new = copy.deepcopy(state)
    events: dict = new["events"]
    notes: list[Note] = []
    seen: set[str] = set()

    for it in items:
        seen.add(it.key)
        status = "resolved" if it.resolved else "active"
        pub = _iso(it.published) if it.published else ""
        rec = events.get(it.key)

        if rec is None:  # 第一次看到
            events[it.key] = rec = {
                "title": it.title, "link": it.link, "hash": it.digest, "published": pub,
                "first_seen": _iso(now), "last_seen": now.date().isoformat(),
                "last_notified": "", "status": status, "missing": 0,
            }
            recent = it.published is None or (now - it.published) <= timedelta(hours=cfg.recent_hours)
            if status == "active" or recent:
                kind = "new" if status == "active" else "resolved"
                notes.append(_make_note(kind, it.key, it.title, it.link, pub, it.description, cfg))
                rec["last_notified"] = _iso(now)
            continue

        prev_status, changed = rec["status"], rec["hash"] != it.digest
        rec.update(title=it.title, link=it.link, hash=it.digest, status=status,
                   last_seen=now.date().isoformat(), missing=0)  # 只記日期，避免每輪都改動狀態檔
        if pub:
            rec["published"] = pub

        kind = None
        if prev_status == "active" and status == "resolved":
            kind = "resolved"
        elif prev_status == "resolved" and status == "active":
            kind = "update"
        elif status == "active" and changed:
            kind = "update"
        elif status == "active" and rec["last_notified"]:
            last = datetime.fromisoformat(rec["last_notified"])
            if now - last >= timedelta(hours=cfg.remind_hours):
                kind = "reminder"
        if kind:
            notes.append(_make_note(kind, it.key, it.title, it.link, rec["published"], it.description, cfg))
            rec["last_notified"] = _iso(now)

    for key, rec in events.items():  # 項目消失 = 推定已解除
        if key in seen or rec["status"] != "active":
            continue
        rec["missing"] += 1
        if rec["missing"] >= cfg.missing_runs:
            rec["status"] = "resolved"
            notes.append(_make_note("gone", key, rec["title"], rec["link"], rec["published"], "", cfg))
            rec["last_notified"] = _iso(now)

    cutoff = (now - timedelta(days=RETENTION_DAYS)).date().isoformat()
    for key in [k for k, r in events.items()
                if r["status"] == "resolved" and r["last_seen"] < cutoff]:
        del events[key]
    return new, notes


# --------------------------------------------------------------------------- 通知
def send_line(cfg: Config, text: str) -> None:
    payload = json.dumps({"to": cfg.line_to, "messages": [{"type": "text", "text": text[:4500]}]}).encode()
    req = urllib.request.Request(
        "https://api.line.me/v2/bot/message/multicast", data=payload, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg.line_token}"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()


def send_email(cfg: Config, subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, cfg.mail_from, ", ".join(cfg.mail_to)
    msg.set_content(body)
    if cfg.smtp_port == 465:
        server = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=30,
                                  context=ssl.create_default_context())
    else:
        server = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30)
        server.starttls(context=ssl.create_default_context())
    with server:
        if cfg.smtp_user:
            server.login(cfg.smtp_user, cfg.smtp_pass)
        server.send_message(msg)


def make_sender(cfg: Config, dry_run: bool = False) -> Callable[..., bool]:
    """回傳 send(subject, body, email_only=False)。任一管道成功就算成功。"""
    def send(subject: str, body: str, email_only: bool = False) -> bool:
        if dry_run:
            print(f"--- DRY RUN ---\n{subject}\n{body}\n")
            return True
        ok = False
        if cfg.line_ready and not email_only:
            try:
                send_line(cfg, f"{subject}\n\n{body}")
                ok = True
            except Exception as exc:  # noqa: BLE001
                log.error("LINE 發送失敗：%s", exc)
        if cfg.email_ready:
            try:
                send_email(cfg, subject, body)
                ok = True
            except Exception as exc:  # noqa: BLE001
                log.error("Email 發送失敗：%s", exc)
        if not ok:
            log.error("沒有任何通知管道成功：%s", subject)
        return ok
    return send


# --------------------------------------------------------------------------- 主流程
def run_once(cfg: Config, state: dict, fetch: Callable[[], bytes],
             send: Callable[..., bool], now: datetime) -> tuple[dict, bool]:
    """執行一輪。回傳 (新狀態, 是否全部順利)。通知失敗的事件不會更新狀態，下一輪會重試。"""
    state = copy.deepcopy(state)
    ok = True
    try:
        items = parse_feed(fetch())
    except Exception as exc:  # noqa: BLE001
        log.error("讀取或解析 RSS 失敗：%s", exc)
        state["failures"] += 1
        if state["failures"] >= cfg.failure_alert_runs and not state["failure_alerted"]:
            if send("[Azure Status 監控] 無法讀取狀態頁 RSS",
                    f"已連續 {state['failures']} 次讀取或解析失敗。\n錯誤：{exc}\n"
                    "在恢復前，監控結果不可信，請直接查看 https://azure.status.microsoft/"):
                state["failure_alerted"] = True
        return state, False

    if state["failure_alerted"]:
        if send("[Azure Status 監控] 已恢復讀取", "RSS 已可正常讀取，監控恢復運作。"):
            state["failure_alerted"] = False
        else:
            ok = False
    state["failures"] = 0

    new_state, notes = evaluate(items, state, now, cfg)
    for n in notes:
        if send(n.subject, n.body):
            continue
        ok = False
        old = state["events"].get(n.key)  # 還原，下一輪重試
        if old is None:
            new_state["events"].pop(n.key, None)
        else:
            new_state["events"][n.key] = old

    today = now.astimezone(cfg.tz)
    if cfg.email_ready and today.hour >= cfg.heartbeat_hour \
            and new_state["last_heartbeat"] != today.date().isoformat():
        active = [r["title"] for r in new_state["events"].values() if r["status"] == "active"]
        body = (f"監控正常運作。檢查時間：{today:%Y-%m-%d %H:%M (%Z)}\n"
                f"目前活躍事件：{len(active)} 件" + "".join(f"\n- {t}" for t in active))
        if send("[Azure Status 監控] 每日心跳", body, email_only=True):
            new_state["last_heartbeat"] = today.date().isoformat()
    return new_state, ok


def ping_healthcheck(url: str) -> None:
    if not url:
        return
    try:
        urllib.request.urlopen(url, timeout=10).read()
    except Exception as exc:  # noqa: BLE001
        log.warning("Healthcheck ping 失敗：%s", exc)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--state", default="state/state.json", help="狀態檔路徑")
    ap.add_argument("--feed-file", help="改讀本機 RSS 檔（測試用）")
    ap.add_argument("--dry-run", action="store_true", help="只印出通知，不實際發送")
    ap.add_argument("--now", help="覆寫現在時間（ISO 格式，測試用）")
    ap.add_argument("--test", action="store_true", help="對所有已設定的管道發一則測試通知後結束")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg = Config.from_env()
    if not args.dry_run and not (cfg.line_ready or cfg.email_ready):
        log.error("未設定任何通知管道（LINE 或 Email），請見 README。")
        return 2

    if args.test:
        sent = make_sender(cfg, args.dry_run)(
            "[Azure Status 監控] 測試通知", "這是一則測試通知。收到代表此管道設定正確。")
        return 0 if sent else 1

    now = datetime.fromisoformat(args.now).astimezone(timezone.utc) if args.now else datetime.now(timezone.utc)
    path = Path(args.state)
    old = load_state(path)
    fetch = (lambda: Path(args.feed_file).read_bytes()) if args.feed_file else (lambda: fetch_feed(cfg.feed_url))
    new, ok = run_once(cfg, old, fetch, make_sender(cfg, args.dry_run), now)
    if new != old and not args.dry_run:
        save_state(path, new)
    if ok and new["failures"] == 0:
        ping_healthcheck(cfg.healthcheck_url)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
