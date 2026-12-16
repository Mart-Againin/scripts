"""
smartbot_yearly_report.py — разовый отчёт по каналу за 2 года (2025–2026):
собирает данные из Telegram по месяцам и строит Excel «В среднем за месяц /
Суммарно за год» по образцу.

ЗАПУСК (из папки проекта, рядом с config.py):
    python smartbot_yearly_report.py
    python smartbot_yearly_report.py --channel smartbotpro --years 2025 2026
    python smartbot_yearly_report.py --use-main-session   # только если main.py ОСТАНОВЛЕН

По умолчанию скрипт работает с КОПИЕЙ файла сессии (smartbot_report.session),
чтобы не конфликтовать с запущенным main.py.

Что берётся откуда:
  Посты (охват, реакции, комментарии, репосты, голоса) — Telegram, все посты
      за период, альбом считается одним постом.
  Сторис (число, охват) — архив сторис канала (stories.getStoriesArchive);
      доступно администратору. Если API не отдал — колонки останутся «-»
      (можно дополнить через smartbot_manual.csv).
  Посевы и бюджет на промо — paid_placements (лист Google «Месяц Год» или
      registry/paid_placements.json). Для месяцев без данных — «-».
  Прирост подписчиков — график роста подписчиков из статистики канала Telegram
      (глубину истории определяет Telegram), поверх него — registry/
      history_db.json. Что не нашлось — через smartbot_manual.csv.

smartbot_manual.csv (необязательно) — ручные значения, ПЕРЕКРЫВАЮТ собранные:
    ym,growth,budget,seeding_reach,stories_count,stories_reach
    2025-03,40,15000,1200,,
  Пустая ячейка = не менять.

ФОРМУЛЫ (как в образце):
  Общий охват  = Охват постов + Охват сторис + Посевы
  Действия     = реакции + комментарии + репосты + голоса (реакции, репосты и
                 комментарии выводятся отдельными строками)
  ERR          = Действия / Охват постов × 100
  «Суммарно за год»     — сумма по месяцам (ERR и средний охват — от сумм)
  «В среднем за месяц»  — как СРЗНАЧ в вашей таблице: среднее по месяцам, где
                          значение есть (пустые месяцы пропускаются; реальные 0
                          учитываются). ERR и средний охват поста — среднее
                          месячных значений.
  Текущий (незакрытый) месяц в расчёт не берётся.
"""

import argparse
import asyncio
import csv
import json
import logging
import shutil
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("smartbot_report")

MANUAL_CSV = Path("smartbot_manual.csv")
CACHE_DIR = Path("smartbot_cache")

ROWS = [  # (ключ, подпись, формат)
    ("total_reach",   "Общий охват",        "int"),
    ("posts_reach",   "Охват постов",       "int"),
    ("seeding",       "Посевы",             "int"),
    ("stories_reach", "Охват сторис",       "int"),
    ("budget",        "Бюджет на промо",    "int"),
    ("growth",        "Followers прирост",  "int"),
    ("actions",       "Число действий",     "int"),
    ("reactions",     "Реакции",            "int"),
    ("forwards",      "Репосты",            "int"),
    ("comments",      "Комментарии",        "int"),
    ("err",           "ERR",                "pct"),
    ("posts_count",   "Число постов",       "int"),
    ("stories_count", "Число сторис",       "int"),
    ("avg_post",      "Средний охват поста", "dec"),
]


# ════════════════════ Агрегация (чистая логика, без Telegram) ════════════════

def months_of_year(year: int, today: date) -> list[str]:
    """Закрытые месяцы года (текущий месяц и будущие исключены)."""
    cur = (today.year, today.month)
    return [f"{year}-{m:02d}" for m in range(1, 13) if (year, m) < cur]


def aggregate_year(monthly: dict, months: list[str]) -> dict:
    """monthly[ym] = {posts_count, posts_reach, actions, stories_count,
    stories_reach, seeding, budget, growth} (None = нет данных).
    Возвращает {"avg": {...}, "sum": {...}} по ключам ROWS."""
    def vals(key, ms):
        return [monthly[m][key] for m in ms
                if monthly.get(m) and monthly[m].get(key) is not None]

    s, a = {}, {}
    for key in ("posts_reach", "seeding", "stories_reach", "budget",
                "actions", "reactions", "forwards", "comments",
                "posts_count", "stories_count"):
        v = vals(key, months)
        s[key] = sum(v) if v else None
        a[key] = (sum(v) / len(v)) if v else None   # как СРЗНАЧ: пустые месяцы пропускаются
    g = vals("growth", months)
    s["growth"] = sum(g) if g else None
    a["growth"] = (sum(g) / len(g)) if g else None

    # Общий охват по месяцам = посты + сторис + посевы (что есть); среднее — как СРЗНАЧ по месяцам с данными
    tots = []
    for m in months:
        d = monthly.get(m) or {}
        t = sum(d.get(k) or 0 for k in ("posts_reach", "stories_reach", "seeding"))
        if t:
            tots.append(t)
    s["total_reach"] = sum(tots) if tots else None
    a["total_reach"] = (sum(tots) / len(tots)) if tots else None

    # ERR / средний охват поста
    s["err"] = (s["actions"] / s["posts_reach"] * 100) if s["actions"] and s["posts_reach"] else None
    s["avg_post"] = (s["posts_reach"] / s["posts_count"]) if s["posts_reach"] and s["posts_count"] else None
    errs, avgs = [], []
    for m in months:
        d = monthly.get(m) or {}
        if d.get("posts_reach") and d.get("actions") is not None:
            errs.append(d["actions"] / d["posts_reach"] * 100)
        if d.get("posts_reach") and d.get("posts_count"):
            avgs.append(d["posts_reach"] / d["posts_count"])
    a["err"] = sum(errs) / len(errs) if errs else None
    a["avg_post"] = sum(avgs) / len(avgs) if avgs else None
    return {"avg": a, "sum": s}


def build_excel(path: Path, channel_title: str, years: list[int], results: dict, monthly: dict):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    wb = Workbook()
    ws = wb.active
    ws.title = "Итоги по годам"
    green = PatternFill("solid", fgColor="D9EAD3")
    thin = Side(style="thin", color="BBBBBB")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    ncols = 1 + 2 * len(years)

    ws.cell(1, 1, channel_title).font = Font(bold=True, size=12)
    for c in range(1, ncols + 1):
        ws.cell(1, c).fill = green
        ws.cell(1, c).border = border
    for i, y in enumerate(years):
        c = 2 + i * 2
        ws.cell(1, c, str(y)).font = Font(bold=True)
        ws.merge_cells(start_row=1, start_column=c, end_row=1, end_column=c + 1)
        ws.cell(1, c).alignment = Alignment(horizontal="center")
        ws.cell(2, c, "В среднем за месяц")
        ws.cell(2, c + 1, "Суммарно за год")
    for c in range(1, ncols + 1):
        ws.cell(2, c).font = Font(bold=True)
        ws.cell(2, c).alignment = Alignment(horizontal="center", wrap_text=True)
        ws.cell(2, c).border = border

    def put(cell, v, fmt):
        if v is None:
            cell.value = "-"
            cell.alignment = Alignment(horizontal="right")
            return
        if fmt == "pct":
            cell.value, cell.number_format = v / 100, "0.00%"
        elif fmt == "dec":
            cell.value, cell.number_format = round(v, 1), "# ##0.0"
        else:
            cell.value, cell.number_format = round(v), "# ##0"

    for r, (key, label, fmt) in enumerate(ROWS, start=3):
        ws.cell(r, 1, label).border = border
        for i, y in enumerate(years):
            put(ws.cell(r, 2 + i * 2), results[y]["avg"].get(key), fmt)
            put(ws.cell(r, 3 + i * 2), results[y]["sum"].get(key), fmt)
            ws.cell(r, 2 + i * 2).border = border
            ws.cell(r, 3 + i * 2).border = border
    ws.column_dimensions["A"].width = 22
    from openpyxl.utils import get_column_letter
    for c in range(2, ncols + 1):
        ws.column_dimensions[get_column_letter(c)].width = 18
    ws.freeze_panes = "B3"

    # Лист с помесячной раскладкой — чтобы любую цифру можно было проверить
    wm = wb.create_sheet("По месяцам")
    wm.append(["Месяц"] + [lbl for _, lbl, _ in ROWS])
    for ym in sorted(monthly):
        d = monthly[ym]
        tot = sum(x for x in (d.get("posts_reach"), d.get("stories_reach"), d.get("seeding")) if x) or None
        err = (d["actions"] / d["posts_reach"] * 100) if d.get("posts_reach") and d.get("actions") is not None else None
        avg = (d["posts_reach"] / d["posts_count"]) if d.get("posts_reach") and d.get("posts_count") else None
        row = {"total_reach": tot, "posts_reach": d.get("posts_reach"), "seeding": d.get("seeding"),
               "stories_reach": d.get("stories_reach"), "budget": d.get("budget"), "growth": d.get("growth"),
               "actions": d.get("actions"), "reactions": d.get("reactions"),
               "forwards": d.get("forwards"), "comments": d.get("comments"), "err": err, "posts_count": d.get("posts_count"),
               "stories_count": d.get("stories_count"), "avg_post": avg}
        wm.append([ym] + [("-" if row[k] is None else (round(row[k], 2) if k in ("err", "avg_post") else row[k]))
                          for k, _, _ in ROWS])
    for cell in wm[1]:
        cell.font = Font(bold=True)
    wm.column_dimensions["A"].width = 10
    wb.save(path)


# ════════════════════ Сбор из Telegram ═══════════════════════════════════════

def _local(dt, tz):
    return dt.replace(tzinfo=timezone.utc).astimezone(tz) if dt.tzinfo is None else dt.astimezone(tz)


async def collect_posts(client, entity, since: datetime, tz) -> dict:
    """{ym: {posts_count, posts_reach, actions}} — альбом = один пост."""
    from telegram_utils import extract_post_stats
    albums = {}
    singles = []
    n = 0
    async for msg in client.iter_messages(entity, offset_date=since, reverse=True, limit=None):
        n += 1
        if n % 200 == 0:
            log.info(f"  прочитано сообщений: {n}")
        if getattr(msg, "service", False) or not msg.id:
            continue
        st = extract_post_stats(msg)
        gid = getattr(msg, "grouped_id", None)
        if gid:
            cur = albums.get(gid)
            if cur is None:
                albums[gid] = {"date": msg.date, **st}
            else:   # просмотры у альбома общие → берём максимум; остальное суммируем
                cur["views"] = max(cur["views"], st["views"])
                for k in ("reactions", "comments", "forwards", "votes", "actions"):
                    cur[k] += st[k]
        else:
            singles.append({"date": msg.date, **st})
    out = defaultdict(lambda: {"posts_count": 0, "posts_reach": 0, "actions": 0,
                               "reactions": 0, "forwards": 0, "comments": 0})
    for p in singles + list(albums.values()):
        ym = _local(p["date"], tz).strftime("%Y-%m")
        out[ym]["posts_count"] += 1
        out[ym]["posts_reach"] += p["views"]
        out[ym]["actions"] += p["actions"]
        out[ym]["reactions"] += p["reactions"]
        out[ym]["forwards"] += p["forwards"]
        out[ym]["comments"] += p["comments"]
    return dict(out)


async def collect_stories(client, entity, since: datetime, tz) -> dict | None:
    """{ym: {stories_count, stories_reach}} из архива сторис канала."""
    try:
        from telethon.tl.functions.stories import GetStoriesArchiveRequest
    except Exception as e:
        log.warning(f"Сторис: API недоступно в этой версии Telethon ({e})")
        return None
    out = defaultdict(lambda: {"stories_count": 0, "stories_reach": 0})
    offset = 0
    try:
        while True:
            res = await client(GetStoriesArchiveRequest(peer=entity, offset_id=offset, limit=100))
            items = list(res.stories)
            if not items:
                break
            for st in items:
                d = _local(st.date, tz)
                if d < since.astimezone(tz):
                    continue
                views = getattr(getattr(st, "views", None), "views_count", 0) or 0
                ym = d.strftime("%Y-%m")
                out[ym]["stories_count"] += 1
                out[ym]["stories_reach"] += views
            offset = items[-1].id
            if len(items) < 100:
                break
    except Exception as e:
        log.warning(f"Сторис: не удалось прочитать архив: {e}")
        return None
    return dict(out)


async def collect_growth_graph(client, entity, tz) -> dict:
    """Прирост подписчиков по месяцам из статистики канала Telegram
    (график «Подписчики», stats.getBroadcastStats). Нужны права админа.
    Возвращает {ym: прирост за месяц}; пусто, если график недоступен.
    Прирост месяца = подписчиков на конец месяца − на конец предыдущего,
    поэтому самый ранний месяц графика посчитать нельзя."""
    try:
        from telethon.tl.functions.stats import GetBroadcastStatsRequest, LoadAsyncGraphRequest
        from telethon.tl.types import StatsGraphAsync, StatsGraphError
        try:
            st = await client(GetBroadcastStatsRequest(channel=entity))
        except Exception as e:
            dc = getattr(e, "new_dc", None)
            if not dc:
                raise
            sender = await client._borrow_exported_sender(dc)
            try:
                st = await sender.send(GetBroadcastStatsRequest(channel=entity))
            finally:
                await client._return_exported_sender(sender)
        g = st.growth_graph   # абсолютное число подписчиков (followers_graph — относительный)
        if isinstance(g, StatsGraphAsync):
            g = await client(LoadAsyncGraphRequest(token=g.token))
        if isinstance(g, StatsGraphError):
            raise RuntimeError(g.error)
        return growth_from_graph_json(g.json.data, tz)
    except Exception as e:
        log.warning(f"График подписчиков из статистики Telegram недоступен: {e}")
        return {}


def growth_from_graph_json(raw: str, tz) -> dict:
    data = json.loads(raw)
    cols = {c[0]: c[1:] for c in data["columns"]}
    xs, ys = cols["x"], cols["y0"]
    last = {}   # последняя точка каждого месяца
    for x, y in sorted(zip(xs, ys)):
        ym = datetime.fromtimestamp(x / 1000, tz).strftime("%Y-%m")
        last[ym] = y
    out, prev = {}, None
    for ym in sorted(last):
        if prev is not None:
            out[ym] = last[ym] - last[prev]
        prev = ym
    return out


def collect_paid(channel_key: str, ym: str) -> dict:
    """Посевы (охват) и бюджет из paid_placements за месяц; None если данных нет."""
    from calendar import monthrange
    from paid_placements import get_paid_placements
    y, m = int(ym[:4]), int(ym[5:7])
    try:
        pl = get_paid_placements(channel_key, date(y, m, 1), date(y, m, monthrange(y, m)[1]))
    except Exception as e:
        log.warning(f"Посевы {ym}: {e}")
        return {"seeding": None, "budget": None}
    if not pl:
        return {"seeding": None, "budget": None}
    return {"seeding": sum(p.get("reach") or 0 for p in pl) or None,
            "budget": sum(p.get("budget") or 0 for p in pl) or None}


def load_growth_from_history(channel_key: str) -> dict:
    try:
        from history_db import load_db
        db = load_db()
        return {ym: ch[channel_key]["growth"] for ym, ch in db.items()
                if channel_key in ch and ch[channel_key].get("growth") is not None}
    except Exception as e:
        log.warning(f"history_db: {e}")
        return {}


def apply_manual(monthly: dict):
    if not MANUAL_CSV.exists():
        return
    with MANUAL_CSV.open(encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            ym = (row.get("ym") or "").strip()
            if not ym:
                continue
            d = monthly.setdefault(ym, {})
            for k in ("growth", "budget", "seeding_reach", "stories_count", "stories_reach"):
                v = (row.get(k) or "").strip().replace(" ", "")
                if v:
                    d["seeding" if k == "seeding_reach" else k] = float(v.replace(",", "."))


async def main_async(args):
    from config import API_ID, API_HASH, SESSION_NAME, TZ
    from telethon import TelegramClient

    session = SESSION_NAME
    if not args.use_main_session:
        src = Path(f"{SESSION_NAME}.session")
        if not src.exists():
            raise SystemExit(f"Не найден файл сессии {src}. Запускайте из папки проекта.")
        shutil.copy(src, "smartbot_report.session")
        session = "smartbot_report"
    client = TelegramClient(session, API_ID, API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("Сессия не авторизована — сначала войдите через main.py.")

    username = args.channel.lstrip("@")
    channel_key = "@" + username
    entity = await client.get_entity(username)
    title = getattr(entity, "title", username)
    years = sorted(args.years)
    since = datetime(years[0], 1, 1, tzinfo=timezone.utc)
    log.info(f"Канал: {title} (@{username}); период {years[0]}–{years[-1]}")

    posts = await collect_posts(client, entity, since, TZ)
    stories = await collect_stories(client, entity, since, TZ)
    graph_growth = await collect_growth_graph(client, entity, TZ)
    await client.disconnect()

    CACHE_DIR.mkdir(exist_ok=True)
    (CACHE_DIR / f"{username}_posts.json").write_text(
        json.dumps({"posts": posts, "stories": stories}, ensure_ascii=False, indent=1), encoding="utf-8")

    growth_tg = graph_growth
    growth = {**growth_tg, **load_growth_from_history(channel_key)}   # history_db важнее графика
    log.info(f"Прирост подписчиков: из графика Telegram — {len(growth_tg)} мес., всего с history_db — {len(growth)}")
    today = datetime.now(TZ).date()
    monthly = {}
    for y in years:
        for ym in months_of_year(y, today):
            p = posts.get(ym, {})
            s = (stories or {}).get(ym, {}) if stories is not None else {}
            paid = collect_paid(channel_key, ym)
            monthly[ym] = {
                "posts_count": p.get("posts_count") or None,
                "posts_reach": p.get("posts_reach") or None,
                "actions": p.get("actions") if p else None,
                "reactions": p.get("reactions") if p else None,
                "forwards": p.get("forwards") if p else None,
                "comments": p.get("comments") if p else None,
                "stories_count": s.get("stories_count") or None,
                "stories_reach": s.get("stories_reach") or None,
                "seeding": paid["seeding"], "budget": paid["budget"],
                "growth": growth.get(ym),
            }
    apply_manual(monthly)

    results = {y: aggregate_year(monthly, months_of_year(y, today)) for y in years}
    out = Path(args.out or f"{username}_отчёт_{years[0]}-{years[-1]}.xlsx")
    build_excel(out, f"{title} (t.me/{username})", years, results, monthly)
    log.info(f"Готово: {out}")
    for ym in sorted(monthly):
        if stories is None or monthly[ym].get("growth") is None:
            pass
    missing = [ym for ym, d in monthly.items() if d.get("growth") is None]
    if missing:
        log.warning(f"Нет прироста подписчиков за {len(missing)} мес. (первый: {missing[0]}) — "
                    f"добавьте в smartbot_manual.csv, иначе в отчёте будет «-» / неполная сумма")
    if stories is None:
        log.warning("Сторис не получены из Telegram — колонки сторис пустые (см. smartbot_manual.csv)")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default="smartbotpro")
    ap.add_argument("--years", type=int, nargs="+", default=[2025, 2026])
    ap.add_argument("--out")
    ap.add_argument("--use-main-session", action="store_true",
                    help="использовать боевую сессию (main.py должен быть остановлен)")
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
