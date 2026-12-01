import json
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

SHOPIFY_ACCESS_TOKEN = os.environ["SHOPIFY_ACCESS_TOKEN"].strip()
SHOPIFY_STORE = "coogee-run-club"
GRAPHQL_URL = "https://" + SHOPIFY_STORE + ".myshopify.com" + "/admin/api/2026-07/graphql.json"
PARKRUN_BASE_URL = "https://www." + "parkrun.com.au" + "/parkrunner/{}/"

CHECKPOINT_FILE = Path("checkpoint.json")
MAX_RUNTIME_SECONDS = 160 * 60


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
        timeout=30,
    )
    resp.raise_for_status()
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
                barcodes[barcode.strip()] = name.strip()
            cursor = edge["cursor"]

        has_next = data["metaobjects"]["pageInfo"]["hasNextPage"]

    print(f"Found {len(barcodes)} unique barcodes from parkrun_signup metaobjects", flush=True)
    return barcodes


def parse_athlete_stats(html: str) -> tuple[int, int, str | None]:
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)

    runs_match = re.search(r"(\d+)\s+(?:parkruns?\s+total|finishes)", text, re.IGNORECASE)
    run_count = int(runs_match.group(1)) if runs_match else 0

    vol_count = 0
    vol_heading = soup.find(["h2", "h3"], string=re.compile(r"Volunteer", re.I))
    if vol_heading:
        vol_table = vol_heading.find_next("table")
        if vol_table:
            total_row = vol_table.find(string=re.compile(r"Total\s+Credits", re.I))
            if total_row and total_row.parent:
                nums = re.findall(r"\d+", total_row.parent.parent.get_text(" "))
                if nums:
                    vol_count = int(nums[-1])
            if vol_count == 0:
                nums = re.findall(r"\b\d+\b", vol_table.get_text(" "))
                if nums:
                    vol_count = int(nums[-1])

    last_run_date = None
    first_table = soup.find("table")
    if first_table:
        date_match = re.search(r"\b(\d{2})/(\d{2})/(\d{4})\b", first_table.get_text(" "))
        if date_match:
            day, month, year = date_match.groups()
            last_run_date = f"{year}-{month}-{day}"

    return run_count, vol_count, last_run_date


def fetch_parkrun_profile(
    session: cffi_requests.Session, barcode: str
) -> tuple[int, int, str | None] | None:
    numeric_id = re.sub(r"\D", "", barcode)
    if not numeric_id:
        return None

    url = PARKRUN_BASE_URL.format(numeric_id)
    for attempt in range(1, 4):
        try:
            resp = session.get(url, timeout=25)
            if resp.status_code == 200:
                return parse_athlete_stats(resp.text)
            if resp.status_code == 404:
                print(f"  [{barcode}] Not found (404)", flush=True)
                return (0, 0, None)
            if resp.status_code in (403, 429):
                wait_sec = 45 * attempt
                print(f"  [{barcode}] Rate-limited ({resp.status_code}), backing off {wait_sec}s...", flush=True)
                time.sleep(wait_sec)
            else:
                print(f"  [{barcode}] Unexpected HTTP {resp.status_code}", flush=True)
                return None
        except Exception as exc:
            print(f"  [{barcode}] Attempt {attempt} error: {exc}", flush=True)
            time.sleep(10 * attempt)

    return None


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


def main() -> None:
    start_time = time.monotonic()
    signups = fetch_all_signups()
    completed = load_checkpoint()

    remaining = [(b, n) for b, n in signups.items() if b not in completed]
    print(f"Already completed: {len(completed)} | Remaining this cycle: {len(remaining)}", flush=True)

    if not remaining:
        print("All barcodes already completed! Resetting checkpoint for next cycle.", flush=True)
        save_checkpoint(set(), finished_cycle=True)
        return

    with cffi_requests.Session(impersonate="chrome124") as session:
        for idx, (barcode, name) in enumerate(remaining, start=1):
            if time.monotonic() - start_time >= MAX_RUNTIME_SECONDS:
                print(
                    f"Reached 2h 40m limit ({len(completed)}/{len(signups)} done). Saving checkpoint.",
                    flush=True,
                )
                save_checkpoint(completed, finished_cycle=False)
                return

            stats = fetch_parkrun_profile(session, barcode)
            if stats is not None:
                run_count, vol_count, last_run_date = stats
                if run_count > 0 or vol_count > 0 or last_run_date is not None:
                    result_status = upsert_milestone(barcode, name, run_count, vol_count, last_run_date)
                else:
                    result_status = "SKIPPED (parsed 0s)"
                completed.add(barcode)
                print(
                    f"[{len(completed)}/{len(signups)}] {barcode} ({name}): "
                    f"{run_count} runs, {vol_count} vols, last={last_run_date} -> {result_status}",
                    flush=True,
                )

            if idx % 25 == 0:
                save_checkpoint(completed, finished_cycle=False)

            time.sleep(random.uniform(4.5, 7.5))

            if idx % 75 == 0:
                print("Taking a 25s breather...", flush=True)
                time.sleep(25)

    print(f"Cycle complete! All {len(signups)} barcodes processed. Resetting checkpoint.", flush=True)
    save_checkpoint(set(), finished_cycle=True)


main()
# End of script
