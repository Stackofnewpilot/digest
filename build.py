#!/usr/bin/env python3
"""Собирает утренний дайджест: RSS -> отбор -> (Claude) -> HTML в docs/."""
import difflib, html, json, os, random, re, socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).parent
DOCS = ROOT / "docs"
CFG = yaml.safe_load(Path(os.getenv("SOURCES_FILE", ROOT / "sources.yml")).read_text("utf-8"))
S = CFG["settings"]
UA = "Mozilla/5.0 (compatible; MorningDigest/1.0)"
TZ = ZoneInfo("America/Toronto")  # время Монреаля
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
          "августа", "сентября", "октября", "ноября", "декабря"]
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]

socket.setdefaulttimeout(20)


def clean(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def shorten(text: str, n: int = 300) -> str:
    if len(text) <= n:
        return text
    return text[:n].rsplit(" ", 1)[0].rstrip(".,;:") + "…"


def fetch(feed: dict, max_age: timedelta) -> list[dict]:
    """Возвращает свежие статьи одного источника. Ошибки не роняют весь скрипт."""
    try:
        d = feedparser.parse(feed["url"], agent=UA)
    except Exception as exc:
        print(f"[!] {feed['name']}: {exc}")
        return []
    if not d.entries:
        print(f"[!] {feed['name']}: лента пустая или недоступна")
        return []
    cutoff = datetime.now(timezone.utc) - max_age
    kws = [k.lower() for k in feed.get("keywords", [])]
    items = []
    for e in d.entries:
        t = e.get("published_parsed") or e.get("updated_parsed")
        if not t:
            continue
        when = datetime(*t[:6], tzinfo=timezone.utc)
        title, link = clean(e.get("title")), e.get("link")
        if when < cutoff or not title or not link:
            continue
        body = e.get("summary") or (e.get("content") or [{}])[0].get("value", "")
        text = clean(body)
        if kws and not any(k in f"{title} {text}".lower() for k in kws):
            continue
        items.append({"title": title, "url": link, "text": text, "source": feed["name"],
                      "topic": feed.get("topic", ""), "when": when})
    print(f"[ok] {feed['name']}: {len(items)}")
    return items


def is_duplicate(item: dict, chosen: list[dict]) -> bool:
    norm = re.sub(r"\W+", " ", item["title"].lower()).strip()
    for c in chosen:
        if c["url"] == item["url"]:
            return True
        other = re.sub(r"\W+", " ", c["title"].lower()).strip()
        if difflib.SequenceMatcher(None, norm, other).ratio() > 0.85:
            return True
    return False


def pick_main() -> list[dict]:
    pool = []
    for feed in CFG["feeds"]:
        items = fetch(feed, timedelta(hours=S["hours"]))
        items.sort(key=lambda i: i["when"], reverse=True)
        pool += items[: feed.get("max", S["per_source"])]
    pool.sort(key=lambda i: i["when"], reverse=True)
    chosen = []
    for it in pool:
        if len(chosen) >= S["max_total"]:
            break
        if not is_duplicate(it, chosen):
            chosen.append(it)
    return chosen


def pick_explore(state: dict, exclude: list[dict], today: str) -> list[dict]:
    seen = set(state.get("explore_seen", []))
    pool = []
    for feed in CFG["explore"]:
        pool += fetch(feed, timedelta(days=S["explore_days"]))
    pool = [i for i in pool if i["url"] not in seen and not is_duplicate(i, exclude)]
    random.Random(today).shuffle(pool)
    chosen, used = [], set()
    for it in pool:  # по одной статье с источника
        if it["source"] in used:
            continue
        chosen.append(it)
        used.add(it["source"])
        if len(chosen) >= S["explore_count"]:
            break
    state["explore_seen"] = (list(seen) + [i["url"] for i in chosen])[-300:]
    return chosen


def translate(items: list[dict]) -> None:
    """Русские заголовки и выжимки через Claude. Без ключа или при ошибке ничего не меняет."""
    if not S.get("russian") or not os.getenv("ANTHROPIC_API_KEY") or not items:
        return
    try:
        import anthropic
        client = anthropic.Anthropic()
    except Exception as exc:
        print(f"[!] Claude недоступен: {exc}")
        return
    for start in range(0, len(items), 10):
        chunk = items[start:start + 10]
        payload = [{"id": i, "title": it["title"], "text": it["text"][:700]}
                   for i, it in enumerate(chunk)]
        prompt = (
            "Ты редактор технологического дайджеста. Для каждой статьи верни русский "
            "заголовок (точный, без кликбейта) и выжимку в 2 предложения: что произошло и "
            "почему это важно. Не выдумывай фактов, которых нет во входных данных. "
            "Названия компаний и продуктов оставляй на латинице.\n"
            "Ответ: только JSON-массив вида "
            '[{"id":0,"title":"...","summary":"..."}], без пояснений и без markdown.\n\n'
            + json.dumps(payload, ensure_ascii=False)
        )
        try:
            msg = client.messages.create(model=S["model"], max_tokens=4000,
                                         messages=[{"role": "user", "content": prompt}])
            raw = re.sub(r"^```(?:json)?|```$", "", msg.content[0].text.strip()).strip()
            for row in json.loads(raw):
                it = chunk[int(row["id"])]
                it["title"], it["summary"] = row["title"], row["summary"]
        except Exception as exc:
            print(f"[!] Перевод блока {start}: {exc}")


def fmt_date(d: datetime) -> str:
    return f"{WEEKDAYS[d.weekday()].capitalize()}, {d.day} {MONTHS[d.month - 1]}"


def main() -> None:
    now = datetime.now(TZ)
    today = now.strftime("%Y-%m-%d")
    state_file = DOCS / "state.json"
    state = json.loads(state_file.read_text("utf-8")) if state_file.exists() else {}

    main_items = pick_main()
    explore_items = pick_explore(state, main_items, today)
    translate(main_items + explore_items)
    for it in main_items + explore_items:
        it.setdefault("summary", shorten(it["text"]))
        it["time"] = it["when"].astimezone(TZ).strftime("%H:%M")

    sections = []
    for key, label in CFG["topics"].items():
        rows = [i for i in main_items if i["topic"] == key]
        if rows:
            sections.append({"key": key, "label": label, "rows": rows})

    (DOCS / "archive").mkdir(parents=True, exist_ok=True)
    env = Environment(loader=FileSystemLoader(ROOT), autoescape=select_autoescape(["html"]))
    tpl = env.get_template("template.html")

    # страница сегодняшнего выпуска сохраняется в архив, затем строится список дат
    def render(root: str, archive: list[str]) -> str:
        return tpl.render(date=fmt_date(now), iso=today, sections=sections, explore=explore_items,
                          total=len(main_items) + len(explore_items), root=root, archive=archive)

    (DOCS / "archive" / f"{today}.html").write_text("", "utf-8")  # чтобы дата попала в список
    dates = sorted((p.stem for p in (DOCS / "archive").glob("*.html")), reverse=True)[:14]
    (DOCS / "index.html").write_text(render("", dates), "utf-8")
    (DOCS / "archive" / f"{today}.html").write_text(render("../", dates), "utf-8")
    keep = sorted((p.stem for p in (DOCS / "archive").glob("*.html")), reverse=True)[:30]
    for p in (DOCS / "archive").glob("*.html"):  # храним последние 30 выпусков
        if p.stem not in keep:
            p.unlink()
    state_file.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    print(f"Готово: {len(main_items)} в ленте, {len(explore_items)} в кругозоре")


if __name__ == "__main__":
    main()
