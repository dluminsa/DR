#!/usr/bin/env python3
"""
Fast HIVDR amplified-results collection using the requests library (no browser).
Replicates dr.py's output using plain HTTP + regex-based HTML extraction.

Discovery notes (see drcopy.py / drcopy_network_log.jsonl):
- Login is a plain form POST to userAuth/loginProcess.php (fields: username,
  password, submit=Login), session tracked via a normal PHP cookie.
- The "amplified" results listing (drResults/drResults?filter=amplified) embeds
  every row directly in the HTML on the very first request - dynatable's
  per-page selector / next-page link only page through data that is already
  fully present in the DOM, so a single GET returns the complete dataset.
  No pagination requests are needed here.
- Each patientProfile page already contains the DR mutation table(s), the
  social profile note, and the IAC session history directly in its HTML - the
  "expand" button just toggles CSS visibility client-side, it does not fetch
  anything. So one GET per patient is enough.
"""

import csv
import html
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests

BASE_URL = "https://hivdr.cphluganda.org"
LOGIN_PAGE_URL = f"{BASE_URL}/userAuth/login"
LOGIN_POST_URL = f"{BASE_URL}/userAuth/loginProcess.php"
LISTING_URL = f"{BASE_URL}/drResults/drResults?filter=amplified"
USERNAME = "dluminsa@idi.co.ug"
PASSWORD = "M184V-K65R"

OUTPUT_DIR = r"C:\Users\Desire Luminsa\Desktop\PROJECT CENTCOM\EXTRACTS\DR"
OUTPUT_CSV = str(Path(OUTPUT_DIR) / "amplified_results.csv")
DEBUG_DIR = "debug_profiles"
DR_CLASSES = ["INSTI", "NNRTI", "NRTI", "PI"]
REQUEST_TIMEOUT = 30
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

TAG_RE = re.compile(r"<[^>]+>")
MUTATION_RE = re.compile(r"[A-Z][0-9]{2,3}[A-Z]")
PERCENT_RE = re.compile(r"\(\s*\d+(?:\.\d+)?%\s*\)")
RESISTANCE_CLASS_RE = re.compile(r"RESISTANCE TO\s*:?\s*(INSTI|NNRTI|NRTI|PI)")
MORE_ELLIPSES_RE = re.compile(r'<span class="moreellipses"[^>]*>.*?</span>', re.DOTALL)
MORE_LINK_RE = re.compile(r'<a[^>]*class="[^"]*morelink[^"]*"[^>]*>.*?</a>', re.DOTALL)

IAC_BARRIER_RE = re.compile(r'<div[^>]*\bid="barrier(\d+)__\d+"[^>]*>(.*?)</div>', re.DOTALL)
IAC_ACTION_RE = re.compile(r'<div[^>]*\bid="action(\d+)__\d+"[^>]*>(.*?)</div>', re.DOTALL)
IAC_EDITIAC_RE = re.compile(r'<div[^>]*\bclass="[^"]*\beditIAC\s+(\d+)\b[^"]*"[^>]*>(.*?)</div>', re.DOTALL)


def strip_tags(fragment: str) -> str:
    text = TAG_RE.sub(" ", fragment or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def strip_shorten_helpers(fragment: str) -> str:
    without_ellipses = MORE_ELLIPSES_RE.sub("", fragment or "")
    without_link = MORE_LINK_RE.sub("", without_ellipses)
    return strip_tags(without_link)


def clean_mutations(value: str) -> str:
    without_percentages = re.sub(r"\(\s*\d+(?:\.\d+)?%\s*\)", "", value)
    mutations = []
    seen = set()
    for mutation in re.split(r"[,;\n]+", without_percentages):
        cleaned = mutation.strip()
        if not cleaned or cleaned.lower().startswith("none") or cleaned in seen:
            continue
        mutations.append(cleaned)
        seen.add(cleaned)
    return ",".join(mutations)


def get_patient_id(profile_url: str) -> str:
    query = parse_qs(urlparse(profile_url).query)
    return query.get("id", [""])[0]


def login(session: requests.Session) -> None:
    print("Logging in to HIVDR...")
    session.headers.update({"User-Agent": USER_AGENT})
    session.get(LOGIN_PAGE_URL, timeout=REQUEST_TIMEOUT)

    response = session.post(
        LOGIN_POST_URL,
        data={"username": USERNAME, "password": PASSWORD, "submit": "Login"},
        headers={"Referer": LOGIN_PAGE_URL, "Origin": BASE_URL},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()

    if 'name="password"' in response.text or "loginProcess.php" in response.url:
        raise RuntimeError("HIVDR login failed - check username/password.")

    print("Logged in successfully.")


def fetch_listing_records(session: requests.Session) -> tuple[list[str], list[dict[str, str | list[str]]]]:
    print("Fetching amplified results listing...")
    response = session.get(LISTING_URL, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    # The server never emits a closing </table> tag for #patientTable (browsers
    # auto-close it during DOM parsing, but there's nothing to match in the raw
    # HTML text). There is exactly one <thead>/<tbody> pair on the page though,
    # so anchor on those instead of the unclosed <table>.
    table_start = re.search(r'<table[^>]*id="patientTable"[^>]*>', response.text)
    if not table_start:
        return [], []
    # Strip HTML comments first: the source has commented-out <th>/<td> columns
    # (e.g. "<!-- <th>Hub</th> -->") that a real browser's DOM never exposes,
    # but a naive regex would happily match anyway and misalign the columns.
    table_html = re.sub(r"<!--.*?-->", "", response.text[table_start.end():], flags=re.DOTALL)

    headers = []
    thead_match = re.search(r"<thead>(.*?)</thead>", table_html, re.DOTALL)
    if thead_match:
        headers = [
            strip_tags(cell)
            for cell in re.findall(r"<th[^>]*>(.*?)</th>", thead_match.group(1), re.DOTALL)
        ]

    tbody_match = re.search(r"<tbody>(.*?)</tbody>", table_html, re.DOTALL)
    if not tbody_match:
        return headers, []
    rows_html = tbody_match.group(1)

    records = []
    for row_match in re.finditer(r"<tr[^>]*>(.*?)</tr>", rows_html, re.DOTALL):
        row_html = row_match.group(1)
        cells = [strip_tags(cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row_html, re.DOTALL)]
        if not cells:
            continue

        href_match = re.search(r'href="([^"]*patientProfile\?id=\d+[^"]*)"', row_html)
        profile_url = urljoin(LISTING_URL, href_match.group(1)) if href_match else ""

        records.append({"cells": cells, "profile_url": profile_url})

    print(f"Found {len(records)} amplified result row(s) to process.")
    return headers, records


def extract_dr_mutations(profile_html: str) -> tuple[dict[str, str], int]:
    button_count = len(re.findall(r'class="[^"]*\bdr-result-btn\b[^"]*"', profile_html))

    raw_results = {dr_class: [] for dr_class in DR_CLASSES}
    for table_match in re.finditer(
        r'<table[^>]*class="[^"]*\bdrTable\b[^"]*"[^>]*>(.*?)</table>', profile_html, re.DOTALL
    ):
        table_html = table_match.group(1)
        current_class = None
        for row_match in re.finditer(r"<tr[^>]*>(.*?)</tr>", table_html, re.DOTALL):
            row_html = row_match.group(1)
            for cell_html in re.findall(r"<td[^>]*>(.*?)</td>", row_html, re.DOTALL):
                text = strip_tags(cell_html)
                upper_text = text.upper()

                class_match = RESISTANCE_CLASS_RE.search(upper_text)
                if class_match:
                    current_class = class_match.group(1)
                    continue

                if (
                    current_class
                    and MUTATION_RE.search(upper_text)
                    and PERCENT_RE.search(text)
                    and text not in raw_results[current_class]
                ):
                    raw_results[current_class].append(text)

    dr_mutations = {
        dr_class: clean_mutations(",".join(raw_results[dr_class])) for dr_class in DR_CLASSES
    }
    return dr_mutations, button_count


def extract_social_profile(profile_html: str) -> str:
    # The live markup actually writes this attribute as "profileData" (camelCase),
    # not the all-lowercase "profiledata" - match case-insensitively so both (and
    # any other casing) are caught, since HTML attribute names are case-insensitive.
    entries = []
    for match in re.finditer(r'profiledata="([^"]*)"', profile_html, re.IGNORECASE):
        text = re.sub(r"\s+", " ", html.unescape(match.group(1))).strip()
        if text:
            entries.append(text)

    return " || ".join(entries) if entries else "NO DATA"


def extract_iac_profile(profile_html: str) -> str:
    barrier_by_id = {m.group(1): m.group(2) for m in IAC_BARRIER_RE.finditer(profile_html)}
    action_by_id = {m.group(1): m.group(2) for m in IAC_ACTION_RE.finditer(profile_html)}

    # The IAC Date and Score cells share the same "editIAC {id}" class token and
    # have no other distinguishing attribute; in document order the date cell
    # comes first (before the barrier/action cells) and the score cell second.
    date_by_id: dict[str, str] = {}
    score_by_id: dict[str, str] = {}
    seen_count: dict[str, int] = {}
    for match in IAC_EDITIAC_RE.finditer(profile_html):
        iac_id, content = match.group(1), match.group(2)
        seen_count[iac_id] = seen_count.get(iac_id, 0) + 1
        if seen_count[iac_id] == 1:
            date_by_id[iac_id] = content
        elif seen_count[iac_id] == 2:
            score_by_id[iac_id] = content

    entries = []
    for iac_id in barrier_by_id:
        entries.append(
            {
                "date": strip_tags(date_by_id.get(iac_id, "")),
                "barrier": strip_shorten_helpers(barrier_by_id.get(iac_id, "")),
                "action": strip_shorten_helpers(action_by_id.get(iac_id, "")),
                "score": strip_tags(score_by_id.get(iac_id, "")),
            }
        )

    if not entries:
        return "NO DATA"

    return " || ".join(
        f"IAC Date: {entry['date']}; Barriers: {entry['barrier']}; "
        f"Action: {entry['action']}; Score: {entry['score']}"
        for entry in entries
    )


def save_profile_debug_dump(profile_html: str, patient_id: str) -> None:
    debug_path = Path(DEBUG_DIR)
    debug_path.mkdir(exist_ok=True)
    name = patient_id or "unknown_patient"
    (debug_path / f"{name}_profile.html").write_text(profile_html, encoding="utf-8")


def add_profile_details(session: requests.Session, records: list[dict[str, str | list[str]]]) -> None:
    total = len(records)
    for index, record in enumerate(records, start=1):
        profile_url = str(record.get("profile_url") or "")
        record["patient_id"] = get_patient_id(profile_url)
        for dr_class in DR_CLASSES:
            record[dr_class] = ""
        record["Social Profile"] = "NO DATA"
        record["IAC Profile"] = "NO DATA"

        if not profile_url:
            record["expanded_dr_results"] = "0"
            print(f"[{index}/{total}] Skipped: no Profile link found")
            continue

        print(f"[{index}/{total}] Processing patient {record['patient_id']}...")
        response = session.get(profile_url, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        profile_html = response.text

        dr_mutations, button_count = extract_dr_mutations(profile_html)
        record["expanded_dr_results"] = str(button_count)
        record.update(dr_mutations)
        record["Social Profile"] = extract_social_profile(profile_html)
        record["IAC Profile"] = extract_iac_profile(profile_html)

        if not any(dr_mutations.values()):
            save_profile_debug_dump(profile_html, str(record.get("patient_id") or ""))


def save_records_to_csv(
    headers: list[str],
    records: list[dict[str, str | list[str]]],
    output_path: str,
) -> None:
    output_headers = headers + ["Profile URL", "Patient ID", *DR_CLASSES, "Social Profile", "IAC Profile"]

    with open(output_path, "w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(output_headers)

        for record in records:
            cells = list(record.get("cells") or [])
            profile_url = str(record.get("profile_url") or "")
            patient_id = str(record.get("patient_id") or "")
            dr_mutations = [str(record.get(dr_class) or "") for dr_class in DR_CLASSES]
            social_profile = str(record.get("Social Profile") or "NO DATA")
            iac_profile = str(record.get("IAC Profile") or "NO DATA")
            writer.writerow(
                cells + [profile_url, patient_id, *dr_mutations, social_profile, iac_profile]
            )

    print(f"Saved {len(records)} total rows to {output_path}")


def collect_amplified_results(output_path: str) -> None:
    start_time = datetime.now()
    start_counter = time.perf_counter()
    print(f"Started: {start_time:%Y-%m-%d %H:%M:%S}")

    with requests.Session() as session:
        login(session)
        headers, records = fetch_listing_records(session)
        add_profile_details(session, records)

    Path(OUTPUT_DIR).mkdir(parents=True, exist_ok=True)
    save_records_to_csv(headers, records, output_path)

    finish_time = datetime.now()
    elapsed_seconds = time.perf_counter() - start_counter
    print(f"Finished: {finish_time:%Y-%m-%d %H:%M:%S}")
    print(f"Time spent: {elapsed_seconds:.1f} seconds")
    print(f"Done. Processed {len(records)} amplified result row(s).")


if __name__ == "__main__":
    collect_amplified_results(OUTPUT_CSV)
