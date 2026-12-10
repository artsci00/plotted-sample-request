#!/usr/bin/env python3
"""Read-only probe: what can each Notion key see of one page? Sends GET and search only."""
import sys

import refresh_sample_dates as r

OLD, NEW = "2022-06-28", "2025-09-03"


def short(e):
    return str(e)[:260]


def flags(o):
    return f"archived={o.get('archived')} in_trash={o.get('in_trash')}"


def children(c, block_id):
    out, cursor = [], None
    while True:
        q = "?page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
        res = c.request("GET", f"/blocks/{block_id}/children{q}")
        out += res.get("results", [])
        if not res.get("has_more"):
            return out
        cursor = res.get("next_cursor")


def describe_db(c, db_id, pad):
    for ver in (OLD, NEW):
        r.NOTION_VERSION = ver
        try:
            d = c.request("GET", f"/databases/{db_id}")
            line = f"{pad}  API {ver}: title='{r.db_title(d)}' {flags(d)} inline={d.get('is_inline')} parent={d.get('parent', {}).get('type')}"
            if "data_sources" in d:
                line += " data_sources=" + str([(s.get("name"), s.get("id")) for s in d["data_sources"]])
            print(line)
        except RuntimeError as e:
            print(f"{pad}  API {ver}: cannot read database ({short(e)})")
    r.NOTION_VERSION = OLD


def walk(c, block_id, depth=0):
    pad = "  " * (depth + 1)
    try:
        kids = children(c, block_id)
    except RuntimeError as e:
        print(f"{pad}cannot list blocks ({short(e)})")
        return
    for b in kids:
        t = b.get("type")
        if t == "child_database":
            print(f"{pad}database block: '{b[t].get('title')}' id={b['id']} {flags(b)}")
            describe_db(c, b["id"], pad)
        elif t == "child_page":
            print(f"{pad}subpage: '{b[t].get('title')}' id={b['id']} {flags(b)}")
            if depth < 2:
                walk(c, b["id"], depth + 1)
        elif b.get("has_children") and depth < 5:
            walk(c, b["id"], depth + 1)


def main(page_id):
    for name, tok in r.tokens_from_env():
        c = r.NotionClient(tok)
        print(f"\n== {name} ==")
        r.NOTION_VERSION = OLD
        try:
            pg = c.request("GET", f"/pages/{page_id}")
            print(f"page: '{r.page_title(pg)}' {flags(pg)} parent={pg.get('parent', {}).get('type')}")
            walk(c, page_id)
        except RuntimeError as e:
            print(f"page: cannot read ({short(e)})")
        try:
            dbs = r.paginate(c, "POST", "/search",
                             {"filter": {"property": "object", "value": "database"}, "page_size": 100})
            print(f"search (API {OLD}): {len(dbs)} databases visible")
            for d in dbs:
                if "assign" in r.db_title(d).lower():
                    print(f"  '{r.db_title(d)}' id={d['id']} {flags(d)} parent={d.get('parent')}")
        except RuntimeError as e:
            print(f"search (API {OLD}) failed ({short(e)})")
        r.NOTION_VERSION = NEW
        try:
            srcs = r.paginate(c, "POST", "/search",
                              {"filter": {"property": "object", "value": "data_source"}, "page_size": 100})
            print(f"search (API {NEW}): {len(srcs)} data sources visible")
            for d in srcs:
                if "assign" in r.db_title(d).lower():
                    print(f"  '{r.db_title(d)}' id={d['id']} {flags(d)} parent={d.get('parent')}")
        except RuntimeError as e:
            print(f"search (API {NEW}) failed ({short(e)})")
        r.NOTION_VERSION = OLD
        try:
            pages = r.paginate(c, "POST", "/search",
                               {"query": "Assignment Tracker",
                                "filter": {"property": "object", "value": "page"}, "page_size": 100})
            for p in pages:
                print(f"page search hit: '{r.page_title(p)}' id={p['id']} {flags(p)} parent={p.get('parent', {}).get('type')}")
            if not pages:
                print("page search: no page matching 'Assignment Tracker'")
        except RuntimeError as e:
            print(f"page search failed ({short(e)})")


if __name__ == "__main__":
    main(sys.argv[1])
