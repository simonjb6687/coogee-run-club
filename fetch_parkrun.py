import json
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

SHOPIFY_ACCESS_TOKEN = os.environ["SHOPIFY_ACCESS_TOKEN"].strip()
SHOPIFY_STORE = "coogee-run-club"
GRAPHQL_URL = "".join(["https://", SHOPIFY_STORE, ".myshopify.com", "/admin/api/2026-07/graphql.json"])
CLUB_PAGE_URL = "".join(["https://www.", "parkrun.com.au", "/centennial/groups/47764/"])

CHECKPOINT_FILE = Path("checkpoint.json")
MAX_RUNTIME_SECONDS = 160 * 60
WORKING_APPROACH_IDX = -1


def load_checkpoint() -> set[str]:
    if CHECKPOINT_FILE.exists():
        try:
            data = json.loads(CHECKPOINT_FILE.read_text(encoding="utf-8"))
            return set(data.get("completed", list()))
        except Exception:
            pass
    return set()


def save_checkpoint(completed: set[str], finished_cycle: bool = False) -> None:
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "completed": list() if finished_cycle else sorted(completed),
    }
    CHECKPOINT_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def graphql_request(query: str, variables: dict | None = None) -> dict:
    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": SHOPIFY_ACCESS_TOKEN,
        "User-Agent": "CoogeeRunClub/1.0",
        "Accept": "application/json",
    }
    resp = cffi_requests.post(
        GRAPHQL_URL,
        json={"query": query, "variables": variables or {}},
        headers=headers,
        impersonate="chrome124",
        allow_redirects=False,
        timeout=30,
    )
    if resp.status_code >= 300:
        raise RuntimeError(f"Shopify HTTP {resp.status_code} at {GRAPHQL_URL}: {resp.text[:300]}")
    payload = resp.json()
    if "errors" in payload:
        raise RuntimeError(f"Shopify GraphQL errors: {payload['errors']}")
    return payload["data"]


def fetch_all_signups() -> dict[str, str]:
    barcodes: dict[str, str] = {}
    cursor = None
    has_next = True

    while has_next:
        after_clause = f', after: "{cursor}"' if cursor else ""
        query = f"""{{
          metaobjects(type: "parkrun_signup", first: 50{after_clause}) {{
            edges {{
              node {{ handle fields {{ key value }} }}
              cursor
            }}
            pageInfo {{ hasNextPage }}
          }}
        }}"""
        data = graphql_request(query)
        edges = data["metaobjects"]["edges"]

        for edge in edges:
            fields = {f["key"]: f["value"] for f in edge["node"]["fields"]}
            barcode = fields.get("barcode") or fields.get("parkrun_barcode")
            name = (
                fields.get("name")
                or fields.get("member_name")
                or fields.get("first_name")
                or ""
            )
            if barcode:
                clean_bc = barcode.strip().upper()
                if not clean_bc.startswith("A"):
                    clean_bc = f"A{clean_bc}"
                barcodes[clean_bc] = name.strip()
            cursor = edge["cursor"]

        has_next = data["metaobjects"]["pageInfo"]["hasNextPage"]

    print(f"Found {len(barcodes)} unique barcodes from parkrun_signup metaobjects", flush=True)
    return barcodes


def fetch_with_proxy_fallback(session: cffi_requests.Session, target_url: str, is_first: bool = False) -> str | None:
    global WORKING_APPROACH_IDX
    uk_url = target_url.replace("parkrun.com.au", "parkrun.org.uk")
    proxy_url = "".join(["https://api.", "allorigins.win", "/raw?url="]) + quote(target_url, safe="")

    approaches = [
        ("proxy", proxy_url),
        ("direct-au", target_url),
        ("direct-uk", uk_url),
    ]

    indices = [WORKING_APPROACH_IDX] if WORKING_APPROACH_IDX >= 0 else [0, 1, 2]

    for idx in indices:
        label, url = approaches[idx]
        try:
            resp = session.get(url, timeout=25)
            body = resp.text
            if is_first:
                title_m = re.search(r"<title>(.*?)</title>", body, re.I | re.S)
                title = title_m.group(1).strip() if title_m else "none"
                print(f"  [{label}] status={resp.status_code} len={len(body)} title={title!r}", flush=True)

            if "Human Verification" in body or "awsWafCookieDomainList" in body:
                if is_first:
                    print(f"  [{label}] Blocked by AWS WAF", flush=True)
                continue
            if resp.status_code != 200 or len(body) < 500:
                continue

            if WORKING_APPROACH_IDX < 0:
                WORKING_APPROACH_IDX = idx
                print(f"Locked onto working fetch route: {label}", flush=True)
            return body
        except Exception as exc:
            if is_first:
                print(f"  [{label}] Error: {exc}", flush=True)

    return None


def fetch_club_members(session: cffi_requests.Session) -> dict[str, str]:
    members: dict[str, str] = {}
    body = fetch_with_proxy_fallback(session, CLUB_PAGE_URL, is_first=False)
    if not body:
        print("Club page blocked or unavailable - skipping club member import", flush=True)
        return members

    soup = BeautifulSoup(body, "html.parser")
    for link in soup.select('table a[href*="/parkrunner/"]'):
        href = link.get("href", "")
        match = re.search(r"/parkrunner/(\d+)", href)
        if match:
            barcode = f"A{match.group(1)}"
            raw_name = link.get_text(" ", strip=True)
            formatted_name = " ".join(w.capitalize() for w in raw_name.split())
            members[barcode] = formatted_name

    print(f"Found {len(members)} members from club page", flush=True)
    return members
def parse_athlete_stats(html: str) -> tuple[int, int, str | None]:
    soup = BeautifulSoup(html, "html.parser")

    run_count = 0
    for h3 in soup.find_all("h3"):
        match = re.search(r"(\d+)\s*parkruns?\s*total", h3.get_text(" "), re.I)
        if match:
            run_count = int(match.group(1))
            break
    if run_count == 0:
        h2 = soup.select_one("#content h2")
        if h2:
            match = re.search(r"(\d+)\s*parkruns?", h2.get_text(" "), re.I)
            if match:
                run_count = int(match.group(1))

    volunteer_count = 0
    for td in soup.find_all("td"):
        if "Total Credits" in td.get_text(" ", strip=True):
            nxt = td.find_next_sibling("td")
            if nxt:
                digits = re.sub(r"\D", "", nxt.get_text(strip=True))
                if digits:
                    volunteer_count = int(digits)
                    break
    if volunteer_count == 0:
        vol_header = soup.find(id="volunteer-summary")
        if vol_header:
            vol_table = vol_header.find_next("table")
            if vol_table:
                for td in vol_table.select("tfoot td"):
                    digits = re.sub(r"\D", "", td.get_text(strip=True))
                    if digits and int(digits) > 0:
                        volunteer_count = int(digits)

    last_run_date = None
    results_table = soup.select_one("table#results")
    if results_table:
        headers = [th.get_text(strip=True) for th in results_table.find_all("th")]
        date_col = next((i for i, h in enumerate(headers) if re.search(r"run\s*date", h, re.I)), -1)
        first_row = results_table.select_one("tbody tr")
        if date_col >= 0 and first_row:
            cells = [td.get_text(strip=True) for td in first_row.find_all("td")]
            if date_col < len(cells):
                m = re.search(r"(\d{2})/(\d{2})/(\d{4})", cells[date_col])
                if m:
                    last_run_date = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"

    return run_count, volunteer_count, last_run_date


def find_existing_milestone_id(barcode: str) -> tuple[str | None, str]:
    clean = barcode.strip().lower()
    numeric_only = re.sub(r"\D", "", clean)
    primary_handle = f"milestone-{clean}"
    candidates = [primary_handle]
    if numeric_only and f"milestone-{numeric_only}" not in candidates:
        candidates.append(f"milestone-{numeric_only}")

    for handle in candidates:
        query = f"""{{
          metaobjectByHandle(handle: {{ type: "parkrun_milestones", handle: "{handle}" }}) {{ id }}
        }}"""
        res = graphql_request(query)
        if res.get("metaobjectByHandle"):
            return res["metaobjectByHandle"]["id"], handle

    return None, primary_handle


def upsert_milestone(
    barcode: str, name: str, run_count: int, volunteer_count: int, last_run_date: str | None
) -> str:
    existing_id, handle = find_existing_milestone_id(barcode)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    fields = [
        {"key": "member_name", "value": name},
        {"key": "parkrun_barcode", "value": barcode},
        {"key": "run_count", "value": str(run_count)},
        {"key": "volunteer_count", "value": str(volunteer_count)},
        {"key": "last_updated", "value": now},
    ]
    if last_run_date:
        fields.append({"key": "last_run_date", "value": last_run_date})

    if existing_id:
        mutation = """mutation UpdateMilestone($id: ID!, $fields: [MetaobjectFieldInput!]!) {
          metaobjectUpdate(id: $id, metaobject: { fields: $fields }) {
            metaobject { handle } userErrors { field message }
          }
        }"""
        res = graphql_request(mutation, {"id": existing_id, "fields": fields})
        errors = res.get("metaobjectUpdate", {}).get("userErrors", list())
        action = "UPDATED"
    else:
        mutation = """mutation CreateMilestone($handle: String!, $fields: [MetaobjectFieldInput!]!) {
          metaobjectCreate(metaobject: { type: "parkrun_milestones", handle: $handle, fields: $fields }) {
            metaobject { handle } userErrors { field message }
          }
        }"""
        res = graphql_request(mutation, {"handle": handle, "fields": fields})
        errors = res.get("metaobjectCreate", {}).get("userErrors", list())
        action = "CREATED"

    if errors:
        print(f"  Shopify errors for {barcode} ({handle}): {errors}", flush=True)
        return "ERROR"
    return f"{action} ({handle})"


def run_sync() -> None:
    start_time = time.monotonic()
    all_members = fetch_all_signups()

    with cffi_requests.Session(impersonate="chrome124") as session:
        club_members = fetch_club_members(session)
        for bc, cname in club_members.items():
            if bc not in all_members or not all_members[bc]:
                all_members[bc] = cname

        completed = load_checkpoint()
        remaining = [(b, n) for b, n in all_members.items() if b not in completed]
        print(f"Total unique members: {len(all_members)} | Remaining: {len(remaining)}", flush=True)

        if not remaining:
            print("All barcodes already completed! Resetting checkpoint.", flush=True)
            save_checkpoint(set(), finished_cycle=True)
            return

        for idx, (barcode, name) in enumerate(remaining, start=1):
            if time.monotonic() - start_time >= MAX_RUNTIME_SECONDS:
                print(
                    f"Reached 2h 40m limit ({len(completed)}/{len(all_members)} done). Saving checkpoint.",
                    flush=True,
                )
                save_checkpoint(completed, finished_cycle=False)
                return

            numeric_id = re.sub(r"\D", "", barcode)
            profile_url = "".join(["https://www.", "parkrun.com.au", f"/parkrunner/{numeric_id}/"])
            html = fetch_with_proxy_fallback(session, profile_url, is_first=(idx == 1))

            if html:
                run_count, vol_count, last_run_date = parse_athlete_stats(html)
                if run_count > 0 or vol_count > 0 or last_run_date is not None:
                    result_status = upsert_milestone(barcode, name, run_count, vol_count, last_run_date)
                else:
                    result_status = "SKIPPED (parsed 0s)"
                completed.add(barcode)
                print(
                    f"[{len(completed)}/{len(all_members)}] {barcode} ({name}): "
                    f"{run_count} runs, {vol_count} vols, last={last_run_date} -> {result_status}",
                    flush=True,
                )
            else:
                print(f"[{len(completed)}/{len(all_members)}] {barcode} ({name}): FETCH FAILED", flush=True)

            if idx % 25 == 0:
                save_checkpoint(completed, finished_cycle=False)

            time.sleep(random.uniform(3.0, 5.5))

            if idx % 75 == 0:
                print("Taking a 20s breather...", flush=True)
                time.sleep(20)

    print(f"Cycle complete! All {len(all_members)} barcodes processed. Resetting checkpoint.", flush=True)
    save_checkpoint(set(), finished_cycle=True)


run_sync()
