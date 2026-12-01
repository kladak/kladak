"""Read local export envelopes or Google metadata through read-only endpoints."""
from datetime import datetime, time, timedelta
import json
import os
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def export(path):
    with path.open(encoding="utf-8") as stream:
        envelope = json.load(stream)
    if envelope.get("error"):
        raise ValueError("Source reported an error")
    if not isinstance(envelope["items"], list):
        raise ValueError("Expected items list")
    return envelope["refreshed_at"], envelope["items"]


def google_get(url, token, **params):
    request = Request(url + "?" + urlencode(params, doseq=True),
                      headers={"Authorization": "Bearer " + token})
    with urlopen(request, timeout=8) as response:
        return json.load(response)


def pages(url, token, key, **params):
    for _ in range(20):
        page = google_get(url, token, **params)
        yield from page.get(key, [])
        if not page.get("nextPageToken"):
            return
        params["pageToken"] = page["nextPageToken"]
    raise ValueError("Pagination limit reached")


def calendars(token, now):
    day = now.date()
    start = datetime.combine(day, time.min, now.tzinfo)
    end = datetime.combine(day + timedelta(days=2), time.min, now.tzinfo)
    url = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
    for event in pages(url, token, "items", timeMin=start.isoformat(),
                       timeMax=end.isoformat(), singleEvents="true", maxResults=250,
                       fields="nextPageToken,items(summary,start,end,status)"):
        if event.get("status") != "cancelled":
            yield {"title": event.get("summary", "Untitled event"),
                   "start": event["start"].get("dateTime") or event["start"]["date"],
                   "end": event["end"].get("dateTime") or event["end"]["date"]}


def mailbox(token, now):
    url = "https://gmail.googleapis.com/gmail/v1/users/me/threads"
    headers = ["From", "Subject", "Message-ID", "Auto-Submitted", "Precedence", "List-Id"]
    thread_ids = list(pages(url, token, "threads", labelIds="INBOX",
                            maxResults=100, fields="nextPageToken,threads(id)"))
    if len(thread_ids) > 200:
        raise ValueError("Inbox exceeds metadata scan limit")
    for thread in thread_ids:
        detail = google_get(url + "/" + thread["id"], token, format="metadata",
                            metadataHeaders=headers,
                            fields="messages(internalDate,labelIds,payload(headers))")
        for message in detail.get("messages", []):
            metadata = {row["name"].lower(): row["value"]
                        for row in message.get("payload", {}).get("headers", [])}
            labels = message.get("labelIds", [])
            yield {"thread_id": thread["id"], "subject": metadata.get("subject", ""),
                   "sender": metadata.get("from", ""), "message_id": metadata.get("message-id"),
                   "at": datetime.fromtimestamp(int(message["internalDate"]) / 1000,
                                                now.tzinfo).isoformat(),
                   "direction": "out" if "SENT" in labels else "in",
                   "draft": "DRAFT" in labels, "inbox": "INBOX" in labels,
                   "auto_submitted": metadata.get("auto-submitted", ""),
                   "precedence": metadata.get("precedence", ""),
                   "list_id": metadata.get("list-id", "")}


def google(kind, token_env, now):
    token = os.environ[token_env]
    return now.isoformat(), list({"calendar": calendars, "mail": mailbox}[kind](token, now))
