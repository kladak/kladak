# Morning Brief

Morning Brief is a read-only dashboard for Karim’s interviews, NYC job search, and MCAT study. A Python script generates `snapshot.json` and a self-contained `index.html`. Open the HTML directly in a browser. The page uses no server, framework, database, LLM, remote assets, or background requests.

## Fake-data demo

Use Python 3.11 or newer with IANA time-zone data. From the `morning-brief/` directory, run:

```sh
python3 brief.py --demo --output ~/morning-brief-demo
python3 -m unittest -v
```

Open `~/morning-brief-demo/index.html`. The demo is fixed at December 1, 2026, 6:30 AM Chicago time. It shows five reply candidates across two inboxes, an item on hold, and five of six open decisions. Change priority saves an override for that date and browser. The fallback when browser storage is unavailable lasts until the page closes or reloads. Reset restores the generated priority.

## Live configuration

Keep personal exports, config, and generated files in a private folder outside the checkout. The demo folder contains realistic examples of each schema. Create a local configuration using paths relative to that configuration file or absolute paths.

```json
{
  "timezone": "America/Chicago",
  "max_age_hours": 24,
  "sources": [
    {"kind": "calendar", "label": "Personal calendar", "export": "calendar.json"},
    {"kind": "mail", "label": "Career", "export": "career.json"},
    {"kind": "mail", "label": "Personal", "export": "personal.json"},
    {"kind": "queue", "label": "Decision queue", "export": "queue.json"},
    {"kind": "holds", "label": "Active holds", "export": "holds.json"},
    {"kind": "mcat", "label": "MCAT plan", "export": "mcat.json"}
  ]
}
```

```sh
python3 brief.py --config ~/morning-brief-private/config.json \
  --output ~/morning-brief-private/generated
```

Each export needs an envelope with `refreshed_at` (ISO 8601 with an explicit offset) and an `items` array. Use the upstream capture time. A truthy envelope `error` marks a failed export. Empty arrays from a fresh source confirm an empty state.

| Source | Items |
| --- | --- |
| Calendar | `title`, `start`, optional `end`. Timed items use ISO 8601 timestamps with offsets. All-day items use local dates and an exclusive end date. Multi-day events appear on both applicable days. |
| Mail | `thread_id`, `direction` (`in` or `out`), `at` (timestamp with offset), and inbound `sender` and `subject`. Include outbound messages for accurate reply detection, plus `message_id` for cross-account dedupe. Optional fields include `draft`, `inbox`, `needs_reply`, `automated`, `auto_submitted`, `precedence`, and `list_id`. Bodies are unnecessary. |
| Decision queue | `id`, `title`, `category` (`application`, `outreach`, `deadline`), `status` (`ready`, `blocked`, `pending`, `done`, `closed`), optional `priority` (`interviews`, `nyc-job`, `mcat`), optional `due` (local date) and `detail`. Combine upstream decisions in this export. |
| Holds | `title`, `reason`, and `item_id` matching the affected decision. Omit `item_id` for an informational hold. `active` defaults to true. |
| MCAT | `date` (local date), `title`, `minutes` (positive integer). |

Use one combined decision, hold, and MCAT export each. Multiple calendars and inboxes can be configured. The first priority comes from the highest-ranked ready decision, ordered by interviews, NYC job, MCAT, then due date within each priority. Open decisions include pending and blocked items. Missing hold data makes ready decisions unverified, and a stale hold remains visible as last known. The source status panel shows freshness and errors. Partial data stays visible with an incomplete-data notice.

Reply detection uses the latest human inbound message if no later sent reply exists. It excludes drafts, common automated senders, bulk/list mail, and inbox items explicitly marked as needing no reply. It ranks by recency after deduplicating by Message-ID or, when absent, matching sender address, normalized subject, and timestamp. This is a metadata heuristic and can flag messages that need no reply.

### Optional Google OAuth fallback

Add `"google_token_env": "CAREER_GOOGLE_ACCESS_TOKEN"` to a mail source or the corresponding variable name to a calendar source. Supply a current OAuth access token through that process environment. Obtain or refresh it via your existing OAuth tooling, using `https://www.googleapis.com/auth/gmail.metadata` for Gmail and `https://www.googleapis.com/auth/calendar.events.readonly` for the primary Calendar. Use a separate token environment variable per account. The generator consumes existing access tokens and never starts an interactive OAuth flow.

Fallback uses GET requests only and is skipped when an export envelope is fresh and readable. Gmail reads inbox thread metadata and reports an error when the scan exceeds 200 threads. The Calendar adapter queries the primary calendar for the local today/tomorrow window. Live access requires enablement of the APIs, valid read-only credentials, and network access. The demo and test suite work offline.

Source errors use generic messages. The generator allowlists rendered fields, escapes HTML, and writes each generated file atomically with owner-only permissions. Subjects, calendar titles, and decisions may contain private information, so keep generated files local. Use intended display text in export fields.

## Optional macOS schedule

Copy `schedule/com.kladak.morning-brief.plist.example` into `~/Library/LaunchAgents/com.kladak.morning-brief.plist` only if you want a scheduled refresh. Replace the example paths and validate with `plutil -lint`. Load it with `launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.kladak.morning-brief.plist`. Unload it with `launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/com.kladak.morning-brief.plist`.

The sample runs at 6:30 AM in the Mac’s local time. With an OAuth fallback, use a private launcher that supplies fresh access tokens to the generator. The job only generates files.

## Verification

`python3 -m unittest -v` runs the offline suite. It covers reply detection, automated mail, dedupe, time zones, stale and missing sources, holds, escaping, secret and body exclusion, mocked Google fallback, and the CLI. The demo was also checked in Chromium at desktop width and at 375 CSS pixels.
