"""Generate a private snapshot and a standalone Morning Brief."""
import argparse
from contextlib import suppress
from datetime import date, datetime, time, timedelta
from email.utils import parseaddr
from html import escape
import json
import os
from pathlib import Path
import re
from string import Template
import tempfile
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import adapters

ROOT = Path(__file__).resolve().parent
TITLES = {"calendar": "Calendar", "mail": "Email", "queue": "Decisions",
          "holds": "Active holds", "mcat": "MCAT"}
CATEGORIES = {"application": "Application", "outreach": "Outreach approval", "deadline": "Deadline"}
PRIORITIES = {"interviews": 0, "nyc-job": 1, "mcat": 2}


def instant(text):
    value = datetime.fromisoformat(text)
    if value.utcoffset() is None:
        raise ValueError("Expected explicit UTC offset")
    return value


def safe_text(value):
    if not isinstance(value, str):
        raise ValueError("Expected text")
    return value.strip()


def reply_candidates(items, account):
    threads = {}
    for item in items:
        if item.get("draft"):
            continue
        sent = instant(item["at"])
        direction = item["direction"]
        if direction not in {"in", "out"}:
            raise ValueError("Unknown mail direction")
        threads.setdefault(safe_text(item["thread_id"]), []).append((sent, direction == "out", item))
    for messages in threads.values():
        messages.sort(key=lambda row: row[:2], reverse=True)
        for sent, outbound, item in messages:
            if outbound:
                break
            sender = safe_text(item["sender"])
            name, address = parseaddr(sender)
            local = address.lower().partition("@")[0]
            automated = (
                item.get("automated") or item.get("list_id")
                or item.get("auto_submitted", "").strip().lower() not in {"", "no"}
                or item.get("precedence", "").strip().lower() in {"bulk", "junk", "list"}
                or re.search(r"(?:no[._-]?reply|do[._-]?not[._-]?reply|mailer[._-]?daemon|notifications?)(?:$|[+._-])", local)
            )
            if automated:
                continue
            if item.get("needs_reply", True) and item.get("inbox", True):
                yield {"subject": safe_text(item["subject"]) or "(No subject)", "sender": name or address,
                       "address": address.casefold(), "at": sent.isoformat(), "account": account,
                       "message_id": (item.get("message_id") or "").strip().casefold()}
            break


def dedupe_mail(rows):
    unique = {}
    for row in sorted(rows, key=lambda entry: instant(entry["at"]), reverse=True):
        key = row["message_id"] or (row["address"], " ".join(row["subject"].casefold().split()),
                                     instant(row["at"]))
        if key in unique:
            if row["account"] not in unique[key]["accounts"]:
                unique[key]["accounts"].append(row["account"])
        else:
            unique[key] = {"subject": row["subject"], "sender": row["sender"],
                           "at": row["at"], "accounts": [row["account"]]}
    return list(unique.values())[:5]


def calendar_rows(items, now):
    result = []
    for item in items:
        start = item["start"]
        all_day = len(start) == 10
        if all_day:
            begin = datetime.combine(date.fromisoformat(start), time.min, now.tzinfo)
            end = datetime.combine(date.fromisoformat(item.get("end") or start), time.min, now.tzinfo)
        else:
            begin = instant(start).astimezone(now.tzinfo)
            end = instant(item.get("end") or start).astimezone(now.tzinfo)
        if end < begin:
            raise ValueError("Event ends before it starts")
        for day in (now.date(), now.date() + timedelta(days=1)):
            midnight = datetime.combine(day, time.min, now.tzinfo)
            next_day = datetime.combine(day + timedelta(days=1), time.min, now.tzinfo)
            if midnight <= begin < next_day or begin < midnight < end:
                label = ("All day" if all_day else "Continues" if begin < midnight
                         else begin.strftime("%I:%M %p").lstrip("0"))
                result.append({"date": day.isoformat(), "title": safe_text(item["title"]),
                               "time": label, "start": begin.isoformat()})
    return sorted(result, key=lambda row: (row["date"], row["time"] != "All day", instant(row["start"])))


def queue_rows(items):
    rows = []
    for item in items:
        if item.get("status") in {"done", "closed"}:
            continue
        status = item.get("status")
        if status not in {"ready", "blocked", "pending"}:
            raise ValueError("Unknown queue status")
        due = date.fromisoformat(item["due"]).isoformat() if item.get("due") else ""
        rows.append({"id": safe_text(item["id"]), "title": safe_text(item["title"]),
                     "category": CATEGORIES[item["category"]], "status": status,
                     "due": due, "priority": PRIORITIES.get(item.get("priority"), 3),
                     "detail": safe_text(item.get("detail", ""))})
    if len({row["id"] for row in rows}) != len(rows):
        raise ValueError("Duplicate queue IDs")
    return sorted(rows, key=lambda row: (row["priority"], row["due"] or "9999", row["id"]))


def hold_rows(items):
    return [{"title": safe_text(item["title"]), "reason": safe_text(item["reason"]),
             "item_id": safe_text(item.get("item_id", ""))}
            for item in items if item.get("active", True)]


def mcat_rows(items, now):
    rows = []
    for item in items:
        if date.fromisoformat(item["date"]) != now.date():
            continue
        minutes = item["minutes"]
        if type(minutes) is not int or minutes <= 0:
            raise ValueError("Duration must be a positive integer")
        rows.append({"title": safe_text(item["title"]), "minutes": minutes})
    return rows


def load_source(spec, base, now, max_age):
    kind = spec["kind"]
    state = {"kind": kind, "label": safe_text(spec.get("label", TITLES[kind])),
             "refreshed_at": None, "state": "missing", "error": None}
    fallback = spec.get("google_token_env")
    path = base / spec["export"] if "export" in spec else None
    stamp, items = None, None
    try:
        if path is not None:
            stamp, items = adapters.export(path)
            state["refreshed_at"] = instant(stamp).isoformat()
            age = now - instant(stamp)
            if age < timedelta(minutes=-5):
                raise ValueError("Future refresh timestamp")
            if age > max_age:
                state.update(state="stale", error="Export is past its freshness window")
                if kind != "holds":
                    items = None
    except FileNotFoundError:
        state.update(error="Export file unavailable")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        state.update(state="error", error="Export unreadable or invalid")
        items = None
    if items is None and fallback:
        try:
            stamp, items = adapters.google(kind, fallback, now)
            state.update(state="fresh", refreshed_at=instant(stamp).isoformat())
        except KeyError:
            state.update(error="Google fallback credentials or required fields unavailable")
        except HTTPError as error:
            state.update(state="error", error=f"Google fallback returned HTTP {error.code}")
        except (OSError, ValueError, TypeError, AttributeError):
            state.update(state="error", error="Google fallback unavailable or invalid")
    if items is None:
        state["error"] = state["error"] or "No export or fallback configured"
        return state, []
    try:
        normalize = {"calendar": lambda: calendar_rows(items, now),
                     "mail": lambda: list(reply_candidates(items, state["label"])),
                     "queue": lambda: queue_rows(items), "holds": lambda: hold_rows(items),
                     "mcat": lambda: mcat_rows(items, now)}
        rows = normalize[kind]()
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        state.update(state="error", error="Source rows do not match the expected schema")
        return state, []
    if state["state"] != "stale":
        state.update(state="fresh", error=None)
    return state, rows


def build(config, base, now, demo=False):
    sources = []
    results = {kind: [] for kind in TITLES}
    max_age = timedelta(hours=config.get("max_age_hours", 24))
    specs = config.get("sources", [])
    if max_age <= timedelta(0) or any(spec["kind"] not in TITLES for spec in specs):
        raise ValueError("Invalid freshness window or source kind")
    if any(spec.get("google_token_env") and spec["kind"] not in {"mail", "calendar"} for spec in specs):
        raise ValueError("Only calendar and mail support Google fallback")
    for kind, title in TITLES.items():
        group = [spec for spec in specs if spec["kind"] == kind] or [{"kind": kind, "label": title}]
        if kind in {"queue", "holds", "mcat"} and len(group) != 1:
            raise ValueError(f"Configure one combined {kind} source")
        for spec in group:
            state, rows = load_source(spec, base, now, max_age)
            sources.append(state)
            results[kind].extend(rows)
    complete = {kind: all(row["state"] == "fresh" for row in sources if row["kind"] == kind)
                for kind in TITLES}
    held_ids = {hold["item_id"] for hold in results["holds"]}
    for row in results["queue"]:
        if row["id"] in held_ids:
            row["status"] = "blocked"
        elif row["status"] == "ready" and not complete["holds"]:
            row["status"] = "unverified"
    priority = next((row for row in results["queue"] if row["status"] == "ready"), None)
    return {"mode": "demo" if demo else "live", "generated_at": now.isoformat(),
            "timezone": str(now.tzinfo), "sources": sources, "complete": complete,
            "holds": results["holds"], "calendar": sorted(results["calendar"],
                key=lambda row: (row["date"], row["time"] != "All day", instant(row["start"]))),
            "mail": dedupe_mail(results["mail"]), "queue": results["queue"][:5],
            "queue_count": len(results["queue"]) if complete["queue"] else None,
            "priority": priority, "mcat": results["mcat"]}


def html_text(value):
    return escape(str(value), quote=True)


def listing(rows):
    return '<ul class="rows">' + "".join(rows) + '</ul>' if rows else ""


def row(title, detail="", tag="", flagged=False):
    return (f'<li><div><strong>{html_text(title)}</strong>'
            + (f'<span class="meta">{html_text(detail)}</span>' if detail else "")
            + '</div><small' + (' class="blocked"' if flagged else '')
            + f'>{html_text(tag)}</small></li>')


def section_content(rows, complete, empty):
    content = listing(rows)
    if not complete:
        return content + '<p class="unavailable">Source data incomplete. See Source status.</p>'
    return content or f'<p class="hint">{html_text(empty)}</p>'


def render(snapshot):
    now = instant(snapshot["generated_at"])
    ready = snapshot["complete"]
    priority = snapshot["priority"]
    holds = section_content([row(h["title"], h["reason"], "" if ready["holds"] else "Last known")
                             for h in snapshot["holds"]],
                            ready["holds"], "No active holds.")
    calendar = ""
    for n, label in enumerate(("Today", "Tomorrow")):
        day = (now.date() + timedelta(days=n)).isoformat()
        rows = [row(r["title"], tag=r["time"]) for r in snapshot["calendar"] if r["date"] == day]
        calendar += f"<h3>{label}</h3>" + section_content(rows, ready["calendar"], "No events.")
    statuses = {"ready": "Ready", "blocked": "Blocked", "pending": "Pending", "unverified": "Hold status unknown"}
    queue_rows_html = [row(r["title"], " · ".join(filter(None, [r["category"], r["detail"], r["due"]])),
                           statuses[r["status"]], r["status"] in {"blocked", "unverified"})
                       for r in snapshot["queue"]]
    queue_count = f'<p class="meta">Showing {len(queue_rows_html)} of {snapshot["queue_count"]}</p>' if ready["queue"] else ""
    status = []
    for source in snapshot["sources"]:
        stamp = source["refreshed_at"]
        last = instant(stamp).astimezone(now.tzinfo).strftime("%b %d, %H:%M %Z") if stamp else "Never refreshed"
        status.append(row(source["label"], " · ".join(filter(None, [last, source["error"]])),
                          source["state"].title()))
    return Template((ROOT / "template.html").read_text(encoding="utf-8")).substitute(
        badge='<span class="badge">Fake-data demo</span>' if snapshot["mode"] == "demo" else "",
        date=html_text(f'{now:%A, %B} {now.day}, {now.year} · {snapshot["timezone"]}'),
        priority=html_text(priority["title"] if priority else "Priority unavailable" if not
                           (ready["queue"] and ready["holds"]) else "No ready decision"),
        priority_note=html_text(" · ".join(filter(None, [priority["category"], priority["detail"]]))
                                if priority else "Check the decision queue and active holds."),
        holds=f'<section class="holds"><h2>Active holds</h2>{holds}</section>',
        calendar=calendar,
        mail=section_content([row(r["subject"], r["sender"], " · ".join(r["accounts"]))
                              for r in snapshot["mail"]], ready["mail"], "No messages flagged for reply."),
        queue=queue_count+section_content(queue_rows_html, ready["queue"], "No open decisions."),
        mcat=section_content([row(r["title"], tag=f'{r["minutes"]} min') for r in snapshot["mcat"]],
                             ready["mcat"], "No assignment scheduled today."),
        status=listing(status), mode=snapshot["mode"], day=now.date().isoformat())


def write_private(path, text):
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(text)
        temp_path.replace(path)
    finally:
        if temp_path is not None:
            with suppress(FileNotFoundError):
                temp_path.unlink()


def git_root(path):
    marker = path / ".git"
    return marker.is_file() or (marker / "HEAD").is_file()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true")
    mode.add_argument("--config", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    output = args.output.expanduser().resolve()
    checkout = next((p for p in (ROOT, *ROOT.parents) if git_root(p)), ROOT)
    if output.is_relative_to(checkout) or any(git_root(p) for p in (output, *output.parents)):
        parser.error("Output must be outside any repository and the project directory")
    try:
        config_path = ROOT / "demo" / "config.json" if args.demo else args.config.expanduser().resolve()
        config = json.loads(config_path.read_text(encoding="utf-8"))
        tz = ZoneInfo(config["timezone"])
        now = instant(config["demo_now"]).astimezone(tz) if args.demo else datetime.now(tz)
        snapshot = build(config, config_path.parent, now, args.demo)
        html = render(snapshot)
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(output / "snapshot.json", json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
        write_private(output / "index.html", html)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        parser.exit(2, "Morning Brief could not read its configuration or write its output.\n")
    print(output / "index.html")


if __name__ == "__main__":
    main()
