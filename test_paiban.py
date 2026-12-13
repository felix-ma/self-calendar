#!/usr/bin/env python3
"""paiban.py 的回归测试（只用标准库）。

跑法：python3 -m unittest test_paiban -v

覆盖：
- normalize_week：别名、跨年、7 天校验、未知班次、日期不连续
- _fold：RFC 5545 折行边界（≤75 字节、UTF-8 不拆、展开还原）
- alarm_info：电动车 / 打车 / 强制 mode / 未知门店 / 上下限
- collect_events：31 天滚动窗口的边界、休息与未知班次、排序、UID 稳定
- _event_lines：早班两条 VALARM、晚班一条、独立前晚事件一条、UID == X-WR-ALARMUID、
  页面四个备注正则能匹配生成的 DESCRIPTION
- build_ics / build_alarms：确定性输出、折行、排序、days 截断
- 识别缓存：命中、--no-cache、指纹变化（模型 / 提示词 / 图片）、损坏当空、
  失败时已识别的先落盘、只存 normalize 后结果
- CalDAV 跳过逻辑：本地假服务器测 _put_events 的写 / 跳过 / 删除 /
  手改检测 / ETag 兜底 / 缓存丢失 / 中途失败落盘

测试里全部用假门店名，不出现真实门店。
"""
import argparse
import contextlib
import copy
import hashlib
import io
import json
import os
import threading
import unittest
import urllib.parse
import xml.sax.saxutils as saxutils
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import paiban

STAMP = "20261127T143459Z"

FAKE_COMMUTE = {
    "min_alarm": 15,
    "max_alarm": 180,
    "modes": {
        "ebike": {"max_km": 5, "speed_kmh": 16, "extra_min": 5, "label": "骑电动车"},
        "taxi": {"traffic_factor": 1.8, "extra_min": 8, "label": "打车"},
    },
    "stores": {
        "近店": {"km": 3.0, "drive_min": 3.4},
        "远店": {"km": 11.8, "drive_min": 12.9},
        "强制电动": {"km": 9.0, "drive_min": 20.0, "mode": "ebike"},
        "超远": {"km": 100.0, "drive_min": 300.0},
    },
}


def sched(*days):
    """days: (date, shift, store) 元组 -> schedule.json 形状。"""
    return {
        "timezone": "Asia/Shanghai",
        "generated_at": "2026-11-27T14:34:59+00:00",
        "days": [{"date": d, "shift": s, "store": st} for d, s, st in days],
    }


def uid_of(date_s: str, shift: str, store: str) -> str:
    return hashlib.sha1(f"{date_s}|{shift}|{store}".encode()).hexdigest()[:20] + "@paiban2ics"


def href_of(uid: str) -> str:
    return "/cal/" + urllib.parse.quote(uid, safe="@") + ".ics"


# ---------------------------------------------------------------- 公共夹具
class PaibanCase(unittest.TestCase):
    NOW = datetime(2026, 11, 29, 9, 0, tzinfo=paiban.TZOFF)  # 周日 09:00

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp = Path(self.tmp.name)
        self.places = tmp / "places.json"
        self.places.write_text(json.dumps(
            {"近店": {"full": "近店旗舰店", "address": "测试路 1 号"}}, ensure_ascii=False),
            encoding="utf-8")
        for attr, val in (("PLACES_FILE", self.places),
                          ("RECOGNIZE_CACHE", tmp / "cache" / "recognize.json"),
                          ("SYNC_CACHE", tmp / "cache" / "caldav.json")):
            p = mock.patch.object(paiban, attr, val)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(paiban, "_COMMUTE", copy.deepcopy(FAKE_COMMUTE))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(paiban, "_now", lambda: self.NOW)
        p.start()
        self.addCleanup(p.stop)


# ---------------------------------------------------------------- 小工具
class TestHelpers(PaibanCase):
    def test_parse_alarm(self):
        self.assertIsNone(paiban.parse_alarm(None))
        self.assertIsNone(paiban.parse_alarm("auto"))
        self.assertIsNone(paiban.parse_alarm(""))
        self.assertIsNone(paiban.parse_alarm("abc"))
        self.assertEqual(paiban.parse_alarm("off"), 0)
        self.assertEqual(paiban.parse_alarm("0"), 0)
        self.assertEqual(paiban.parse_alarm("45"), 45)
        self.assertEqual(paiban.parse_alarm("-5"), 0)

    def test_norm_etag(self):
        self.assertEqual(paiban._norm_etag('"abc123"'), "abc123")
        self.assertEqual(paiban._norm_etag('  "abc"  '), "abc")
        self.assertEqual(paiban._norm_etag("abc"), "abc")
        self.assertEqual(paiban._norm_etag(None), "")
        self.assertEqual(paiban._norm_etag(""), "")

    def test_event_uid_skips_valarm(self):
        text = ("\r\n".join([
            "BEGIN:VEVENT", "UID:event-uid@paiban2ics",
            "BEGIN:VALARM", "UID:alarm-uid-1", "END:VALARM",
            "BEGIN:VALARM", "UID:alarm-uid-2", "END:VALARM",
            "END:VEVENT"]))
        self.assertEqual(paiban._event_uid(text), "event-uid@paiban2ics")
        self.assertEqual(paiban._event_uid("BEGIN:VEVENT\r\nEND:VEVENT"), "")

    def test_load_cache_bad_json_is_empty(self):
        path = Path(self.tmp.name) / "c.json"
        path.write_text("不是 JSON", encoding="utf-8")
        self.assertEqual(paiban._load_cache(path, "entries"),
                         {"version": 1, "entries": {}})
        self.assertEqual(paiban._load_cache(path, "calendars"),
                         {"version": 1, "calendars": {}})

    def test_load_cache_wrong_version_or_shape(self):
        path = Path(self.tmp.name) / "c.json"
        path.write_text(json.dumps({"version": 2, "entries": {"a": 1}}), encoding="utf-8")
        self.assertEqual(paiban._load_cache(path, "entries")["entries"], {})
        path.write_text(json.dumps({"version": 1, "entries": "不是字典"}), encoding="utf-8")
        self.assertEqual(paiban._load_cache(path, "entries")["entries"], {})

    def test_save_cache_warns_when_unwritable(self):
        blocker = Path(self.tmp.name) / "blocker"
        blocker.write_text("占位", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            paiban._save_cache(blocker / "c.json", {"version": 1, "entries": {}}, "测试缓存")
        self.assertIn("写不进去", err.getvalue())

    def test_valid_days_rejects_bad_shapes(self):
        ok = [{"date": "2026-11-30", "shift": "早班", "store": "近店"}] * 7
        self.assertTrue(paiban._valid_days(ok))
        self.assertFalse(paiban._valid_days(ok[:6]))          # 不是 7 天
        self.assertFalse(paiban._valid_days("nope"))
        bad = [dict(d, shift="夜班") for d in ok]              # 未知班次
        self.assertFalse(paiban._valid_days(bad))
        bad = [dict(d, store=3) for d in ok]                  # store 不是字符串
        self.assertFalse(paiban._valid_days(bad))
        bad = [dict(d, date="11-30") for d in ok]             # 不是 ISO 日期
        self.assertFalse(paiban._valid_days(bad))


# ---------------------------------------------------------------- 识别归一化
class TestNormalizeWeek(PaibanCase):
    def test_aliases_and_week(self):
        raw = {"days": [
            {"date": "11-30", "shift": "班一", "store": "近店"},
            {"date": "12-01", "shift": "班二", "store": "远店"},
            {"date": "12-02", "shift": "班三", "store": "强制电动"},
            {"date": "12-03", "shift": "休", "store": ""},
            {"date": "12-04", "shift": "早班", "store": "近店"},
            {"date": "12-05", "shift": "晚班", "store": "远店"},
            {"date": "12-06", "shift": "白班", "store": "近店"},
        ]}
        out = paiban.normalize_week(raw, today=date(2026, 11, 29))
        self.assertEqual([d["shift"] for d in out["days"]],
                         ["早班", "晚班", "白班", "休息", "早班", "晚班", "白班"])
        self.assertEqual(out["days"][0]["date"], "2026-11-30")
        self.assertEqual(out["days"][3]["store"], "")
        self.assertEqual(out["days"][6]["date"], "2026-12-06")

    def test_cross_year(self):
        raw = {"days": [
            {"date": "12-28", "shift": "班一", "store": "近店"},
            {"date": "12-29", "shift": "班二", "store": "远店"},
            {"date": "12-30", "shift": "班三", "store": "近店"},
            {"date": "12-31", "shift": "休", "store": ""},
            {"date": "01-01", "shift": "班一", "store": "近店"},
            {"date": "01-02", "shift": "班二", "store": "远店"},
            {"date": "01-03", "shift": "班三", "store": "近店"},
        ]}
        out = paiban.normalize_week(raw, today=date(2026, 12, 27))
        self.assertEqual(out["days"][0]["date"], "2026-12-28")
        self.assertEqual(out["days"][4]["date"], "2027-01-01")
        self.assertEqual(out["days"][6]["date"], "2027-01-03")

    def test_infer_year_from_monday(self):
        self.assertEqual(paiban._infer_year(10, 19, date(2028, 10, 1)), 2026)
        self.assertEqual(paiban._infer_year(11, 30, date(2026, 11, 29)), 2026)

    def test_errors(self):
        with self.assertRaisesRegex(ValueError, "不是 7 天"):
            paiban.normalize_week({"days": [{"date": "11-30", "shift": "早班"}] * 6})
        with self.assertRaisesRegex(ValueError, "未知班次"):
            paiban.normalize_week({"days": [
                {"date": f"11-{d}", "shift": "夜班"} for d in range(30, 37)]})
        with self.assertRaisesRegex(ValueError, "日期不连续"):
            paiban.normalize_week({"days": [
                {"date": "11-30", "shift": "早班"}, {"date": "12-02", "shift": "早班"},
            ] + [{"date": f"12-{d:02d}", "shift": "早班"} for d in range(3, 8)]})
        with self.assertRaisesRegex(ValueError, "不是对象"):
            paiban.normalize_week([])

    def test_fold_bounds_and_unfold(self):
        line = "DESCRIPTION:" + "很长的中文备注" * 30 + "ascii-tail-0123456789"
        folded = paiban._fold(line)
        for part in folded.split("\r\n "):
            self.assertLessEqual(len(part.encode("utf-8")), 75)
        self.assertEqual(folded.replace("\r\n ", ""), line)


# ---------------------------------------------------------------- 通勤提醒
class TestAlarmInfo(PaibanCase):
    def test_ebike_near(self):
        # 3 km 电动车：3/16*60+5 = 16.25 → 取整 15 分钟，夹下限后仍是 15
        self.assertEqual(paiban.alarm_info({"store": "近店"}), (15, "骑电动车", 3.0))

    def test_taxi_far(self):
        # 12.9 分钟车程：12.9*1.8+8 = 31.22 → 30 分钟
        self.assertEqual(paiban.alarm_info({"store": "远店"}), (30, "打车", 11.8))

    def test_forced_ebike(self):
        # 9 km 强制电动车：9/16*60+5 = 38.75 → 40 分钟
        self.assertEqual(paiban.alarm_info({"store": "强制电动"}), (40, "骑电动车", 9.0))

    def test_clamp_max(self):
        self.assertEqual(paiban.alarm_info({"store": "超远"}), (180, "打车", 100.0))

    def test_unknown_store_silent(self):
        self.assertEqual(paiban.alarm_info({"store": "不存在的店"}), (0, "", 0.0))

    def test_fixed_alarm(self):
        self.assertEqual(paiban.alarm_info({"store": "近店"}, 45), (45, "", 0.0))


# ---------------------------------------------------------------- 事件收集
class TestCollectEvents(PaibanCase):
    def test_window_and_skips(self):
        s = sched(
            ("2026-10-19", "早班", "近店"),    # 结束超 31 天 → 清理
            ("2026-10-29", "早班", "近店"),    # 刚好窗口边界内（结束 15:00 > cutoff 09:00）
            ("2026-11-29", "早班", "近店"),    # 进行中
            ("2026-12-06", "晚班", "远店"),    # 未来
            ("2026-11-30", "休息", ""),        # 休息不计
            ("2026-11-30", "神秘班", "近店"),  # 未知班次不计
        )
        events, skipped = paiban.collect_events(s)
        self.assertEqual(skipped, 1)
        self.assertEqual([(e["day"].isoformat(), e["shift"]) for e in events],
                         [("2026-10-29", "早班"), ("2026-11-29", "早班"),
                          ("2026-12-06", "晚班")])

    def test_boundary_cleared_next_day(self):
        # cutoff = now - 31 天；结束时刻 <= cutoff 才清
        with mock.patch.object(paiban, "_now",
                               lambda: datetime(2026, 11, 28, 15, 0, tzinfo=paiban.TZOFF)):
            s = sched(("2026-10-28", "早班", "近店"), ("2026-10-29", "早班", "近店"))
            events, skipped = paiban.collect_events(s)
        self.assertEqual(skipped, 1)
        self.assertEqual(events[0]["day"].isoformat(), "2026-10-29")

    def test_keep_all(self):
        s = sched(("2026-10-19", "早班", "近店"), ("2026-12-06", "晚班", "远店"))
        events, skipped = paiban.collect_events(s, keep_all=True)
        self.assertEqual((len(events), skipped), (2, 0))

    def test_uid_stable_and_suffix(self):
        s = sched(("2026-11-30", "早班", "近店"))
        e1, _ = paiban.collect_events(s)
        e2, _ = paiban.collect_events(s)
        self.assertEqual(e1[0]["uid"], e2[0]["uid"])
        self.assertEqual(e1[0]["uid"], uid_of("2026-11-30", "早班", "近店"))
        self.assertTrue(e1[0]["uid"].endswith("@paiban2ics"))

    def test_places_full_and_addr(self):
        s = sched(("2026-11-30", "早班", "近店"), ("2026-12-01", "晚班", "远店"))
        events, _ = paiban.collect_events(s)
        self.assertEqual(events[0]["full"], "近店旗舰店")
        self.assertEqual(events[0]["addr"], "测试路 1 号")
        self.assertEqual(events[1]["full"], "远店")   # places.json 没有就退回短名
        self.assertEqual(events[1]["addr"], "")


# ---------------------------------------------------------------- 事件行与 VALARM
class TestEventLines(PaibanCase):
    def morning(self):
        events, _ = paiban.collect_events(sched(("2026-11-30", "早班", "近店")))
        return events[0]

    def evening(self):
        events, _ = paiban.collect_events(sched(("2026-12-01", "晚班", "远店")))
        return events[0]

    @staticmethod
    def desc_of(e):
        body = paiban.event_ics(e, STAMP)
        unfolded = body.replace("\r\n ", "")
        for line in unfolded.split("\r\n"):
            if line.startswith("DESCRIPTION:"):
                return line[len("DESCRIPTION:"):].replace("\\n", "\n") \
                    .replace("\\,", ",").replace("\\;", ";")
        return ""

    def test_morning_only_wake_and_departure_valarms(self):
        lines = paiban._event_lines(self.morning(), STAMP)
        self.assertEqual([x for x in lines if x.startswith("TRIGGER:")],
                         ["TRIGGER:-PT45M", "TRIGGER:-PT15M"])
        # Match Apple Calendar's native VALARM property order for iOS.
        first = lines[lines.index("BEGIN:VALARM"):lines.index("END:VALARM") + 1]
        self.assertEqual(first[1:4], ["ACTION:DISPLAY", "DESCRIPTION:起床洗漱 · 近店", "TRIGGER:-PT45M"])

    def test_separate_night_event_with_single_at_start_alarm(self):
        event = dict(self.morning(), full="近店社区健康服务中心")
        night, late = paiban.collect_night_events([event, self.evening()])
        # 2026-11-30 周一：前晚提醒标题带星期（用户 2026-12-13）
        self.assertIn("SUMMARY:周二晚班", paiban.event_ics(late, STAMP))
        self.assertEqual(night["uid"], "night-" + event["uid"])
        body = paiban.event_ics(night, STAMP)
        self.assertIn("X-WR-CALNAME:排班·前晚提醒", body)
        self.assertIn("SUMMARY:周一早班 · 近店\r\n", body)
        self.assertIn("DESCRIPTION:周一早班 · 近店\r\n", body)
        self.assertIn("DTSTART;TZID=Asia/Shanghai:20261129T210000", body)
        self.assertIn("TRANSP:TRANSPARENT", body)
        self.assertEqual([x for x in body.splitlines() if x.startswith("TRIGGER:")],
                         ["TRIGGER:PT0S"])
        lines = body.split("BEGIN:VALARM\r\n", 1)[1].splitlines()
        self.assertEqual(next(x[4:] for x in lines if x.startswith("UID:")),
                         next(x[14:] for x in lines if x.startswith("X-WR-ALARMUID:")))
        self.assertEqual(paiban.collect_night_events([event], alarm=0), [])

    def test_night_feed_is_separate_and_can_be_empty(self):
        data = sched(("2026-12-01", "白班", ""), ("2026-12-02", "晚班", "远店"))
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "night-reminders.ics"
            self.assertEqual(paiban.build_night_ics(data, path), 2)
            body = path.read_text()
            self.assertIn("DTSTART;TZID=Asia/Shanghai:20261130T210000", body)
            self.assertIn("SUMMARY:周二白班", body)
            self.assertEqual(paiban.build_night_ics(data, path, alarm=0), 0)
            self.assertNotIn("BEGIN:VEVENT", path.read_text())

    def test_evening_one_valarm(self):
        lines = paiban._event_lines(self.evening(), STAMP)
        self.assertEqual([x for x in lines if x.startswith("TRIGGER:")],
                         ["TRIGGER:-PT30M"])
        desc = self.desc_of(self.evening())
        self.assertIn("前一晚：21:00 提醒（独立日历）", desc)
        self.assertNotIn("起床：", desc)
        self.assertIn("通勤：打车 11.8 km，14:30 出发", desc)

    def test_valarm_uid_pairing_and_stable(self):
        body1 = paiban.event_ics(self.morning(), STAMP)
        body2 = paiban.event_ics(self.morning(), STAMP)
        self.assertEqual(body1, body2)  # 同一份数据两次生成字节相同
        lines = body1.split("\r\n")
        uids = [x[4:] for x in lines if x.startswith("UID:") and "@" not in x]
        pairs = [x[len("X-WR-ALARMUID:"):] for x in lines if x.startswith("X-WR-ALARMUID:")]
        self.assertEqual(len(uids), 2)
        self.assertEqual(uids, pairs)

    def test_page_regexes_match_description(self):
        desc = self.desc_of(self.morning())
        self.assertRegex(desc, r"通勤：(骑电动车|打车)\s*([\d.]+)\s*km")
        m = re_search(r"，(\d{2}:\d{2})\s*出发", desc)
        self.assertEqual(m, "07:45")            # 08:00 - 15 分钟
        self.assertEqual(re_search(r"起床：(\d{2}:\d{2})", desc), "07:15")  # 08:00 - 45
        self.assertEqual(re_search(r"前一晚：(\d{2}:\d{2})", desc), "21:00")
        self.assertIn("预留：15 分钟", desc)

    def test_alarm_off_no_valarm(self):
        lines = paiban._event_lines(self.morning(), STAMP, fixed_alarm=0)
        self.assertNotIn(any(x.startswith("BEGIN:VALARM") for x in lines), [True])
        self.assertFalse(any(x.startswith("TRIGGER:") for x in lines))
        desc = "".join(x for x in lines if x.startswith("DESCRIPTION:"))
        self.assertNotIn("预留", desc)
        self.assertNotIn("通勤：", desc)


def re_search(pattern, text):
    import re
    m = re.search(pattern, text)
    return m.group(1) if m else None


# ---------------------------------------------------------------- 生成
class TestBuildIcs(PaibanCase):
    def test_count_crlf_fold_deterministic(self):
        s = sched(("2026-11-30", "早班", "近店"), ("2026-12-01", "晚班", "远店"))
        out = Path(self.tmp.name) / "a.ics"
        n, skipped = paiban.build_ics(s, out)
        self.assertEqual((n, skipped), (2, 0))
        text = out.read_bytes().decode("utf-8")
        self.assertEqual(text.count("BEGIN:VEVENT"), 2)
        self.assertTrue(text.endswith("\r\n"))
        for line in text.split("\r\n"):
            self.assertLessEqual(len(line.encode("utf-8")), 75)
        out2 = Path(self.tmp.name) / "b.ics"
        paiban.build_ics(s, out2)
        self.assertEqual(out.read_bytes(), out2.read_bytes())


class TestBuildAlarms(PaibanCase):
    def test_order_window_wake_fields(self):
        s = sched(
            ("2026-11-29", "早班", "近店"),   # at 07:45 已过（now 09:00）→ 不出现
            ("2026-11-30", "早班", "近店"),
            ("2026-12-01", "晚班", "远店"),
            ("2026-12-06", "早班", "近店"),
        )
        n, path = paiban.build_alarms(s, Path(self.tmp.name) / "alarms.json")
        self.assertEqual(n, 3)
        data = json.loads(path.read_text(encoding="utf-8"))
        ats = [a["at"] for a in data["alarms"]]
        self.assertEqual(ats, sorted(ats))
        self.assertEqual(data["generated_at"], "2026-11-29T09:00:00")
        first = data["alarms"][0]
        self.assertEqual(first["at"], "2026-11-30T07:45:00")
        self.assertEqual(first["wake"], "07:15")
        self.assertEqual(first["label"], "排班·早班")
        self.assertEqual(first["lead"], 15)
        self.assertEqual(first["commute"], "骑电动车")
        for key in ("at", "time", "start", "start_time", "date", "shift",
                    "commute", "lead", "label"):
            self.assertIn(key, first)
        second = data["alarms"][1]  # 晚班没有 wake
        self.assertEqual(second["time"], "14:30")
        self.assertNotIn("wake", second)
        # days=3：只看未来 3 天，12-06 被截掉
        n3, _ = paiban.build_alarms(s, Path(self.tmp.name) / "alarms3.json", days=3)
        self.assertEqual(n3, 2)


class TestStatus(PaibanCase):
    def test_cmd_status_output(self):
        root = Path(self.tmp.name)
        (root / "schedule.json").write_text(json.dumps(sched(
            ("2026-11-28", "晚班", "近店"),   # 已结束（22:00 < now 09:00）
            ("2026-11-29", "早班", "近店"),
            ("2026-12-06", "早班", "远店"),
        ), ensure_ascii=False), encoding="utf-8")
        p = mock.patch.object(paiban, "ROOT", root)
        p.start()
        self.addCleanup(p.stop)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            paiban.cmd_status(argparse.Namespace())
        out = buf.getvalue()
        self.assertIn("共 2 个未结束班次", out)
        self.assertIn("2026-11-29  早班", out)
        self.assertIn("日历里还保留 1 个已结束班次", out)


# ---------------------------------------------------------------- 识别缓存
RAW_A = {"days": [
    {"date": "11-30", "weekday": "周一", "shift": "班一", "store": "近店", "name": "某人"},
    {"date": "12-01", "weekday": "周二", "shift": "班二", "store": "远店", "name": "某人"},
    {"date": "12-02", "weekday": "周三", "shift": "班三", "store": "强制电动", "name": "某人"},
    {"date": "12-03", "weekday": "周四", "shift": "休", "store": "", "name": "某人"},
    {"date": "12-04", "weekday": "周五", "shift": "早班", "store": "近店", "name": "某人"},
    {"date": "12-05", "weekday": "周六", "shift": "晚班", "store": "远店", "name": "某人"},
    {"date": "12-06", "weekday": "周日", "shift": "白班", "store": "近店", "name": "某人"},
]}


def raw_b():
    """与 RAW_A 同日期，但 11-30 的门店不同（测合并冲突警告）。"""
    raw = copy.deepcopy(RAW_A)
    raw["days"][0]["store"] = "远店"
    return raw


class TestRecognizeCache(PaibanCase):
    def setUp(self):
        super().setUp()
        self.img = Path(self.tmp.name) / "a.png"
        self.img.write_bytes(b"fake-png-bytes-a")
        self.out = Path(self.tmp.name) / "out.json"
        self.calls = []
        p = mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"})
        p.start()
        self.addCleanup(p.stop)

    def recognize_mock(self, fn):
        def wrapper(path, key):
            self.calls.append(path.name)
            return fn(path, key)
        p = mock.patch.object(paiban, "recognize_image", side_effect=wrapper)
        p.start()
        self.addCleanup(p.stop)

    def run_recognize(self, images=None, **kw):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            paiban.cmd_recognize(argparse.Namespace(
                images=[str(i) for i in (images or [self.img])],
                out=str(self.out), **kw))
        return err.getvalue()

    def test_first_run_then_cache_hit(self):
        self.recognize_mock(lambda p, k: copy.deepcopy(RAW_A))
        out = self.run_recognize()
        self.assertEqual(self.calls, ["a.png"])
        self.assertIn("已写入", out)
        data = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(len(data["days"]), 7)
        self.assertEqual(set(data["days"][0].keys()), {"date", "shift", "store"})
        # 第二次：0 次模型调用，打印「用缓存」
        err = self.run_recognize()
        self.assertEqual(self.calls, ["a.png"])
        self.assertIn("a.png 用缓存", err)
        self.assertIn("7 天，1 张用缓存", err)
        # 缓存文件里没有姓名
        cache_text = paiban.RECOGNIZE_CACHE.read_text(encoding="utf-8")
        self.assertNotIn("name", cache_text)
        self.assertNotIn("某人", cache_text)

    def test_no_cache_reruns_but_writes_back(self):
        self.recognize_mock(lambda p, k: copy.deepcopy(RAW_A))
        self.run_recognize()
        self.run_recognize(no_cache=True)
        self.assertEqual(self.calls, ["a.png", "a.png"])

    def test_fingerprint_changes_miss(self):
        self.recognize_mock(lambda p, k: copy.deepcopy(RAW_A))
        self.run_recognize()
        n0 = len(self.calls)
        # 换模型 → 未命中
        with mock.patch.object(paiban, "MODEL", "other-model"):
            self.run_recognize()
        self.assertEqual(len(self.calls), n0 + 1)
        # 换提示词 → 未命中
        with mock.patch.object(paiban, "PROMPT", "换了提示词"):
            self.run_recognize()
        self.assertEqual(len(self.calls), n0 + 2)
        # 换图片内容 → 未命中
        img2 = Path(self.tmp.name) / "b.png"
        img2.write_bytes(b"fake-png-bytes-b")
        self.run_recognize(images=[img2])
        self.assertEqual(self.calls[-1], "b.png")

    def test_corrupt_cache_treated_empty(self):
        self.recognize_mock(lambda p, k: copy.deepcopy(RAW_A))
        self.run_recognize()
        paiban.RECOGNIZE_CACHE.write_text("坏掉的缓存", encoding="utf-8")
        self.run_recognize()
        self.assertEqual(self.calls, ["a.png", "a.png"])

    def test_invalid_cached_days_miss(self):
        self.recognize_mock(lambda p, k: copy.deepcopy(RAW_A))
        self.run_recognize()
        cache = json.loads(paiban.RECOGNIZE_CACHE.read_text(encoding="utf-8"))
        key = next(iter(cache["entries"]))
        cache["entries"][key]["days"] = cache["entries"][key]["days"][:6]
        paiban.RECOGNIZE_CACHE.write_text(json.dumps(cache, ensure_ascii=False),
                                          encoding="utf-8")
        self.run_recognize()
        self.assertEqual(self.calls, ["a.png", "a.png"])

    def test_failure_keeps_first_image_cached(self):
        def fn(path, key):
            if path.name == "c.png":
                raise ValueError("识别结果不是 7 天（3 天）")
            return copy.deepcopy(RAW_A)
        self.recognize_mock(fn)
        bad = Path(self.tmp.name) / "c.png"
        bad.write_bytes(b"fake-png-bytes-c")
        with self.assertRaises(SystemExit):
            self.run_recognize(images=[self.img, bad])
        self.assertEqual(self.calls, ["a.png", "c.png", "c.png"])  # c 重试过一次
        cache = json.loads(paiban.RECOGNIZE_CACHE.read_text(encoding="utf-8"))
        self.assertIn(paiban._cache_key(self.img), cache["entries"])
        self.assertNotIn(paiban._cache_key(bad), cache["entries"])

    def test_conflict_warning_later_image_wins(self):
        raws = {"a.png": copy.deepcopy(RAW_A), "b.png": raw_b()}
        self.recognize_mock(lambda p, k: copy.deepcopy(raws[p.name]))
        img_b = Path(self.tmp.name) / "b.png"
        img_b.write_bytes(b"fake-png-bytes-b")
        err = self.run_recognize(images=[self.img, img_b])
        self.assertIn("警告：2026-11-30 两图内容不一致", err)
        data = json.loads(self.out.read_text(encoding="utf-8"))
        day30 = next(d for d in data["days"] if d["date"] == "2026-11-30")
        self.assertEqual(day30["store"], "远店")  # 后一张胜出


# ---------------------------------------------------------------- 假 CalDAV
class FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _read(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n).decode("utf-8") if n else ""

    def _reply_xml(self, status, payload):
        data = payload.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_REPORT(self):
        self._read()
        self.server.requests.append(("REPORT", self.path))
        rows = []
        for path in sorted(self.server.store):
            body, etag = self.server.store[path]
            et = f"<D:getetag>{etag}</D:getetag>" if self.server.send_report_etag else ""
            rows.append(
                f"<D:response><D:href>{path}</D:href><D:propstat><D:prop>{et}"
                f"<C:calendar-data>{saxutils.escape(body)}</C:calendar-data>"
                f"</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>"
                f"</D:response>")
        xml = ('<?xml version="1.0" encoding="utf-8"?>'
               '<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
               + "".join(rows) + "</D:multistatus>")
        self._reply_xml(207, xml)

    def do_PROPFIND(self):
        self._read()
        self.server.requests.append(("PROPFIND", self.path))
        etag = self.server.store.get(self.path, ("", ""))[1]
        xml = ('<?xml version="1.0" encoding="utf-8"?>'
               '<D:multistatus xmlns:D="DAV:"><D:response><D:href>' + self.path +
               '</D:href><D:propstat><D:prop><D:getetag>' + etag +
               '</D:getetag></D:prop></D:propstat></D:response></D:multistatus>')
        self._reply_xml(207, xml)

    def do_PUT(self):
        body = self._read()
        self.server.requests.append(("PUT", self.path))
        if self.server.put_status:
            self.send_response(self.server.put_status)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        etag = '"' + hashlib.sha1(body.encode("utf-8")).hexdigest()[:20] + '"'
        existed = self.path in self.server.store
        self.server.store[self.path] = (body, etag)
        self.send_response(204 if existed else 201)
        if self.server.send_put_etag:
            self.send_header("ETag", etag)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_DELETE(self):
        self._read()
        self.server.requests.append(("DELETE", self.path))
        status = 204 if self.path in self.server.store else 404
        self.server.store.pop(self.path, None)
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()


class TestPutEvents(PaibanCase):
    TWO_DAYS = (("2026-11-30", "早班", "近店"), ("2026-12-01", "晚班", "远店"))

    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"})
        p.start()
        self.addCleanup(p.stop)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeHandler)
        srv.store = {}
        srv.requests = []
        srv.send_put_etag = True
        srv.send_report_etag = True
        srv.put_status = None
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.server_close)
        self.srv = srv
        self.cal = f"http://127.0.0.1:{srv.server_address[1]}/cal/"

    def events(self, days=TWO_DAYS):
        events, _ = paiban.collect_events(sched(*days))
        return events

    def sync(self, events):
        return paiban._put_events(self.cal, events, STAMP, None, "u", "p", "排班·早班")

    def state(self):
        return paiban._load_cache(paiban.SYNC_CACHE, "calendars")["calendars"]["排班·早班"]

    def puts_so_far(self):
        return sum(1 for m, _ in self.srv.requests if m == "PUT")

    def test_first_write_then_skip(self):
        evs = self.events()
        self.assertEqual(self.sync(evs), (2, 0, 0))
        self.assertEqual(len(self.srv.store), 2)
        st = self.state()
        self.assertEqual({e["uid"] for e in evs}, set(st))
        self.assertTrue(all(v.get("etag") and v.get("body") for v in st.values()))
        n_put = self.puts_so_far()
        self.assertEqual(self.sync(evs), (0, 2, 0))     # 第二次全跳过
        self.assertEqual(self.puts_so_far(), n_put)     # 没有新的 PUT

    def test_config_change_rewrites_only_affected(self):
        evs = self.events()
        self.sync(evs)
        near_uid = uid_of("2026-11-30", "早班", "近店")
        modified = copy.deepcopy(FAKE_COMMUTE)
        modified["stores"]["近店"]["km"] = 4.5          # 15 分钟 → 20 分钟
        with mock.patch.object(paiban, "_COMMUTE", modified):
            puts, skips, dels = self.sync(evs)
        self.assertEqual((puts, skips, dels), (1, 1, 0))
        self.assertIn(("PUT", href_of(near_uid)),
                      [r for r in self.srv.requests if r[0] == "PUT"])

    def test_remote_tamper_detected(self):
        evs = self.events()
        self.sync(evs)
        near_uid = uid_of("2026-11-30", "早班", "近店")
        path = href_of(near_uid)
        body, _ = self.srv.store[path]
        self.srv.store[path] = (body + "\r\nX-NOTE: tampered", '"tampered-etag"')
        self.assertEqual(self.sync(evs), (1, 1, 0))     # 被手改的那条重写

    def test_shrink_deletes_and_state_cleaned(self):
        evs = self.events()
        self.sync(evs)
        far_uid = uid_of("2026-12-01", "晚班", "远店")
        self.assertEqual(self.sync(evs[:1]), (0, 1, 1))
        self.assertNotIn(href_of(far_uid), self.srv.store)
        self.assertNotIn(far_uid, self.state())
        self.assertEqual(self.sync(evs[:1]), (0, 1, 0))  # 再同步不重复删

    def test_foreign_events_untouched(self):
        other = ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:other@icloud\r\n"
                 "END:VEVENT\r\nEND:VCALENDAR\r\n")
        self.srv.store["/cal/other.ics"] = (other, '"other-etag"')
        evs = self.events()
        self.sync(evs)
        self.assertIn("/cal/other.ics", self.srv.store)  # 不是自己的事件不动
        self.assertEqual(self.sync(evs[:1]), (0, 1, 1))  # 删的只是自己那条
        self.assertIn("/cal/other.ics", self.srv.store)

    def test_no_report_etag_never_skips(self):
        self.srv.send_report_etag = False
        evs = self.events()
        self.assertEqual(self.sync(evs), (2, 0, 0))
        self.assertEqual(self.sync(evs), (2, 0, 0))     # ETag 未知 → 每次全写

    def test_put_without_etag_header_falls_back_to_propfind(self):
        self.srv.send_put_etag = False
        evs = self.events()
        self.assertEqual(self.sync(evs), (2, 0, 0))
        self.assertTrue(any(m == "PROPFIND" for m, _ in self.srv.requests))
        self.assertEqual(self.sync(evs), (0, 2, 0))     # PROPFIND 兜底后能跳过

    def test_lost_cache_rewrites_everything(self):
        evs = self.events()
        self.sync(evs)
        os.remove(paiban.SYNC_CACHE)
        self.assertEqual(self.sync(evs), (2, 0, 0))

    def test_put_403_keeps_earlier_state(self):
        evs = self.events()                              # 第一条 PUT 就 403
        self.srv.put_status = 403
        with self.assertRaises(SystemExit):
            self.sync(evs)
        # die 之前没有成功写入，但 finally 已把空状态落盘
        st = self.state()
        self.assertEqual(st, {})

    def test_fetch_etag_via_server(self):
        uid = uid_of("2026-11-30", "早班", "近店")
        self.srv.store[href_of(uid)] = ("BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n", '"abc"')
        url = self.cal + urllib.parse.quote(uid, safe="@") + ".ics"
        self.assertEqual(paiban._fetch_etag(url, "u", "p"), "abc")


if __name__ == "__main__":
    unittest.main()
