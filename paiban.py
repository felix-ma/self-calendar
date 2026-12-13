#!/usr/bin/env python3
"""排班表截图 -> 日历文件(.ics)。

识别：把图片发给 DeepSeek 多模态模型（OpenAI 兼容接口），拿回结构化排班。
生成：纯 Python 标准库拼 .ics，不需要任何第三方依赖。

用法：
    python3 paiban.py recognize images/*.png -o schedule.json
    python3 paiban.py build schedule.json -o docs/schedule.ics
    python3 paiban.py update            # 识别 images/ 再重新生成
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

API_BASE = os.environ.get("PAIBAN_API_BASE", "https://api.deepseek.com")
MODEL = os.environ.get("PAIBAN_MODEL", "deepseek-flash")
TZID = "Asia/Shanghai"
TZOFF = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent
PLACES_FILE = ROOT / "places.json"
# 本机缓存（.cache/ 已 gitignore，不入库）：识别结果 + iCloud 同步状态。
# 删掉没有任何副作用，只是下次多识别一遍、多写一遍。
CACHE_DIR = ROOT / ".cache"
RECOGNIZE_CACHE = CACHE_DIR / "recognize.json"
SYNC_CACHE = CACHE_DIR / "caldav.json"

# 班次时段（统一时段，可在 build 时覆盖）
SHIFTS = {
    "早班": {"start": "08:00", "end": "15:00"},
    "晚班": {"start": "15:00", "end": "22:00"},
    "白班": {"start": "08:00", "end": "17:00",
             "note": "8:00-12:00、14:00-17:00，12:00-14:00 休息"},
}
ALIASES = {"班一": "早班", "班二": "晚班", "班三": "白班",
           "休": "休息", "休息": "休息", "": "休息"}

# 早上班次要多一条「起床洗漱」提醒：起床 = 出发 - WAKE_LEAD。
# 晚班 15:00 上班不用这条（用户 2026-11-13 明确：早班、白班都要）。
WAKE_SHIFTS = {"早班", "白班"}
WAKE_LEAD = 30

# 历史保留窗口（天）。用户 2026-11-27：不要每次运行就把当天之前的清掉，
# 想一个月清一次。所以已结束的班次继续留在 .ics 和 iCloud 里，
# 只有结束超过 RETAIN_DAYS 天的才在下次发布时删掉（滚动保留，约一个月）。
# 0 = 旧行为（下班即消失）；--all 仍然导出全部历史。
RETAIN_DAYS = int(os.environ.get("PAIBAN_RETAIN_DAYS", "31"))

# 前一晚提醒放在独立日历：iOS 真机只触发原班次的出发提醒。
# 所有工作班次都在前一天晚上通知，休息日不会生成事件。
NIGHT_ALARM = dtime(21, 0)
NIGHT_CALENDAR = ("排班·前晚提醒", "#5856D6FF")
NIGHT_ICS = "night-reminders.ics"

PROMPT = """你是排班表识别助手。图片是一张 Excel 排班表截图，通常一行 7 天。
表头第 1 行是日期（形如 10-19、10/26、11-2），第 2 行是星期（一、二、三、四、五、六、日）。
日期下面每个员工占两行：第一行是姓名和班次，第二行是门店名。
班次用颜色和文字标注：
- 班一 = 早班（绿色）
- 班二 = 晚班（黄色）
- 班三 = 白班（粉色）
- 红色「休息」= 休息
门店名照抄图片里的文字；休息时 store 留空字符串。

只输出一个 JSON 对象，不要解释、不要 markdown 代码块：
{"days":[{"date":"MM-DD","weekday":"周一","shift":"早班|晚班|白班|休息","store":"门店名，休息时为空字符串"}]}

要求：
1. days 必须包含图里全部 7 天，按日期从左到右排列；
2. date 只写月和日，不要年份；
3. shift 只能是 早班、晚班、白班、休息 四个值之一。
"""


def die(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"错误：{msg}", file=sys.stderr)
    sys.exit(1)


def _now() -> datetime:
    """当前北京时间。单独成函数，测试里才能换成固定时刻。"""
    return datetime.now(TZOFF)


# ---------------------------------------------------------------- 缓存
def _load_cache(path: Path, key: str) -> dict:
    """读 .cache/ 下的 JSON：文件不存在、坏了、版本不对，都当空缓存。"""
    empty = {"version": 1, key: {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get(key), dict):
        return empty
    return data


def _save_cache(path: Path, data: dict, what: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    except OSError as e:
        print(f"  警告：{what}写不进去（{e}），不影响本次结果", file=sys.stderr)


# ---------------------------------------------------------------- 识别
def _post_json(url: str, payload: dict, key: str, timeout: int = 120) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:500]
        die(f"接口返回 HTTP {e.code}：{body}")
    except urllib.error.URLError as e:
        die(f"连不上接口：{e.reason}")


def _extract_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        die(f"模型没有返回 JSON：{text[:200]}")
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError as e:
        die(f"JSON 解析失败：{e}\n{text[:400]}")


def recognize_image(path: Path, key: str) -> dict:
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    payload = {
        "model": MODEL,
        "temperature": 0,
        "max_tokens": 4000,
        "response_format": {"type": "json_object"},
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
            ],
        }],
    }
    effort = os.environ.get("PAIBAN_REASONING_EFFORT", "low")
    if effort:
        payload["reasoning_effort"] = effort
    data = _post_json(API_BASE.rstrip("/") + "/chat/completions", payload, key)
    try:
        content = data["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError):
        die(f"接口返回格式异常：{json.dumps(data, ensure_ascii=False)[:300]}")
    if not content.strip():
        die("模型返回了空内容，重试一次或调大 PAIBAN_MAX_TOKENS")
    return _extract_json(content)


def _parse_md(text: str) -> tuple[int, int]:
    m = re.match(r"\s*(?:(\d{4})[-/年])?\s*(\d{1,2})[-/月](\d{1,2})", str(text))
    if not m:
        raise ValueError(f"看不懂日期：{text!r}")
    return int(m.group(2)), int(m.group(3))


def _pick(d: dict, *names):
    for n in names:
        if n in d and d[n] not in (None, ""):
            return d[n]
    return None


def _infer_year(month: int, day: int, today: date) -> int:
    """首列是周一：在附近年份里找出这一天确实是周一的年份。"""
    for delta in (0, -1, 1, -2, 2, -3, 3):
        y = today.year + delta
        try:
            if date(y, month, day).weekday() == 0:
                return y
        except ValueError:
            continue
    return today.year


def normalize_week(raw: dict, today: date | None = None) -> dict:
    today = today or date.today()
    if not isinstance(raw, dict):
        raise ValueError("模型返回的不是对象")
    days = _pick(raw, "days", "天", "天数", "日程", "排班", "records") or []
    if len(days) != 7:
        raise ValueError(f"识别结果不是 7 天（{len(days)} 天）：{json.dumps(raw, ensure_ascii=False)[:300]}")
    pairs = [_parse_md(_pick(d, "date", "日期") or "") for d in days]
    year = _infer_year(*pairs[0], today)
    out_days = []
    cur_year = year
    prev_month = pairs[0][0]
    for i, d in enumerate(days):
        m, dd = pairs[i]
        if i > 0 and m < prev_month:  # 跨年
            cur_year += 1
        prev_month = m
        raw_shift = str(_pick(d, "shift", "班次", "班") or "").strip()
        shift = ALIASES.get(raw_shift, raw_shift)
        if shift not in SHIFTS and shift != "休息":
            raise ValueError(f"未知班次：{raw_shift!r}")
        try:
            iso = date(cur_year, m, dd).isoformat()
        except ValueError:
            raise ValueError(f"无效日期：{cur_year}-{m}-{dd}")
        store = "" if shift == "休息" else str(_pick(d, "store", "门店", "店铺", "店名") or "").strip()
        out_days.append({
            "date": iso,
            "shift": shift,
            "store": store,
        })
    ds = [date.fromisoformat(x["date"]) for x in out_days]
    for a, b in zip(ds, ds[1:]):
        if (b - a).days != 1:
            raise ValueError(f"日期不连续：{a} -> {b}")
    return {"days": out_days}


# 识别结果缓存。publish / update 每次都把 images/ 下全部截图过一遍，老图每周重发一次：
# 既费钱，又可能这次读错、把已经确认过的排班覆盖掉。所以按「图片内容 + 模型 + 提示词」
# 记住结果，都没变就直接用。只存 normalize 后的 date / shift / store，不存模型原始返回
#（那里面可能带姓名）。
def _cache_key(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fingerprint() -> dict:
    return {"model": MODEL, "prompt": hashlib.sha256(PROMPT.encode("utf-8")).hexdigest()[:16]}


def _valid_days(days) -> bool:
    """缓存条目得还是 normalize 后的形状；手改改坏了就当没有。"""
    if not isinstance(days, list) or len(days) != 7:
        return False
    for d in days:
        if (not isinstance(d, dict) or not isinstance(d.get("store"), str)
                or d.get("shift") not in (*SHIFTS, "休息")):
            return False
        try:
            date.fromisoformat(d["date"])
        except (TypeError, ValueError):
            return False
    return True


def _cached_week(path: Path, cache: dict) -> dict | None:
    entry = cache["entries"].get(_cache_key(path))
    if not isinstance(entry, dict) or any(entry.get(k) != v for k, v in _fingerprint().items()):
        return None
    days = entry.get("days")
    return {"days": days} if _valid_days(days) else None


def _remember_week(path: Path, week: dict, cache: dict) -> None:
    cache["entries"][_cache_key(path)] = {
        **_fingerprint(),
        "file": path.name,
        "cached_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "days": week["days"],
    }


def cmd_recognize(args) -> None:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        die("没有设置 DEEPSEEK_API_KEY 环境变量")
    images = [Path(p) for p in args.images]
    for p in images:
        if not p.exists():
            die(f"找不到图片：{p}")
    # 默认走缓存；--no-cache 全部重新识别（识别完照样回写缓存）
    use_cache = not getattr(args, "no_cache", False)
    cache = _load_cache(RECOGNIZE_CACHE, "entries")
    merged: dict[str, dict] = {}
    hits = 0
    for p in sorted(images):
        week = _cached_week(p, cache) if use_cache else None
        if week:
            print(f"{p.name} 用缓存", file=sys.stderr)
            hits += 1
        else:
            print(f"识别 {p.name} ...", file=sys.stderr)
            for attempt in range(2):
                try:
                    week = normalize_week(recognize_image(p, key))
                    break
                except ValueError as e:
                    if attempt == 0:
                        print(f"  结果不完整（{e}），重试一次", file=sys.stderr)
                    else:
                        die(str(e))
            assert week is not None
            # 认完一张就落盘：中途失败，下次不用从头再来
            _remember_week(p, week, cache)
            _save_cache(RECOGNIZE_CACHE, cache, "识别缓存")
        for d in week["days"]:
            if d["date"] in merged and (merged[d["date"]]["shift"] != d["shift"]
                                        or merged[d["date"]]["store"] != d["store"]):
                print(f"  警告：{d['date']} 两图内容不一致，保留后一张", file=sys.stderr)
            merged[d["date"]] = d
    schedule = {
        "timezone": TZID,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "days": [merged[k] for k in sorted(merged)],
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(schedule, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cached = f"，{hits} 张用缓存" if hits else ""
    print(f"已写入 {out}（{len(schedule['days'])} 天{cached}）", file=sys.stderr)


# ---------------------------------------------------------------- 生成
def _esc(text: str) -> str:
    return (str(text).replace("\\", "\\\\").replace(";", "\\;")
            .replace(",", "\\,").replace("\n", "\\n"))


def _fold(line: str) -> str:
    """按 RFC 5545 折行：每行不超过 75 字节，UTF-8 字符不拆开。"""
    parts, cur = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > 73:
            parts.append(cur.decode("utf-8"))
            cur = b""
        cur += b
    parts.append(cur.decode("utf-8"))
    return "\r\n ".join(parts)


def _hm(t: str) -> str:
    h, m = t.split(":")[:2]
    return f"{int(h):02d}{int(m):02d}00"


def load_places() -> dict:
    if PLACES_FILE.exists():
        try:
            return json.loads(PLACES_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


COMMUTE_FILE = ROOT / "commute.json"
_COMMUTE = None


def load_commute() -> dict:
    global _COMMUTE
    if _COMMUTE is None:
        try:
            _COMMUTE = json.loads(COMMUTE_FILE.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            _COMMUTE = {}
    return _COMMUTE


def parse_alarm(v):
    """auto / off / 分钟数；auto 按通勤时间动态算。"""
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("", "auto"):
        return None
    if s in ("off", "0", "none", "no"):
        return 0
    try:
        return max(0, int(s))
    except ValueError:
        return None


def alarm_info(e: dict, fixed=None):
    """返回 (通勤预留分钟, 交通方式, 距离km)。5km 内电动车，更远打车。

    这是「该出发了」的提前量，只用于日历提醒（VALARM）和备注文案；
    闹钟由 iOS 快捷指令按班次开始时间建，不读这个值。
    """
    if fixed is not None:
        return fixed, "", 0.0
    c = load_commute()
    info = (c.get("stores") or {}).get(e["store"]) or {}
    if not info:
        return 0, "", 0.0
    km = float(info.get("km") or 0)
    drive = float(info.get("drive_min") or 0)
    modes = c.get("modes") or {}
    eb = modes.get("ebike") or {}
    tx = modes.get("taxi") or {}
    forced = (info.get("mode") or "").strip()
    use_ebike = forced == "ebike" or (not forced and km <= float(eb.get("max_km", 5)))
    if use_ebike:
        label = eb.get("label", "电动车")
        base = km / float(eb.get("speed_kmh", 16)) * 60 + float(eb.get("extra_min", 5))
    else:
        label = tx.get("label", "打车")
        base = drive * float(tx.get("traffic_factor", 1.8)) + float(tx.get("extra_min", 8))
    minutes = int(round(base / 5.0)) * 5
    minutes = max(int(c.get("min_alarm", 15)), min(int(c.get("max_alarm", 180)), minutes))
    return minutes, label, km


def amap_search_url(keyword: str) -> str:
    return ("https://uri.amap.com/search?keyword="
            + urllib.parse.quote(keyword, safe="") + "&city=440300")


def _stamp(schedule: dict) -> str:
    """用识别时间做 DTSTAMP，保证同一份数据生成结果一致。"""
    gen = schedule.get("generated_at")
    if gen:
        try:
            return datetime.fromisoformat(gen).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        except ValueError:
            pass
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def collect_events(schedule: dict, keep_all: bool = False) -> tuple[list, int]:
    """返回 (要发布的事件, 被清理的历史条数)。

    默认保留「未结束 + 结束不满 RETAIN_DAYS 天」的班次，只有超出窗口的旧班次
    才从日历里删掉（滚动保留一个月，用户 2026-11-27 要求）；keep_all=True 全留。
    """
    days = [d for d in schedule.get("days", []) if d.get("shift") != "休息"]
    places = load_places()
    now = _now()
    cutoff = now - timedelta(days=RETAIN_DAYS)
    out, skipped = [], 0
    for d in sorted(days, key=lambda x: (x["date"], x["shift"])):
        shift = d["shift"]
        cfg = SHIFTS.get(shift)
        if not cfg:
            continue
        day = date.fromisoformat(d["date"])
        start_dt = datetime.combine(day, dtime.fromisoformat(cfg["start"]), tzinfo=TZOFF)
        end_dt = datetime.combine(day, dtime.fromisoformat(cfg["end"]), tzinfo=TZOFF)
        if not keep_all and end_dt <= cutoff:
            skipped += 1
            continue
        store = d.get("store", "") or ""
        place = places.get(store, {})
        out.append({
            "day": day,
            "shift": shift,
            "cfg": cfg,
            "store": store,
            "full": place.get("full") or store,
            "addr": place.get("address", ""),
            "uid": hashlib.sha1(f"{d['date']}|{shift}|{store}".encode()).hexdigest()[:20] + "@paiban2ics",
        })
    return out, skipped


def _calendar_header(name: str = "排班") -> list:
    return [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//paiban2ics//DeepSeek Vision//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
        f"X-WR-CALNAME:{_esc(name)}",
        f"X-WR-TIMEZONE:{TZID}",
        "BEGIN:VTIMEZONE",
        f"TZID:{TZID}",
        "BEGIN:STANDARD",
        "DTSTART:19700101T000000",
        "TZOFFSETFROM:+0800",
        "TZOFFSETTO:+0800",
        "TZNAME:CST",
        "END:STANDARD",
        "END:VTIMEZONE",
    ]


# VALARM 里必须带 UID + X-WR-ALARMUID（两者同值）：
# Apple 自己写进 iCloud 的每条提醒都是这个形状；不带的话 iOS 日历
# 会把它当成「未命名提醒」，事件详情里显示成「无」（2026-11-13 用户真机遇到，
# 同一事件 Android 能正常显示两条）。
# 用 uuid5 从「事件 UID + 提醒标签」推出稳定值，重复发布同一班次不会换 ID。
ALARM_NS = uuid.UUID("6f9619ff-8b86-d011-b42d-00c04fc964ff")


def _valarm(e: dict, minutes: int, label: str) -> list:
    uid = str(uuid.uuid5(ALARM_NS, f"{e['uid']}|{label}|{int(minutes)}"))
    trigger = f"-PT{int(minutes)}M" if minutes else "PT0S"
    # Keep the same property order as events created by Apple Calendar:
    # ACTION → DESCRIPTION → TRIGGER → UID → X-WR-ALARMUID.  iOS has
    # historically displayed imported alarms as “无” when this order was
    # different, even though the iCalendar properties are otherwise valid.
    return ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_esc(label)}",
            f"TRIGGER:{trigger}", f"UID:{uid}", f"X-WR-ALARMUID:{uid}",
            "END:VALARM"]


def _event_lines(e: dict, stamp: str, fixed_alarm=None) -> list:
    cfg, day, shift = e["cfg"], e["day"], e["shift"]
    store, full, addr = e["store"], e["full"], e["addr"]
    summary = shift + (f"·{store}" if store else "")
    minutes, mode, km = alarm_info(e, fixed_alarm)
    desc = ""
    if minutes:
        # 第一行单独放「预留：N 分钟」，两个用途：
        #   1. 人和快捷指令都能读：闹钟与日历提醒用同一个提前量
        #   2. 这一行足够短，不会被 iCalendar 的 75 字节折行切断
        desc = f"预留：{minutes} 分钟\n"
    if fixed_alarm != 0:
        desc += f"前一晚：{NIGHT_ALARM.strftime('%H:%M')} 提醒（独立日历）\n"
    if minutes and shift in WAKE_SHIFTS:
        wake = (datetime.combine(day, dtime.fromisoformat(cfg["start"]))
                - timedelta(minutes=minutes + WAKE_LEAD))
        desc += f"起床：{wake.strftime('%H:%M')} 洗漱\n"
    desc += f"班次：{shift} {cfg['start']}-{cfg['end']}"
    if cfg.get("note"):
        desc += f"（{cfg['note']}）"
    if store:
        desc += f"\n门店：{full}"
        if addr:
            desc += f"\n地址：{addr}"
    if minutes:
        leave = datetime.combine(day, dtime.fromisoformat(cfg["start"])) - timedelta(minutes=minutes)
        desc += f"\n通勤：{mode} {km:.1f} km，{leave.strftime('%H:%M')} 出发"
    lines = [
        "BEGIN:VEVENT",
        f"UID:{e['uid']}",
        f"DTSTAMP:{stamp}",
        f"DTSTART;TZID={TZID}:{day.strftime('%Y%m%d')}T{_hm(cfg['start'])}",
        f"DTEND;TZID={TZID}:{day.strftime('%Y%m%d')}T{_hm(cfg['end'])}",
        f"SUMMARY:{_esc(summary)}",
    ]
    if store:
        loc = f"{full}，{addr}" if addr else full
        lines.append(f"LOCATION:{_esc(loc)}")
        if addr:
            lines.append(f"URL:{amap_search_url(full + ' ' + addr)}")
    lines += [f"DESCRIPTION:{_esc(desc)}", "STATUS:CONFIRMED", "TRANSP:OPAQUE"]
    if minutes:
        alarms = []  # (提前分钟, 标签)，按响铃从早到晚排
        if shift in WAKE_SHIFTS:
            wake_label = "起床洗漱"
            if e["store"]:
                wake_label += f" · {e['store']}"
            alarms.append((int(minutes) + WAKE_LEAD, wake_label))
        leave_label = "该出发了"
        if e["store"]:
            leave_label += f" · {mode}到{e['store']}"
        alarms.append((int(minutes), leave_label))
        # 早班 / 白班保留起床与出发；晚班只有出发。
        for mins, label in alarms:
            lines += _valarm(e, mins, label)
    lines.append("END:VEVENT")
    return lines


def collect_night_events(events: list, alarm=None) -> list:
    """从同一批排班生成独立提醒；不依赖门店是否有通勤数据。"""
    if alarm == 0:
        return []
    return [dict(e, is_night=True, uid=f"night-{e['uid']}") for e in events]


def _night_event_lines(e: dict, stamp: str) -> list:
    start = datetime.combine(e["day"] - timedelta(days=1), NIGHT_ALARM)
    end = start + timedelta(minutes=5)
    shift = e["shift"]
    place = e["store"]
    # 用户 2026-12-13：标题从「明天早班」改为带星期（如「周二早班」）
    wd = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")[e["day"].weekday()]
    title = f"{wd}{shift}" + (f" · {place}" if place else "")
    desc = f"{e['day']} {shift} {e['cfg']['start']}–{e['cfg']['end']}"
    if e["store"]:
        desc += f"\n门店：{e['full']}"
    return [
        "BEGIN:VEVENT", f"UID:{e['uid']}", f"DTSTAMP:{stamp}",
        f"DTSTART;TZID={TZID}:{start:%Y%m%dT%H%M%S}",
        f"DTEND;TZID={TZID}:{end:%Y%m%dT%H%M%S}",
        f"SUMMARY:{_esc(title)}", f"DESCRIPTION:{_esc(desc)}",
        "STATUS:CONFIRMED", "TRANSP:TRANSPARENT",
        *_valarm(e, 0, title), "END:VEVENT",
    ]


def _ics_text(lines: list) -> str:
    return "\r\n".join(_fold(x) for x in lines) + "\r\n"


def build_ics(schedule: dict, path: Path, alarm=None, keep_all: bool = False) -> tuple[int, int]:
    events, skipped = collect_events(schedule, keep_all)
    if not events:
        die("没有可导入的班次（全是休息或都已结束）")
    lines = _calendar_header()
    stamp = _stamp(schedule)
    for e in events:
        lines += _event_lines(e, stamp, alarm)
    lines.append("END:VCALENDAR")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_ics_text(lines), encoding="utf-8", newline="")
    return len(events), skipped


def build_night_ics(schedule: dict, path: Path, alarm=None, keep_all: bool = False) -> int:
    events, _ = collect_events(schedule, keep_all)
    reminders = collect_night_events(events, alarm)
    lines = _calendar_header(NIGHT_CALENDAR[0])
    stamp = _stamp(schedule)
    for e in reminders:
        lines += _night_event_lines(e, stamp)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_ics_text(lines + ["END:VCALENDAR"]), encoding="utf-8", newline="")
    return len(reminders)


ALARM_LABEL = "排班"


def build_alarms(schedule: dict, path: Path, alarm=None,
                 keep_all: bool = False, days: int = 0) -> tuple[int, Path]:
    """导出全部未结束班次的闹钟清单。

    默认 days=0 表示不截断（覆盖所有未结束班次）；给正数则只看未来这么多天。
    字段语义（别混）：
      at          闹钟响铃时间 = 班次开始 - 通勤预留（跟日历提醒同一时刻）
      time        同上，只取 HH:MM
      start       班次开始时间
      start_time  同上，只取 HH:MM
      lead/notify 通勤预留分钟
      wake        早班/白班的「起床洗漱」时刻（HH:MM），只做参考；
                  时钟闹钟仍只建 at 这一条（用户 2026-11-13：快捷指令先不动）
    快捷指令流程：客户端按「当前时间」从 alarms[] 里挑第一条还没到、
    且在 24 小时内的，再按 at 建闹钟。这里不做「今天/明天」的判断：
    JSON 是发布时的快照，放久了就会过期，判断必须交给运行时的快捷指令。
    """
    events, _ = collect_events(schedule, keep_all)
    now = _now()
    limit = now + timedelta(days=days) if days > 0 else None
    out = []
    for e in events:
        minutes, mode, km = alarm_info(e, alarm)
        if not minutes:
            continue
        start_dt = datetime.combine(e["day"], dtime.fromisoformat(e["cfg"]["start"]), tzinfo=TZOFF)
        at = start_dt - timedelta(minutes=minutes)
        if at <= now or (limit and at > limit):
            continue
        entry = {
            "label": f"{ALARM_LABEL}·{e['shift']}",
            "at": at.strftime("%Y-%m-%dT%H:%M:00"),
            "start": start_dt.strftime("%Y-%m-%dT%H:%M:00"),
            "time": at.strftime("%H:%M"),
            "start_time": start_dt.strftime("%H:%M"),
            "date": e["day"].isoformat(),
            "shift": e["shift"],
            "commute": mode,
            "lead": minutes,
        }
        if e["shift"] in WAKE_SHIFTS:
            # 只放进清单给人和调试用；时钟闹钟仍按 time 那一条建
            entry["wake"] = (at - timedelta(minutes=WAKE_LEAD)).strftime("%H:%M")
        out.append(entry)
    out.sort(key=lambda x: x["at"])
    # 只给清单，不给「下一次该建哪个」：那是运行时的事。
    # 快捷指令用「当前时间」在 alarms[] 里挑，所以这份文件放多久都不会过期。
    data = {
        "generated_at": _now().strftime("%Y-%m-%dT%H:%M:%S"),
        "timezone": TZID,
        "label_prefix": ALARM_LABEL,
        "window_days": days,
        "count": len(out),
        "alarms": out,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return len(out), path


def event_ics(e: dict, stamp: str, alarm=None) -> str:
    if e.get("is_night"):
        lines = _calendar_header(NIGHT_CALENDAR[0]) + _night_event_lines(e, stamp)
    else:
        lines = _calendar_header() + _event_lines(e, stamp, alarm)
    return _ics_text(lines + ["END:VCALENDAR"])


# ---------------------------------------------------------------- CalDAV
CALDAV_ENV = Path.home() / ".config" / "paiban" / "caldav.env"
NS = {"D": "DAV:", "C": "urn:ietf:params:xml:ns:caldav"}
_PRINCIPAL_XML = ('<?xml version="1.0" encoding="utf-8"?><D:propfind xmlns:D="DAV:">'
                  '<D:prop><D:current-user-principal/></D:prop></D:propfind>')
_HOME_XML = ('<?xml version="1.0" encoding="utf-8"?><D:propfind xmlns:D="DAV:" '
             'xmlns:C="urn:ietf:params:xml:ns:caldav"><D:prop><C:calendar-home-set/>'
             '</D:prop></D:propfind>')
_LIST_XML = ('<?xml version="1.0" encoding="utf-8"?><D:propfind xmlns:D="DAV:" '
             'xmlns:C="urn:ietf:params:xml:ns:caldav"><D:prop><D:displayname/>'
             '<D:resourcetype/></D:prop></D:propfind>')
_REPORT_XML = ('<?xml version="1.0" encoding="utf-8"?><C:calendar-query xmlns:D="DAV:" '
               'xmlns:C="urn:ietf:params:xml:ns:caldav"><D:prop><D:getetag/>'
               '<C:calendar-data/></D:prop><C:filter><C:comp-filter name="VCALENDAR"/>'
               '</C:filter></C:calendar-query>')
_ETAG_XML = ('<?xml version="1.0" encoding="utf-8"?><D:propfind xmlns:D="DAV:">'
             '<D:prop><D:getetag/></D:prop></D:propfind>')


def _read_env_file(path: Path) -> dict:
    d = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
    return d


def caldav_config() -> tuple[str, str]:
    conf = _read_env_file(CALDAV_ENV)
    user = os.environ.get("ICLOUD_USER") or conf.get("ICLOUD_USER", "")
    pwd = os.environ.get("ICLOUD_PASS") or conf.get("ICLOUD_PASS", "")
    if not user or not pwd:
        die(f"没有 CalDAV 凭据：设置 ICLOUD_USER / ICLOUD_PASS，或写入 {CALDAV_ENV}")
    return user, pwd


def _dav_full(method: str, url: str, body: str | None, user: str, pwd: str,
              depth: str = "0", ctype: str = "application/xml; charset=utf-8",
              timeout: int = 60) -> tuple[int, str, http.client.HTTPMessage]:
    """返回 (状态码, 正文, 响应头)。响应头只有 PUT 之后取新 ETag 用得到。"""
    auth = base64.b64encode(f"{user}:{pwd}".encode()).decode()
    headers = {"Authorization": "Basic " + auth, "User-Agent": "paiban2ics/1.0", "Depth": depth}
    if body is not None:
        headers["Content-Type"] = ctype
    req = urllib.request.Request(url, data=body.encode("utf-8") if body is not None else None,
                                 headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace"), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")[:400], e.headers
    except urllib.error.URLError as e:
        die(f"连不上 CalDAV：{e.reason}")


def _dav(method: str, url: str, body: str | None, user: str, pwd: str,
         depth: str = "0", ctype: str = "application/xml; charset=utf-8", timeout: int = 60):
    s, b, _ = _dav_full(method, url, body, user, pwd, depth, ctype, timeout)
    return s, b


SHIFT_CALENDARS = {
    "早班": ("排班·早班", "#34C759FF"),
    "晚班": ("排班·晚班", "#FF9500FF"),
    "白班": ("排班·白班", "#FF2D55FF"),
}
def _caldav_discover(user: str, pwd: str) -> str:
    base = "https://caldav.icloud.com"
    s, b = _dav("PROPFIND", base + "/", _PRINCIPAL_XML, user, pwd)
    if s not in (200, 207):
        die(f"CalDAV 认证失败：HTTP {s}")
    href = ET.fromstring(b).find(".//D:current-user-principal/D:href", NS)
    if href is None:
        die("找不到日历账户（current-user-principal）")
    s, b = _dav("PROPFIND", urllib.parse.urljoin(base + "/", href.text), _HOME_XML, user, pwd)
    home = ET.fromstring(b).find(".//C:calendar-home-set/D:href", NS)
    if home is None:
        die("找不到日历主目录（calendar-home-set）")
    return urllib.parse.urljoin(base + "/", home.text)


def _caldav_calendars(home_url: str, user: str, pwd: str) -> dict:
    s, b = _dav("PROPFIND", home_url, _LIST_XML, user, pwd, depth="1")
    if s not in (200, 207):
        die(f"读取日历列表失败：HTTP {s}")
    out = {}
    for resp in ET.fromstring(b).findall("D:response", NS):
        disp = resp.find(".//D:displayname", NS)
        h = resp.find("D:href", NS)
        if disp is not None and h is not None and (disp.text or "").strip():
            out[disp.text.strip()] = urllib.parse.urljoin(home_url, h.text)
    return out


def caldav_set_color(cal_url: str, user: str, pwd: str, color: str) -> None:
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<D:propertyupdate xmlns:D="DAV:" xmlns:I="http://apple.com/ns/ical/">'
            f'<D:set><D:prop><I:calendar-color>{color}</I:calendar-color></D:prop></D:set>'
            '</D:propertyupdate>')
    s, msg = _dav("PROPPATCH", cal_url, body, user, pwd)
    if s not in (200, 207):
        print(f"  警告：设置日历颜色失败 HTTP {s} {msg[:80]}", file=sys.stderr)


def _ensure_calendar(home: str, cals: dict, name: str, color: str,
                    user: str, pwd: str) -> str:
    """拿到日历 URL；不存在就新建并设色。颜色只在创建时写，不覆盖手动改的颜色。"""
    if name in cals:
        return cals[name]
    url = urllib.parse.urljoin(home, str(uuid.uuid4()).upper() + "/")
    body = ('<?xml version="1.0" encoding="utf-8"?><C:mkcalendar xmlns:D="DAV:" '
            'xmlns:C="urn:ietf:params:xml:ns:caldav"><D:set><D:prop>'
            f'<D:displayname>{_esc(name)}</D:displayname>'
            '<C:supported-calendar-component-set><C:comp name="VEVENT"/>'
            '</C:supported-calendar-component-set></D:prop></D:set></C:mkcalendar>')
    s, msg = _dav("MKCALENDAR", url, body, user, pwd)
    if s not in (200, 201):
        die(f"创建日历「{name}」失败：HTTP {s} {msg[:80]}")
    caldav_set_color(url, user, pwd, color)
    return url


def _norm_etag(v) -> str:
    """去掉引号和空白。没有就返回空串 —— 空串永远不会匹配，下次照常写。"""
    return (v or "").strip().strip('"').strip()


def _event_uid(text: str) -> str:
    """从 VEVENT 正文里取 UID。VALARM 自己也有 UID，要跳过。"""
    in_alarm = False
    for line in text.splitlines():
        if line == "BEGIN:VALARM":
            in_alarm = True
        elif line == "END:VALARM":
            in_alarm = False
        elif not in_alarm and line.startswith("UID:"):
            return line[4:].strip()
    return ""


def caldav_events(cal_url: str, user: str, pwd: str) -> dict:
    """返回 {事件UID: (href, ETag)}；服务器没给 ETag 时 ETag 是空串。"""
    s, b = _dav("REPORT", cal_url, _REPORT_XML, user, pwd, depth="1")
    if s not in (200, 207):
        die(f"读取日历事件失败：HTTP {s}")
    out = {}
    for resp in ET.fromstring(b).findall("D:response", NS):
        h = resp.find("D:href", NS)
        data = resp.find(".//C:calendar-data", NS)
        if h is None or data is None or not data.text:
            continue
        uid = _event_uid(data.text)
        if uid:
            et = resp.find(".//D:getetag", NS)
            out[uid] = (urllib.parse.urljoin(cal_url, h.text),
                        _norm_etag(et.text if et is not None else None))
    return out


def _fetch_etag(href: str, user: str, pwd: str) -> str:
    """PUT 的响应头里没带 ETag 时，再问服务器一次。"""
    s, b = _dav("PROPFIND", href, _ETAG_XML, user, pwd)
    if s not in (200, 207):
        return ""
    el = ET.fromstring(b).find(".//D:getetag", NS)
    return _norm_etag(el.text if el is not None else None)


def _put_events(cal_url: str, events: list, stamp: str, alarm,
                user: str, pwd: str, cname: str) -> tuple[int, int, int]:
    """按 UID 增删改，返回 (写入, 跳过, 删除)。

    远端 ETag 还是上次写回去的那个、而且这次要写的内容没变，就不重复 PUT：
    重复写会让共享日历的对方反复收到更新，几十个班次也要多等几十个请求。
    两个条件缺一不可 —— 只比 ETag 会漏掉「通勤配置改了、提醒要更新」；
    只比内容又会把对方手改过的事件当成没变。
    """
    existing = caldav_events(cal_url, user, pwd)  # uid -> (href, etag)
    state_all = _load_cache(SYNC_CACHE, "calendars")
    state = state_all["calendars"].setdefault(cname, {})
    puts = skips = dels = 0
    desired = set()
    try:
        for e in events:
            desired.add(e["uid"])
            href, etag = existing.get(e["uid"]) or (urllib.parse.urljoin(
                cal_url, urllib.parse.quote(e["uid"], safe="@") + ".ics"), "")
            body = event_ics(e, stamp, alarm)
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
            done = state.get(e["uid"]) or {}
            if etag and done.get("etag") == etag and done.get("body") == digest:
                skips += 1
                continue
            s, msg, headers = _dav_full("PUT", href, body, user, pwd,
                                        ctype="text/calendar; charset=utf-8")
            if s not in (200, 201, 204):
                die(f"写入 {e['day']} 失败：HTTP {s} {msg[:120]}")
            new_etag = _norm_etag(headers.get("ETag")) or _fetch_etag(href, user, pwd)
            # 拿不到 ETag 就不记，下次照常重写 —— 宁可多写，不能漏写
            if new_etag:
                state[e["uid"]] = {"etag": new_etag, "body": digest}
            else:
                state.pop(e["uid"], None)
            puts += 1
        for uid, (href, _) in existing.items():
            if uid not in desired and uid.endswith("@paiban2ics"):
                s, _ = _dav("DELETE", href, None, user, pwd)
                if s in (200, 204, 404):
                    dels += 1
                    state.pop(uid, None)
    finally:
        # 中途 die 也把已经写完的记下来，下次不用从头写
        _save_cache(SYNC_CACHE, state_all, "同步状态")
    return puts, skips, dels


def sync_caldav(schedule: dict, keep_all: bool = False, alarm=None) -> tuple[int, int, int, str]:
    """每个班次写进对应颜色的日历；按 UID 增删改，只碰 @paiban2ics 事件。"""
    user, pwd = caldav_config()
    events, _ = collect_events(schedule, keep_all)
    if not events:
        die("没有要同步的班次")
    stamp = _stamp(schedule)
    home = _caldav_discover(user, pwd)
    cals = _caldav_calendars(home, user, pwd)
    puts = skips = dels = 0
    for shift, (cname, color) in SHIFT_CALENDARS.items():
        cal = _ensure_calendar(home, cals, cname, color, user, pwd)
        group = [e for e in events if e["shift"] == shift]
        p, k, d = _put_events(cal, group, stamp, alarm, user, pwd, cname)
        puts += p
        skips += k
        dels += d
    cname, color = NIGHT_CALENDAR
    reminders = collect_night_events(events, alarm)
    if reminders or cname in cals:
        cal = _ensure_calendar(home, cals, cname, color, user, pwd)
        p, k, d = _put_events(cal, reminders, stamp, alarm, user, pwd, cname)
        puts += p
        skips += k
        dels += d
    return puts, skips, dels, "、".join([*(c for c, _ in SHIFT_CALENDARS.values()), cname])


def _write_night_feed(schedule: dict, out: Path, args) -> None:
    path = out.with_name(NIGHT_ICS if out.name == "schedule.ics" else f"{out.stem}-night-reminders.ics")
    count = build_night_ics(schedule, path, parse_alarm(args.alarm), args.all)
    print(f"已生成 {path.name}：{count} 个前晚提醒", file=sys.stderr)


def cmd_build(args) -> None:
    src = Path(args.schedule)
    if not src.exists():
        die(f"找不到 {src}")
    schedule = json.loads(src.read_text(encoding="utf-8"))
    out = Path(args.out)
    kept, skipped = build_ics(schedule, out, parse_alarm(args.alarm), args.all)
    note = f"，清理 {skipped} 个超过 {RETAIN_DAYS} 天的旧班次" if skipped else ""
    print(f"已生成 {args.out}：{kept} 个班次{note}", file=sys.stderr)
    _write_night_feed(schedule, out, args)
    n, ap = build_alarms(schedule, out.with_name("alarms.json"),
                         parse_alarm(args.alarm), args.all, args.alarm_days)
    print(f"已生成 {ap.name}：{n} 个待建闹钟", file=sys.stderr)


def cmd_sync(args) -> None:
    src = Path(args.schedule)
    if not src.exists():
        die(f"找不到 {src}")
    schedule = json.loads(src.read_text(encoding="utf-8"))
    puts, skips, dels, name = sync_caldav(schedule, args.all, parse_alarm(args.alarm))
    note = f"，{skips} 个无变化已跳过" if skips else ""
    note += f"，删除 {dels} 个过期" if dels else ""
    print(f"已同步 {puts} 个班次到 iCloud「{name}」{note}", file=sys.stderr)


def _git_publish() -> None:
    if not (ROOT / ".git").exists():
        print("提示：不是 git 仓库，跳过推送", file=sys.stderr)
        return
    def run(*a):
        return subprocess.run(a, cwd=ROOT, capture_output=True, text=True)
    run("git", "add", "-A")
    if run("git", "diff", "--cached", "--quiet").returncode == 0:
        print("仓库无变化，跳过提交", file=sys.stderr)
        return
    r = run("git", "commit", "-m", "chore: 更新排班 " + date.today().isoformat())
    if r.returncode != 0:
        print("提交失败：" + (r.stderr or r.stdout).strip()[:200], file=sys.stderr)
        return
    r = run("git", "push", "origin", "main")
    if r.returncode == 0:
        print("已推送 GitHub", file=sys.stderr)
    else:
        print("推送失败：" + (r.stderr or r.stdout).strip()[:200], file=sys.stderr)


def cmd_publish(args) -> None:
    schedule_path = ROOT / "schedule.json"
    images = sorted(ROOT.glob("images/*.png")) + sorted(ROOT.glob("images/*.jpg"))
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if images and key:
        cmd_recognize(argparse.Namespace(images=[str(p) for p in images],
                                         out=str(schedule_path),
                                         no_cache=getattr(args, "no_cache", False)))
    elif images:
        print("提示：未设置 DEEPSEEK_API_KEY，跳过识别", file=sys.stderr)
    if not schedule_path.exists():
        die("没有 schedule.json")
    schedule = json.loads(schedule_path.read_text(encoding="utf-8"))
    out = ROOT / "docs" / "schedule.ics"
    kept, skipped = build_ics(schedule, out, parse_alarm(args.alarm), args.all)
    _write_night_feed(schedule, out, args)
    note = f"（清理 {skipped} 个超过 {RETAIN_DAYS} 天的旧班次）" if skipped else ""
    print(f"日历：{kept} 个班次{note}", file=sys.stderr)
    n, _ = build_alarms(schedule, ROOT / "docs" / "alarms.json",
                        parse_alarm(args.alarm), args.all, getattr(args, "alarm_days", 0))
    print(f"闹钟清单：{n} 个", file=sys.stderr)
    if not args.no_caldav:
        puts, skips, dels, name = sync_caldav(schedule, args.all, parse_alarm(args.alarm))
        note = f"，跳过 {skips} 个无变化" if skips else ""
        print(f"iCloud「{name}」：写入 {puts}，删除 {dels}{note}", file=sys.stderr)
    if not args.no_git:
        _git_publish()


def cmd_status(args) -> None:
    schedule = json.loads((ROOT / "schedule.json").read_text(encoding="utf-8"))
    events, cleaned = collect_events(schedule, False)
    if not events:
        print("没有未结束的班次")
        return
    now = _now()
    upcoming, past = [], []
    for e in events:
        end_dt = datetime.combine(e["day"], dtime.fromisoformat(e["cfg"]["end"]), tzinfo=TZOFF)
        (upcoming if end_dt > now else past).append(e)
    for e in upcoming:
        print(f"{e['day']}  {e['shift']}  {e['cfg']['start']}-{e['cfg']['end']}  {e['store']}")
    print(f"\n共 {len(upcoming)} 个未结束班次")
    if past:
        print(f"日历里还保留 {len(past)} 个已结束班次"
              f"（{past[0]['day']} ~ {past[-1]['day']}，滚动保留 {RETAIN_DAYS} 天）")
    if cleaned:
        print(f"下次发布会清理 {cleaned} 个超过 {RETAIN_DAYS} 天的旧班次")
    r = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True)
    print("仓库有未提交改动" if r.stdout.strip() else "仓库干净")


def cmd_update(args) -> None:
    images = sorted(ROOT.glob("images/*.png")) + sorted(ROOT.glob("images/*.jpg"))
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    schedule_path = ROOT / "schedule.json"
    if images and key:
        cmd_recognize(argparse.Namespace(images=[str(p) for p in images],
                                         out=str(schedule_path),
                                         no_cache=getattr(args, "no_cache", False)))
    elif images:
        print("提示：未设置 DEEPSEEK_API_KEY，跳过识别，沿用已有 schedule.json", file=sys.stderr)
    if not schedule_path.exists():
        die("没有 schedule.json，无法生成")
    schedule = json.loads(schedule_path.read_text(encoding="utf-8"))
    out = ROOT / "docs" / "schedule.ics"
    kept, skipped = build_ics(schedule, out, parse_alarm(args.alarm), args.all)
    _write_night_feed(schedule, out, args)
    note = f"，清理 {skipped} 个超过 {RETAIN_DAYS} 天的旧班次" if skipped else ""
    print(f"已生成 docs/schedule.ics：{kept} 个班次{note}", file=sys.stderr)
    n, _ = build_alarms(schedule, ROOT / "docs" / "alarms.json",
                        parse_alarm(args.alarm), args.all, getattr(args, "alarm_days", 0))
    print(f"已生成 docs/alarms.json：{n} 个待建闹钟", file=sys.stderr)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="排班表截图 -> 日历(.ics)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("recognize", help="用多模态模型识别截图，输出 schedule.json")
    p.add_argument("images", nargs="+")
    p.add_argument("-o", "--out", default="schedule.json")
    p.add_argument("--no-cache", action="store_true", help="不用识别缓存，全部截图重新识别")
    p.set_defaults(func=cmd_recognize)

    p = sub.add_parser("build", help="由 schedule.json 生成 .ics")
    p.add_argument("schedule", nargs="?", default="schedule.json")
    p.add_argument("-o", "--out", default="docs/schedule.ics")
    p.add_argument("--alarm", default="auto", help="auto=按通勤时间，off=不提醒，或固定分钟数")
    p.add_argument("--all", action="store_true", help=f"保留全部历史班次（默认滚动保留 {RETAIN_DAYS} 天）")
    p.add_argument("--alarm-days", type=int, default=0, help="alarms.json 覆盖未来几天，0=全部未结束班次（默认 0）")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("publish", help="识别 + 生成 + 同步 iCloud + 推送 GitHub")
    p.add_argument("--no-git", action="store_true", help="不提交推送")
    p.add_argument("--no-caldav", action="store_true", help="不同步 iCloud")
    p.add_argument("--no-cache", action="store_true", help="不用识别缓存，全部截图重新识别")
    p.add_argument("--alarm", default="auto", help="auto=按通勤时间，off=不提醒，或固定分钟数")
    p.add_argument("--all", action="store_true", help=f"保留全部历史班次（默认滚动保留 {RETAIN_DAYS} 天）")
    p.add_argument("--alarm-days", type=int, default=0, help="alarms.json 覆盖未来几天，0=全部未结束班次（默认 0）")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("status", help="查看未结束的班次")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("sync-caldav", help="同步到 iCloud 日历")
    p.add_argument("schedule", nargs="?", default="schedule.json")
    p.add_argument("--all", action="store_true", help=f"包含全部历史班次（默认滚动保留 {RETAIN_DAYS} 天）")
    p.add_argument("--alarm", default="auto", help="auto=按通勤时间，off=不提醒，或固定分钟数")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("update", help="识别 images/ 下所有截图并重新生成")
    p.add_argument("--no-cache", action="store_true", help="不用识别缓存，全部截图重新识别")
    p.add_argument("--alarm", default="auto", help="auto=按通勤时间，off=不提醒，或固定分钟数")
    p.add_argument("--all", action="store_true", help=f"保留全部历史班次（默认滚动保留 {RETAIN_DAYS} 天）")
    p.add_argument("--alarm-days", type=int, default=0, help="alarms.json 覆盖未来几天，0=全部未结束班次（默认 0）")
    p.set_defaults(func=cmd_update)

    args = ap.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
