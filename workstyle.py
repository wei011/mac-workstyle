#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mac-workstyle —— 你的 MacBook 打工白皮书

它不问你几点下班，它只读你电脑自己记下来的开合盖流水。
数据源：macOS 自带的 `pmset -g log`（不需要任何权限，不联网，不上传）。

用法：
    python3 workstyle.py --scan                 # 扫描本机真实记录
    python3 workstyle.py --demo                 # 用内置样本跑一遍（换台电脑也能看效果）
    python3 workstyle.py --scan --json          # 输出 JSON，给别的程序吃
    python3 workstyle.py --scan --ai            # 加一层大模型解读（需 ANTHROPIC_API_KEY）

纯标准库。MIT License。
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta

# ---------------------------------------------------------------- 常量与口径

# 《劳动法》第三十六条：日工作时间不超过 8 小时，平均每周不超过 44 小时。
# 《劳动法》第四十一条：每月延长工作时间不得超过 36 小时。
LEGAL_DAILY_HOURS = 8.0
LEGAL_WEEKLY_HOURS = 44.0
LEGAL_MONTHLY_OT_CAP = 36.0

# 「下班之后」的口径：19:00 之后到次日 09:00 之前，以及整个周末。
OFF_HOURS_START = 19
OFF_HOURS_END = 9
DEEP_NIGHT_START = 22          # 深夜工作起点
DEEP_NIGHT_END = 5             # 凌晨工作终点（次日）

# 「一天」从凌晨 5 点算起。凌晨 1 点还在敲键盘，那是前一天的班。
DAY_BOUNDARY_HOUR = 5

# 两段活动之间小于这个间隔，算同一段工作，不算"下班了又回来"。
SESSION_MERGE_GAP_MIN = 20

# 一段"在用"最长认到这么久。超过它多半是日志缺了收尾事件，
# 而不是真有人连着坐了一天一夜。
MAX_SESSION_HOURS = 14

# 这些唤醒关键词代表"人真的碰了这台电脑"。
USER_WAKE_HINTS = ("UserActivity", "HID Activity", "lid", "keyboard", "multi-touch", "trackpad")

TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) [+-]\d{4}\s+(\S+)\s+(.*)$")


# ---------------------------------------------------------------- 读日志

def read_pmset_log():
    """跑 pmset -g log，拿回原始文本。失败就抛异常，让上层决定怎么办。"""
    out = subprocess.run(
        ["pmset", "-g", "log"],
        capture_output=True, text=True, timeout=120,
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "pmset 执行失败")
    return out.stdout


def parse_events(raw):
    """把 pmset 的流水拆成 (时间, 类型) 事件列表。

    类型只有两种：'on'  = 人把电脑叫醒了
                  'off' = 人把电脑合上了 / 让它睡了
    系统自己的维护性唤醒（DarkWake）和维护性休眠全部丢掉——
    那是电脑在自己干活，不是你在干活。
    """
    events = []
    for line in raw.splitlines():
        m = TS_RE.match(line)
        if not m:
            continue
        date_s, time_s, kind, body = m.groups()
        try:
            ts = datetime.strptime(f"{date_s} {time_s}", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue

        if kind == "Wake":
            # DarkWake 是另一个 kind，这里天然被排除了
            if any(h.lower() in body.lower() for h in USER_WAKE_HINTS):
                events.append((ts, "on"))
        elif kind == "Sleep":
            # 所有休眠都当断点，包括系统的维护性休眠。
            # 维护休眠会在几十秒后被 DarkWake 打断、然后又睡回去，
            # 看着很碎；但 build_sessions 里 20 分钟内的缝会自动缝上，
            # 所以人只是去接了杯水不会被误判成下班，
            # 而人真的走了、机器一路维护性休眠下去，就能被正确切断。
            events.append((ts, "off"))

    events.sort(key=lambda e: e[0])
    return events


def build_sessions(events):
    """把事件序列压成一段段"在用"的时间。

    规则：遇到 on 开一段，遇到 off 收一段；连续的 on 只认第一个，
    连续的 off 只认第一个。相邻两段间隔小于 SESSION_MERGE_GAP_MIN 分钟就并起来——
    去个洗手间不算下班。
    """
    sessions = []
    start = None
    for ts, kind in events:
        if kind == "on":
            if start is None:
                start = ts
            elif (ts - start) > timedelta(hours=MAX_SESSION_HOURS):
                # 上一段一直没等到收尾事件，日志大概率缺了一块，
                # 就地截断，别让它把一整天糊成一段。
                sessions.append((start, start + timedelta(hours=MAX_SESSION_HOURS)))
                start = ts
        else:
            if start is not None and ts > start:
                end = min(ts, start + timedelta(hours=MAX_SESSION_HOURS))
                sessions.append((start, end))
                start = None

    merged = []
    for s, e in sessions:
        if merged and (s - merged[-1][1]) <= timedelta(minutes=SESSION_MERGE_GAP_MIN):
            merged[-1] = (merged[-1][0], e)
        else:
            merged.append((s, e))
    return merged


# ---------------------------------------------------------------- 统计

def _hour_overlap(seg_start, seg_end, predicate):
    """一段时间里，满足 predicate(小时那一刻的 datetime) 的部分有多少小时。

    按分钟切，够精确也够快，不用做闭区间的边界体操。
    """
    total = 0.0
    cur = seg_start.replace(second=0, microsecond=0)
    while cur < seg_end:
        nxt = cur + timedelta(minutes=1)
        if predicate(cur):
            total += 1 / 60
        cur = nxt
    return total


def _is_off_hours(t):
    """这一刻算不算"下班时间"。"""
    if t.weekday() >= 5:          # 周六周日整天都算
        return True
    return t.hour >= OFF_HOURS_START or t.hour < OFF_HOURS_END


def _is_deep_night(t):
    return t.hour >= DEEP_NIGHT_START or t.hour < DEEP_NIGHT_END


def _workday_of(t):
    """凌晨 2 点还在干活，算的是前一天的班，不是新的一天。

    所以「一天」的分界不放在 00:00，而放在 DAY_BOUNDARY_HOUR（凌晨 5 点）。
    """
    return (t - timedelta(hours=DAY_BOUNDARY_HOUR)).date()


def _fmt_clock(t):
    """把时刻按「所属工作日」表示。凌晨 1 点显示成 25:00，一眼看出是熬了夜。"""
    d = _workday_of(t)
    mins = int((t - datetime.combine(d, datetime.min.time())).total_seconds() // 60)
    return f"{mins // 60:02d}:{mins % 60:02d}"


def analyze(sessions):
    """把一堆时间段变成一份可以拿去吵架的报告。"""
    if not sessions:
        return None

    per_day = defaultdict(list)
    for s, e in sessions:
        # 按 05:00 边界切，而不是按零点切
        cur = s
        while _workday_of(cur) < _workday_of(e):
            bound = datetime.combine(
                _workday_of(cur) + timedelta(days=1), datetime.min.time()
            ) + timedelta(hours=DAY_BOUNDARY_HOUR)
            per_day[_workday_of(cur)].append((cur, bound))
            cur = bound
        if cur < e:
            per_day[_workday_of(cur)].append((cur, e))

    days = sorted(per_day)
    span_days = (days[-1] - days[0]).days + 1

    day_rows = []
    for d in days:
        segs = sorted(per_day[d])
        active = sum((e - s).total_seconds() for s, e in segs) / 3600
        first, last = segs[0][0], segs[-1][1]
        # 这一天的第一段正好卡在 05:00 边界上，说明它只是前一晚那段的尾巴，
        # 不是这天真的"开盖"。这种日子不参与开盖/合盖时刻的平均。
        partial = (first.hour == DAY_BOUNDARY_HOUR and first.minute == 0 and first.second == 0)
        span = (last - first).total_seconds() / 3600
        off = sum(_hour_overlap(s, e, _is_off_hours) for s, e in segs)
        night = sum(_hour_overlap(s, e, _is_deep_night) for s, e in segs)
        day_rows.append({
            "date": d.isoformat(),
            "weekday": d.weekday(),
            "is_weekend": d.weekday() >= 5,
            "first_open": _fmt_clock(first),
            "last_close": _fmt_clock(last),
            "active_hours": round(active, 2),
            "span_hours": round(span, 2),
            "off_hours": round(off, 2),
            "night_hours": round(night, 2),
            "sessions": len(segs),
            "partial": partial,
        })

    workdays = [r for r in day_rows if not r["is_weekend"]]
    weekends = [r for r in day_rows if r["is_weekend"]]

    total_active = sum(r["active_hours"] for r in day_rows)
    total_off = sum(r["off_hours"] for r in day_rows)
    total_night = sum(r["night_hours"] for r in day_rows)

    weeks = max(span_days / 7, 1 / 7)
    weekly_active = total_active / weeks
    # 超出法定周 44 小时的部分，折算成"每月加班时长"
    monthly_ot = max(0.0, (weekly_active - LEGAL_WEEKLY_HOURS)) * (30 / 7)

    def _avg(rows, key):
        return round(sum(r[key] for r in rows) / len(rows), 2) if rows else 0.0

    def _avg_clock(rows, key):
        rows = [r for r in rows if not r["partial"]]
        if not rows:
            return "--:--"
        mins = []
        for r in rows:
            h, m = map(int, r[key].split(":"))
            mins.append(h * 60 + m)
        avg = sum(mins) / len(mins)
        return f"{int(avg // 60):02d}:{int(avg % 60):02d}"

    night_days = [r for r in day_rows if r["night_hours"] > 0.25]
    weekend_worked = [r for r in weekends if r["active_hours"] > 0.5]

    # 周末总数要按日历数，不能按"有记录的天"数——
    # 真正休息掉的周末在日志里根本不存在，拿它当分母会让每个人都是 100%。
    weekend_total = sum(
        1 for i in range(span_days)
        if (days[0] + timedelta(days=i)).weekday() >= 5
    )

    return {
        "range": {"from": days[0].isoformat(), "to": days[-1].isoformat(), "days_covered": len(days),
                  "days_span": span_days},
        "days": day_rows,
        "totals": {
            "active_hours": round(total_active, 2),
            "off_hours": round(total_off, 2),
            "night_hours": round(total_night, 2),
            "off_hours_share": round(total_off / total_active, 4) if total_active else 0.0,
        },
        "workday": {
            "count": len(workdays),
            "avg_first_open": _avg_clock(workdays, "first_open"),
            "avg_last_close": _avg_clock(workdays, "last_close"),
            "avg_active_hours": _avg(workdays, "active_hours"),
            "avg_span_hours": _avg(workdays, "span_hours"),
        },
        "weekend": {
            "count": weekend_total,
            "worked_days": len(weekend_worked),
            "worked_rate": round(len(weekend_worked) / weekend_total, 3) if weekend_total else 0.0,
            "avg_active_hours": _avg(weekend_worked, "active_hours"),
        },
        "night": {
            "days": len(night_days),
            "rate": round(len(night_days) / len(day_rows), 3),
            "total_hours": round(total_night, 2),
        },
        "legal": {
            "weekly_active_hours": round(weekly_active, 2),
            "legal_weekly_cap": LEGAL_WEEKLY_HOURS,
            "over_weekly": round(max(0.0, weekly_active - LEGAL_WEEKLY_HOURS), 2),
            "monthly_overtime_est": round(monthly_ot, 2),
            "monthly_ot_cap": LEGAL_MONTHLY_OT_CAP,
            "cap_multiple": round(monthly_ot / LEGAL_MONTHLY_OT_CAP, 2) if monthly_ot else 0.0,
        },
    }


# ---------------------------------------------------------------- 输出

BLOCKS = " ▁▂▃▄▅▆▇█"


def sparkline(values, width=None):
    if not values:
        return ""
    hi = max(values) or 1
    return "".join(BLOCKS[min(8, int(v / hi * 8))] for v in values)


def clock_bar(report):
    """一天 24 小时里，你的电脑分别有多少天是醒着的——一条 24 格的热力条。"""
    hits = [0] * 24
    for r in report["days"]:
        if r["partial"]:
            continue
        h1 = int(r["first_open"].split(":")[0])
        h2 = int(r["last_close"].split(":")[0])
        for h in range(h1, h2 + 1):
            hits[h % 24] += 1
    return sparkline(hits)


def render(report):
    L = []
    rg, tot, wd, we, ni, lg = (report["range"], report["totals"], report["workday"],
                               report["weekend"], report["night"], report["legal"])
    L.append("=" * 58)
    L.append("  你的 MacBook 打工白皮书")
    L.append(f"  统计区间 {rg['from']} → {rg['to']}（有记录 {rg['days_covered']} 天）")
    L.append("=" * 58)
    if rg["days_covered"] < 7:
        L.append("⚠️  只解析到 %d 天的记录。pmset 的日志通常只留最近一两周，"
                 "而且一直插着电、从不合盖的机器天生事件就少。" % rg["days_covered"])
        L.append("   样本太小的时候，下面的平均值别太当真——先看结构，别看绝对值。")
        L.append("")
    L.append("【它记得你几点开始，也记得你几点才舍得合上】")
    L.append(f"  工作日平均首次开盖   {wd['avg_first_open']}")
    L.append(f"  工作日平均末次合盖   {wd['avg_last_close']}")
    L.append(f"  工作日平均在用时长   {wd['avg_active_hours']} 小时")
    L.append(f"  工作日平均首末跨度   {wd['avg_span_hours']} 小时"
             f"（比在用时长多 {round(wd['avg_span_hours'] - wd['avg_active_hours'], 2)} 小时）")
    L.append("")
    L.append("【24 小时热力：你的电脑在一天里哪几个钟头是醒的】")
    L.append("  " + clock_bar(report))
    L.append("  0h        6h        12h        18h       23h")
    L.append("")
    L.append("【下班之后】口径：工作日 19:00–次日 09:00，以及整个周末")
    L.append(f"  下班后仍在用   {tot['off_hours']} 小时，占全部在用时长的 {tot['off_hours_share']:.1%}")
    L.append(f"  深夜（22:00–05:00）有活动的日子  {ni['days']} 天，占 {ni['rate']:.1%}，共 {ni['total_hours']} 小时")
    if we["count"]:
        L.append(f"  周末 {we['count']} 天里，有 {we['worked_days']} 天开了机（{we['worked_rate']:.0%}），"
                 f"平均每个这样的周末日用 {we['avg_active_hours']} 小时")
    L.append("")
    L.append("【对一下法条】《劳动法》36 条：周均不超 44 小时；41 条：月加班不超 36 小时")
    L.append(f"  你的周均在用时长   {lg['weekly_active_hours']} 小时")
    if lg["over_weekly"] > 0:
        L.append(f"  超出法定周上限     {lg['over_weekly']} 小时")
        L.append(f"  折算月加班         {lg['monthly_overtime_est']} 小时 "
                 f"= 法定上限的 {lg['cap_multiple']} 倍")
    else:
        L.append("  没有超出法定周上限。这一条恭喜你，是真的。")
    L.append("")
    L.append("【最近 14 天在用时长】")
    tail = report["days"][-14:]
    L.append("  " + sparkline([r["active_hours"] for r in tail]))
    L.append("  " + " ".join(r["date"][5:] for r in tail[:1] + tail[-1:]).replace(" ", "  →  "))
    L.append("")
    L.append("【一句话】")
    L.append("  " + verdict(report))
    L.append("")
    L.append("-" * 58)
    L.append("口径说明：统计的是「电脑醒着」的时间，不等于「你在工作」——")
    L.append("看剧、打游戏、给孩子放动画片都会被算进去。它只负责记，不负责替你解释。")
    L.append("反过来也一样：开会、出差、纸上写代码，它一秒都不会记。")
    L.append("所有数据只在你自己电脑上算完，不上传、不联网。")
    return "\n".join(L)


def verdict(report):
    lg, ni, tot = report["legal"], report["night"], report["totals"]
    if lg["cap_multiple"] >= 2:
        return (f"按这台电脑的记录，你一个月的额外时长是法定加班上限的 {lg['cap_multiple']} 倍。"
                f"这不是勤奋，这是超载。")
    if lg["cap_multiple"] > 0:
        return (f"你已经踩过法定周 44 小时的线，折算下来一个月多干 "
                f"{lg['monthly_overtime_est']} 小时。")
    if tot["off_hours_share"] > 0.3:
        return (f"总时长不算长，但有 {tot['off_hours_share']:.0%} 落在下班之后——"
                f"问题不是你干了多久，是你什么时候都在干。")
    if ni["rate"] > 0.3:
        return f"有 {ni['rate']:.0%} 的日子你在深夜还开着电脑。时长健康，作息不健康。"
    return "记录看起来还行。这台电脑没什么可以拿去举报的。"


# ---------------------------------------------------------------- AI 解读层（可选）

AI_PROMPT = """你在读一份从 macOS 电源日志里算出来的作息报告。请用中文写 4 段话：
1) 这个人的作息画像（用报告里的具体数字，别编）
2) 最值得警惕的一条信号，说清为什么
3) 一条今晚就能做、具体到几点的改变建议
4) 一句不鸡汤、不说教的收尾

不要用"首先/其次"，不要写成体检报告，像一个看得懂数据的朋友在说话。
报告数据（JSON）：
"""


def ai_reading(report):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return "（未设置 ANTHROPIC_API_KEY，跳过大模型解读。上面的报告本身不依赖任何模型。）"
    import urllib.request
    body = json.dumps({
        "model": os.environ.get("WORKSTYLE_MODEL", "claude-sonnet-4-6"),
        "max_tokens": 1200,
        "messages": [{"role": "user", "content": AI_PROMPT + json.dumps(
            {k: v for k, v in report.items() if k != "days"}, ensure_ascii=False)}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body,
        headers={"content-type": "application/json", "x-api-key": key,
                 "anthropic-version": "2023-06-01"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.load(r)
        return "".join(b.get("text", "") for b in data.get("content", []))
    except Exception as exc:
        return f"（大模型解读失败：{exc}。不影响上面的报告。）"


# ---------------------------------------------------------------- demo 数据

def demo_events():
    """造一份典型互联网打工人的 30 天流水，方便没数据的人先看效果。

    刻意做成"看起来不算太惨"：10 点多到公司，晚上 9 点前后合盖，
    周末只开两天——很多人自认为的正常，算出来是什么样。
    """
    import random
    rnd = random.Random(20260831)
    base = datetime(2026, 8, 1, 0, 0, 0)
    ev = []
    for i in range(30):
        d = base + timedelta(days=i)
        weekend = d.weekday() >= 5
        if weekend and rnd.random() > 0.55:
            continue                              # 一半多的周末是真休息
        open_h = rnd.gauss(10.3 if not weekend else 13.0, 0.7)
        close_h = rnd.gauss(21.6 if not weekend else 17.5, 1.4)
        t = d + timedelta(hours=max(7.0, open_h))
        end = d + timedelta(hours=min(26.5, max(open_h + 2, close_h)))
        # 白天中间掰成 2–4 段，中间是吃饭和开会
        cuts = sorted(rnd.uniform(0, 1) for _ in range(rnd.randint(1, 3)))
        prev = t
        for c in cuts:
            mid = t + (end - t) * c
            ev.append((prev, "on"))
            ev.append((mid, "off"))
            prev = mid + timedelta(minutes=rnd.randint(25, 80))
        ev.append((prev, "on"))
        ev.append((end, "off"))
        # 睡前再摸一次电脑——很多人的加班就藏在这 40 分钟里
        if rnd.random() < 0.45:
            n1 = d + timedelta(hours=rnd.uniform(23.2, 25.4))
            ev.append((n1, "on"))
            ev.append((n1 + timedelta(minutes=rnd.randint(20, 75)), "off"))
    ev.sort()
    return ev


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(
        description="mac-workstyle：用 macOS 自己的电源日志，算一份你的打工白皮书")
    ap.add_argument("--scan", action="store_true", help="扫描本机 pmset 日志（默认行为）")
    ap.add_argument("--demo", action="store_true", help="用内置样本数据跑一遍")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--ai", action="store_true", help="附加一段大模型解读（需 ANTHROPIC_API_KEY）")
    ap.add_argument("--log-file", help="读一个已经导出的 pmset 日志文本，而不是现场跑 pmset")
    args = ap.parse_args()

    if args.demo:
        events = demo_events()
    elif args.log_file:
        with open(args.log_file, encoding="utf-8", errors="ignore") as f:
            events = parse_events(f.read())
    else:
        if sys.platform != "darwin":
            print("这台机器不是 macOS，没有 pmset。用 --demo 看效果，"
                  "或者用 --log-file 读一份导出的日志。", file=sys.stderr)
            return 2
        try:
            events = parse_events(read_pmset_log())
        except Exception as exc:
            print(f"读 pmset 日志失败：{exc}", file=sys.stderr)
            return 2

    sessions = build_sessions(events)
    report = analyze(sessions)

    if report is None:
        print("没解析出可用的开合盖记录。\n"
              "pmset 的日志通常只留最近一两周，而且台式机 / 一直插电不休眠的机器天生就没有这些事件。\n"
              "先用 `python3 workstyle.py --demo` 看看它长什么样。", file=sys.stderr)
        return 1

    if args.json:
        if args.ai:
            report["ai_reading"] = ai_reading(report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print(render(report))
    if args.ai:
        print("\n" + "=" * 58)
        print("  大模型怎么看这份记录")
        print("=" * 58)
        print(ai_reading(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
