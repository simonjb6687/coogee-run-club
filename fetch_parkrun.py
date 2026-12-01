def main() -> None:
    test_members = [
        ("A10503901", "Test Runner 1"),
        ("A3559073", "Test Runner 2"),
    ]

    with cffi_requests.Session(impersonate="chrome124") as session:
        for barcode, name in test_members:
            numeric_id = re.sub(r"\D", "", barcode)
            url = PARKRUN_BASE_URL.format(numeric_id)
            resp = session.get(url, timeout=25)
            print(f"[{barcode}] URL: {url}", flush=True)
            print(f"[{barcode}] HTTP Status: {resp.status_code}", flush=True)
            print(f"[{barcode}] Page snippet: {resp.text[:300]!r}", flush=True)

            if resp.status_code == 200:
                run_count, vol_count, last_run_date = parse_athlete_stats(resp.text)
                print(
                    f"[{barcode}] Parsed -> runs={run_count}, vols={vol_count}, last={last_run_date}",
                    flush=True,
                )
