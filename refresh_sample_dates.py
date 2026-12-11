#!/usr/bin/env python3
"""
Keeps the sample data in Plotted's Notion templates current.

Each template has one reference row whose date should always sit a fixed number
of days from today. The script measures how far that row has drifted, then moves
every date in the template's sample databases by the same number of days. Every
verdict (Ready, Stale, Scope gap, Deciding on 2 of 4...) comes back exactly as built.

Self-correcting: a missed run is caught up automatically, and running twice in
a day does nothing the second time.

Usage:
    NOTION_TOKEN=secret_xxx NOTION_TOKEN_2=secret_yyy python3 refresh_sample_dates.py --dry-run
    NOTION_TOKEN=secret_xxx python3 refresh_sample_dates.py
    ... --only "Executive OS"      one template
    ... --today 2026-11-13         pretend it's another day
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
TZ = ZoneInfo("America/Los_Angeles")
MAX_SHIFT_DAYS = 400
MAX_COPIES = 3          # published template + Gumroad delivery copy, with room for one more          # anything bigger means the reference row is wrong
EXCLUDE_PROPERTIES = {"published"}   # real publication dates of real articles

# ref_offset: where the reference row's date belongs, in days from today.
TEMPLATES = [
    {"name": "Executive OS", "page": "Executive OS",
     "ref": {"db": "Action Items", "row": "Approve marketing budget", "prop": "Due Date", "offset": -5},
     "targets": ["Action Items", "People", "Meetings", "Decisions", "Priorities"]},
    {"name": "1:1 Meeting Tracker",
     "ref": {"db": "Open Items", "row": "Check the comp plan question with finance", "prop": "Raised",
             "offset": 0},
     "targets": ["Open Items", "People"]},
    {"name": "Performance & Feedback Tracker", "page": "Performance & Feedback Tracker",
     "ref": {"db": "Feedback Log", "row": "Caught the race condition before it shipped", "prop": "Date",
             "offset": -4},
     "targets": ["Feedback Log"]},
    {"name": "Career Growth Tracker",
     "ref": {"db": "Evidence", "row": "Presented quarterly results to the exec staff", "prop": "Date",
             "offset": -21},
     "targets": ["Evidence", "Conversations"]},
    {"name": "Interview Loop & Scorecards",
     "ref": {"db": "Candidates", "row": "C. Ndiaye", "prop": "Date Applied", "offset": -28},
     "targets": ["Candidates", "Scorecards"]},
    {"name": "Research Repository OS",
     "ref": {"db": "Participants", "row": "P-101", "prop": "Last Contacted", "offset": -13},
     "targets": ["Insights", "Studies", "Participants", "Requests"]},
    {"name": "Competitor Signal Tracker",
     "ref": {"db": "Signals", "row": "Gridline raises $18M Series A", "prop": "Captured", "offset": -12},
     "targets": ["Signals", "Competitors"]},
    {"name": "The Scholar", "page": "The Scholar",
     "ref": {"db": "Assignments & Tasks", "row": "Calculus Problem Set 4", "prop": "Due Date",
             "offset": 6},
     "targets": ["Assignments & Tasks"]},
    {"name": "Assignment Tracker", "page": "Assignment Tracker",
     "ref": {"db": "Assignments & Tasks", "row": "Calculus Problem Set 4", "prop": "Due Date",
             "offset": 1},
     "targets": ["Assignments & Tasks"]},
]

# Pages known to hold each template: the Marketplace original and any delivery copy.
# Notion's search sometimes leaves out a database it still serves directly. A page listed
# here that search doesn't account for is read block by block instead, so a template is
# neither reported missing nor silently skipped. IDs come from the page's URL.
KNOWN_PAGES = {
    "Executive OS": ["5868a1a6a02682808ff3013968b5f3ba", "c878a1a6a026835da7fb8166f69a9401"],
    "1:1 Meeting Tracker": ["36bd99adb6954284bc01b067398ee712"],
    "Performance & Feedback Tracker": ["4c28a1a6a02683168a27813e20a2775d"],
    "Career Growth Tracker": ["a603f8a914c34ede86b14b774a12392c"],
    "Interview Loop & Scorecards": ["4b7e7d24cd544822a52c9f05dd126c90"],
    "Research Repository OS": ["6b08a1a6a02682e1933c81a26c67c747", "3cf8a1a6a02680a0bdf0f2df24df03eb"],
    "Competitor Signal Tracker": ["3dd8a1a6a02680be9146d4795cce1c09"],
    "The Scholar": ["42f8a1a6a0268315983501313e70e964"],
    "Assignment Tracker": ["4968705194c54af7a262a1e2b644f2ff"],
}


class TemplateError(Exception):
    pass


class NotFound(TemplateError):
    pass


# --------------------------------------------------------------------------- API
class NotionClient:
    def __init__(self, token, pace=0.35, retries=4):
        self.token, self.pace, self.retries = token, pace, retries

    def request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(API + path, data=data, method=method, headers={
                "Authorization": f"Bearer {self.token}",
                "Notion-Version": NOTION_VERSION,
                "Content-Type": "application/json",
            })
            try:
                time.sleep(self.pace)
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as e:
                retryable = e.code == 429 or e.code >= 500
                if retryable and attempt < self.retries:
                    wait = float(e.headers.get("Retry-After") or 2 ** (attempt + 1))
                    time.sleep(wait)
                    continue
                detail = e.read().decode(errors="replace")[:300]
                raise RuntimeError(f"{method} {path} -> {e.code}: {detail}") from None
            except urllib.error.URLError as e:
                if attempt < self.retries:
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise RuntimeError(f"{method} {path} -> {e.reason}") from None


# ------------------------------------------------------------------- helpers
def norm(s):
    s = re.sub(r"[^a-z0-9&:\- ]", "", (s or "").lower())
    return re.sub(r"\s+", " ", s).strip()


def db_title(db):
    return "".join(t.get("plain_text", "") for t in db.get("title", []))


def title_property(db):
    for name, p in db.get("properties", {}).items():
        if p.get("type") == "title":
            return name
    raise TemplateError(f"database '{db_title(db)}' has no title property")


def paginate(client, method, path, body):
    out, cursor = [], None
    while True:
        b = dict(body)
        if cursor:
            b["start_cursor"] = cursor
        res = client.request(method, path, b)
        out.extend(res.get("results", []))
        if not res.get("has_more"):
            return out
        cursor = res.get("next_cursor")


def find_databases(client, title):
    found = paginate(client, "POST", "/search",
                     {"query": title, "filter": {"property": "object", "value": "database"},
                      "page_size": 100})
    by_id = {d["id"]: d for d in found if d.get("object") == "database"}
    for d in getattr(client, "extra_dbs", {}).values():   # read from a known page; search left them out
        by_id.setdefault(d["id"], d)
    return [d for d in by_id.values() if not title or norm(db_title(d)) == norm(title)]


def bare(page_id):
    return (page_id or "").replace("-", "").strip()


def page_databases(client, block_id, depth=0, out=None):
    """The databases on a page, read block by block rather than through search."""
    out = [] if out is None else out
    cursor = None
    while True:
        query = "?page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
        try:
            res = client.request("GET", f"/blocks/{block_id}/children{query}")
        except RuntimeError:
            return out                    # a block this key can't open; skip that branch
        for block in res.get("results", []):
            kind = block.get("type")
            if kind == "child_database":
                try:
                    db = client.request("GET", f"/databases/{block['id']}")
                except RuntimeError:
                    continue              # a linked view of a database that lives somewhere else
                if not (db.get("archived") or db.get("in_trash")):
                    out.append(db)
            elif (kind == "child_page" or block.get("has_children")) and depth < 4:
                page_databases(client, block["id"], depth + 1, out)
        if not res.get("has_more"):
            return out
        cursor = res.get("next_cursor")


def read_known_page(client, page_id):
    """Make the databases on a known page findable for this client. False if it can't read the page."""
    try:
        pg = client.request("GET", f"/pages/{page_id}")
    except RuntimeError:
        return False
    if pg.get("archived") or pg.get("in_trash"):
        return False
    extra = vars(client).setdefault("extra_dbs", {})
    for db in page_databases(client, page_id):
        extra.setdefault(db["id"], db)
    return True


def ancestors(client, obj, cache):
    """Every page above a database, nearest first, walking through columns, toggles and subpages."""
    out, parent = [], obj.get("parent", {})
    for _ in range(25):
        kind = parent.get("type")
        if kind == "page_id":
            key = parent["page_id"]
            out.append(key)
            if ("page", key) not in cache:
                cache[("page", key)] = client.request("GET", f"/pages/{key}")
            parent = cache[("page", key)].get("parent", {})
        elif kind == "database_id":
            key = parent["database_id"]
            if key not in cache:
                cache[key] = client.request("GET", f"/databases/{key}")
            parent = cache[key].get("parent", {})
        elif kind == "block_id":
            key = parent["block_id"]
            if key not in cache:
                cache[key] = client.request("GET", f"/blocks/{key}")
            parent = cache[key].get("parent", {})
        else:
            break
    return out


def template_home(client, tpl, db, cache):
    """The template's top page for a database: the ancestor named like tpl['page'] when the
    template sets one, otherwise the page the database sits on. None if no ancestor matches."""
    chain = ancestors(client, db, cache)
    if not tpl.get("page"):
        return chain[0] if chain else "workspace"
    want = norm(tpl["page"])
    for pid in chain:
        if norm(page_title(cache[("page", pid)])).startswith(want):
            return pid
    return None


def local_date(start):
    if len(start) == 10:
        return date.fromisoformat(start)
    dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
    return (dt.astimezone(TZ) if dt.tzinfo else dt).date()


def shift_value(value, days):
    """Move a Notion date string by whole days, keeping its format and local clock time."""
    if value is None:
        return None
    if len(value) == 10:
        return (date.fromisoformat(value) + timedelta(days=days)).isoformat()
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:          # paired with an explicit time_zone field
        return (dt + timedelta(days=days)).isoformat(timespec="milliseconds")
    local = dt.astimezone(TZ).replace(tzinfo=None) + timedelta(days=days)
    return local.replace(tzinfo=TZ).isoformat(timespec="milliseconds")


def planned_changes(page, days):
    changes = {}
    for name, prop in page.get("properties", {}).items():
        if prop.get("type") != "date" or norm(name) in EXCLUDE_PROPERTIES:
            continue
        d = prop.get("date") or {}
        if not d.get("start"):
            continue
        new = {"start": shift_value(d["start"], days), "end": shift_value(d.get("end"), days)}
        if d.get("time_zone"):
            new["time_zone"] = d["time_zone"]
        changes[name] = {"date": new}
    return changes


def page_title(page):
    for p in page.get("properties", {}).values():
        if p.get("type") == "title":
            return "".join(t.get("plain_text", "") for t in p.get("title", []))
    return page.get("id", "?")


# ------------------------------------------------------------------- core
def describe_page(client, page_id):
    """A human label for a template's root page: its title and link."""
    if page_id in (None, "workspace"):
        return "a page at the top of the workspace"
    try:
        pg = client.request("GET", f"/pages/{page_id}")
    except Exception:
        return f"page {page_id}"
    url = pg.get("url")
    return f"'{page_title(pg)}'" + (f" ({url})" if url else "")


def find_references(client, tpl, cache=None):
    """Every copy of the template this client can see, one (db, row, start, home page id) each.

    A template can have several copies, such as the Marketplace original and a Gumroad
    delivery copy. Each has its own reference row, so each is refreshed on its own."""
    ref = tpl["ref"]
    cache = {} if cache is None else cache
    matches = []
    dbs = find_databases(client, ref["db"])
    if not dbs:
        raise NotFound(f"no '{ref['db']}' database visible")
    homes = {db["id"]: template_home(client, tpl, db, cache) for db in dbs}
    mine = [db for db in dbs if homes[db["id"]]]
    if not mine:
        raise NotFound(f"'{ref['db']}' database found ({len(dbs)}), but none inside a page "
                       f"named '{tpl['page']}'")
    for db in mine:
        tprop = title_property(db)
        rows = paginate(client, "POST", f"/databases/{db['id']}/query",
                        {"filter": {"property": tprop, "title": {"equals": ref["row"]}}, "page_size": 100})
        for row in rows:
            prop = row.get("properties", {}).get(ref["prop"])
            if prop and prop.get("type") == "date" and (prop.get("date") or {}).get("start"):
                matches.append((db, row, prop["date"]["start"], homes[db["id"]]))
    if not matches:
        raise NotFound(f"'{ref['db']}' database found ({len(mine)}), but no row named "
                       f"'{ref['row']}' with a {ref['prop']} date")
    by_home = {}
    for m in matches:
        by_home.setdefault(m[3], []).append(m)
    for home, ms in by_home.items():
        if len(ms) > 1:
            raise TemplateError(f"{len(ms)} rows named '{ref['row']}' inside the same template "
                                f"{describe_page(client, home)}; rename or delete the extra one")
    return [ms[0] for ms in by_home.values()]


def find_reference(client, tpl, cache=None):
    """The single copy of a template; refuses if the client sees more than one."""
    refs = find_references(client, tpl, cache)
    if len(refs) > 1:
        places = "; ".join(describe_page(client, r[3]) for r in refs)
        raise TemplateError(f"reference row '{tpl['ref']['row']}' is in {len(refs)} different pages: {places}")
    return refs[0]


def locate(clients, tpl, known=(), report=None):
    """Every copy of the template across all workspaces, as (label, client, ref) tuples.

    `known` lists pages that should each hold a copy. Any of them that search doesn't account
    for is read directly and the lookup repeated. `report` collects ("note" | "error", text)."""
    report = [] if report is None else report
    known = [bare(p) for p in known]

    def search_all():
        found, misses = [], []
        for label, client in clients:
            try:
                found += [(label, client, ref) for ref in find_references(client, tpl)]
            except NotFound as e:
                misses.append(f"{label}: {e}")
            except TemplateError as e:
                raise TemplateError(f"{e} (seen via {label})") if len(clients) > 1 else e
        return found, misses

    found, misses = search_all()
    homes = {bare(ref[3]) for _, _, ref in found}
    absent = [p for p in known if p not in homes]
    if absent:
        readable = set()
        for p in absent:
            for _, client in clients:
                if read_known_page(client, p):
                    readable.add(p)
        if readable:
            found, misses = search_all()
            homes = {bare(ref[3]) for _, _, ref in found}
        for p in absent:
            where = f"https://www.notion.so/{p}"
            if p in homes:
                report.append(("note", f"Notion's search left out the copy at {where}; read it from the page instead"))
            elif p in readable:
                report.append(("error", f"the known copy at {where} can be read, but no '{tpl['ref']['db']}' database "
                                        f"with a row named '{tpl['ref']['row']}' was found on it"))
            else:
                report.append(("error", f"the known copy at {where} isn't visible to any key. Reconnect the "
                                        f"integration to that page, or remove its ID from KNOWN_PAGES if the copy is gone"))
    if known:
        for _, _, ref in found:
            if bare(ref[3]) not in known:
                report.append(("note", f"the copy at https://www.notion.so/{bare(ref[3])} isn't in KNOWN_PAGES; "
                                       f"add its ID so it stays covered if search ever leaves it out"))
    if not found:
        raise TemplateError("template not found. " + "; ".join(misses) +
                            ". Is the integration connected to this template's page?")
    if len(found) > MAX_COPIES:
        places = "; ".join(f"{describe_page(c, r[3])} via {lbl}" for lbl, c, r in found)
        raise TemplateError(f"{len(found)} copies found, more than the {MAX_COPIES} expected: {places}. "
                            f"Disconnect the integration from drafts and test copies")
    return found


def run_template(client, tpl, today, dry_run, log, ref=None):
    ref_db, ref_row, ref_start, home = ref or find_reference(client, tpl)
    target = today + timedelta(days=tpl["ref"]["offset"])
    days = (target - local_date(ref_start)).days
    if days == 0:
        log(f"  already current (reference row due {target})")
        return 0, 0
    if abs(days) > MAX_SHIFT_DAYS:
        raise TemplateError(f"shift of {days} days is implausible; check the reference row")
    log(f"  shifting by {days:+d} days (reference row {local_date(ref_start)} -> {target})")

    cache = {}
    plan = []
    missing = False
    for title in tpl["targets"]:
        candidates = find_databases(client, title)
        dbs = [d for d in candidates if home in ancestors(client, d, cache) or
               (home == "workspace" and not ancestors(client, d, cache))]
        if not dbs:
            elsewhere = f" ({len(candidates)} with that name elsewhere)" if candidates else ""
            log(f"  ! no '{title}' database inside this template{elsewhere}, skipped")
            missing = True
            continue
        for db in dbs:
            rows = paginate(client, "POST", f"/databases/{db['id']}/query", {"page_size": 100})
            for row in rows:
                changes = planned_changes(row, days)
                if changes:
                    plan.append((title, row, changes))

    if missing:
        inside = sorted({db_title(d) for d in find_databases(client, "")
                         if home in ancestors(client, d, cache)})
        log("  databases this key can see inside the template: " + (", ".join(inside) or "none"))

    # Reference row first: if it can't be written, nothing else moves, so the
    # next run recomputes the same shift instead of applying it twice.
    plan.sort(key=lambda item: item[1]["id"] != ref_row["id"])
    written = failed = 0
    for title, row, changes in plan:
        label = f"{title} / {page_title(row)}: " + ", ".join(
            f"{k} {v['date']['start'][:10]}" for k, v in changes.items())
        if dry_run:
            log(f"    would set {label}")
            written += 1
            continue
        try:
            client.request("PATCH", f"/pages/{row['id']}", {"properties": changes})
            written += 1
        except RuntimeError as e:
            if row["id"] == ref_row["id"]:
                raise TemplateError(f"could not update the reference row, nothing changed: {e}")
            failed += 1
            log(f"    ! failed {label}: {e}")
    return written, failed


def tokens_from_env(env=os.environ):
    """NOTION_TOKEN, NOTION_TOKEN_2, NOTION_TOKEN_3... one per workspace."""
    names = sorted(k for k in env if re.fullmatch(r"NOTION_TOKEN(_\d+)?", k) and env[k].strip())
    return [(n, env[n].strip()) for n in names]


def main(argv=None, clients=None, out=print, known_pages=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    ap.add_argument("--only", help="run one template by name")
    ap.add_argument("--today", help="YYYY-MM-DD, default is today in Pacific time")
    args = ap.parse_args(argv)

    if clients is None:
        tokens = tokens_from_env()
        if not tokens:
            out("No NOTION_TOKEN secrets are set")
            return 2
        clients = [(name, NotionClient(tok)) for name, tok in tokens]
        known_pages = KNOWN_PAGES if known_pages is None else known_pages
    known_pages = known_pages or {}      # clients handed in (tests) bring their own pages
    today = date.fromisoformat(args.today) if args.today else datetime.now(TZ).date()
    templates = [t for t in TEMPLATES if not args.only or norm(t["name"]) == norm(args.only)]
    if not templates:
        out(f"no template named '{args.only}'")
        return 2

    out(f"Sample-data refresh for {today}{' (dry run)' if args.dry_run else ''}")
    errors = 0
    for tpl in templates:
        out(f"\n{tpl['name']}")
        report = []
        try:
            copies = locate(clients, tpl, known_pages.get(tpl["name"], ()), report)
        except (TemplateError, RuntimeError) as e:
            errors += 1
            out(f"  ERROR: {e}")
            for _, text in report:
                out(f"    {text}")
            continue
        for kind, text in report:
            if kind == "note":
                out(f"  ! {text}")
        for label, client, ref in copies:
            try:
                where = describe_page(client, ref[3])
                out(f"  found via {label} in {where}" if len(clients) > 1 else f"  found in {where}")
                written, failed = run_template(client, tpl, today, args.dry_run, out, ref=ref)
                if written or failed:
                    verb = "would update" if args.dry_run else "updated"
                    out(f"  {verb} {written} pages" + (f", {failed} failed" if failed else ""))
                errors += failed > 0
            except (TemplateError, RuntimeError) as e:
                errors += 1
                out(f"  ERROR: {e}")
        for kind, text in report:
            if kind == "error":
                errors += 1
                out(f"  ERROR: {text}")
    out(f"\nDone with {errors} problem(s)." if errors else "\nDone.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
