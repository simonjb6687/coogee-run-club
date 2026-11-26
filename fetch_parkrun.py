import os
import random
import re
import time
from datetime import datetime, timezone
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests

SHOPIFY_ACCESS_TOKEN = os.environ["SHOPIFY_ACCESS_TOKEN"].strip()
# Strips accidental https:// or .myshopify.com if present in the secret
RAW_STORE = os.environ.get("SHOPIFY_STORE", "coogee-run-club").strip()
SHOPIFY_STORE = re.sub(r"^https?://|\.myshopify\.com.*$", "", RAW_STORE)
GRAPHQL_URL = f"https://{SHOPIFY_STORE}://"
PARKRUN_BASE_URL = "https://parkrun.com.au{}/"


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

    print(f"Found {len(barcodes)} unique barcodes from parkrun_signup metaobjects")
    return barcodes


def parse_athlete_stats(html: str) -> tuple[int, int, str | None]:
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)

    # 1. Total runs (e.g., "142 parkruns total")
    runs_match = re.search(r"(\d+)\s+parkruns?\s+total", text, re.IGNORECASE)
    run_count = int(runs_match.group(1)) if runs_match else 0

    # 2. Volunteer credits
    vol_count = 0
    vol_heading = soup.find(["h2", "h3"], string=re.compile(r"Volunteer", re.I))
    if vol_heading:
        vol_table = vol_heading.find_next("table")
        if vol_table:
            # Look for "Total Credits" row or the last integer in the volunteer summary table
            total_row = vol_table.find(string=re.compile(r"Total\s+Credits", re.I))
            if total_row and total_row.parent:
                nums = re.findall(r"\d+", total_row.parent.parent.get_text(" "))
                if nums:
                    vol_count = int(nums[-1])
            if vol_count == 0:
                nums = re.findall(r"\b\d+\b", vol_table.get_text(" "))
                if nums:
                    vol_count = int(nums[-1])

    # 3. Most recent run date (DD/MM/YYYY -> YYYY-MM-DD)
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
                print(f"  [{barcode}] Not found (404)")
                return None
            if resp.status_code in (403, 429):
                wait_sec = 45 * attempt
                print(f"  [{barcode}] Rate-limited ({resp.status_code}), backing off {wait_sec}s...")
                time.sleep(wait_sec)
            else:
                print(f"  [{barcode}] Unexpected HTTP {resp.status_code}")
                return None
        except Exception as exc:
            print(f"  [{barcode}] Attempt {attempt} error: {exc}")
            time.sleep(10 * attempt)

    return None


def upsert_milestone(
    barcode: str, name: str, run_count: int, volunteer_count: int, last_run_date: str | None
) -> None:
    handle = f"milestone-{barcode.lower()}"
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    check_query = f"""{{
      metaobjectByHandle(handle: {{ type: "parkrun_milestones", handle: "{handle}" }}) {{ id }}
    }}"""
    existing = graphql_request(check_query)

    fields = [
        {"key": "member_name", "value": name},
        {"key": "parkrun_barcode", "value": barcode},
        {"key": "run_count", "value": str(run_count)},
        {"key": "volunteer_count", "value": str(volunteer_count)},
        {"key": "last_updated", "value": now},
    ]
    if last_run_date:
        fields.append({"key": "last_run_date", "value": last_run_date})

    if existing.get("metaobjectByHandle"):
        mutation = """mutation UpdateMilestone($id: ID!, $fields: [MetaobjectFieldInput!]!) {
          metaobjectUpdate(id: $id, metaobject: { fields: $fields }) {
            metaobject { handle } userErrors { field message }
          }
        }"""
        res = graphql_request(
            mutation, {"id": existing["metaobjectByHandle"]["id"], "fields": fields}
        )
        errors = res.get("metaobjectUpdate", {}).get("userErrors", [])
    else:
        mutation = """mutation CreateMilestone($handle: String!, $fields: [MetaobjectFieldInput!]!) {
          metaobjectCreate(metaobject: { type: "parkrun_milestones", handle: $handle, fields: $fields }) {
            metaobject { handle } userErrors { field message }
          }
        }"""
        res = graphql_request(mutation, {"handle": handle, "fields": fields})
        errors = res.get("metaobjectCreate", {}).get("userErrors", [])

    if errors:
        print(f"  Shopify errors for {barcode}: {errors}")


def main() -> None:
    signups = fetch_all_signups()
    items = list(signups.items())

    with cffi_requests.Session(impersonate="chrome124") as session:
        for idx, (barcode, name) in enumerate(items, start=1):
            stats = fetch_parkrun_profile(session, barcode)
            if stats is not None:
                run_count, vol_count, last_run_date = stats
                upsert_milestone(barcode, name, run_count, vol_count, last_run_date)
                print(
                    f"[{idx}/{len(items)}] {barcode} ({name}): "
                    f"{run_count} runs, {vol_count} vols, last={last_run_date}"
                )

            # Slow, polite pacing (~6–10s per member = ~70–85 mins for 550 members)
            time.sleep(random.uniform(6.0, 10.0))

            # Extra 30-second breather every 75 requests
            if idx % 75 == 0:
                print("Taking a 30s breather...")
                time.sleep(30)


if __name__ == "__main__":
    main()
