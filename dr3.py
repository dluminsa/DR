#!/usr/bin/env python3
"""
Same fast HIVDR amplified-results collection as dr2.py (requests, no browser),
but parsed with BeautifulSoup instead of hand-rolled regex.

dr2.py's regex approach needed two workarounds that BeautifulSoup gets for
free, because it runs the real HTML5 tree-construction algorithm instead of
matching text patterns:
- The listing page's #patientTable is never actually closed with </table> in
  the server's HTML (browsers/BS4 auto-close it; a regex has to be told to
  anchor on </tbody> instead).
- The listing <thead> has commented-out <th> columns (<!-- <th>Hub</th> -->)
  that BS4 treats as comment nodes (invisible to find_all), whereas a naive
  regex matches them anyway and misaligns every column.

See dr2.py's docstring for the underlying site-behaviour notes (login is a
plain form POST, the listing embeds every row in one response, and each
patientProfile page already contains the DR mutation table / social profile /
IAC history without any extra "expand" request).
"""

import csv
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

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

MUTATION_RE = re.compile(r"[A-Z][0-9]{2,3}[A-Z]")
PERCENT_RE = re.compile(r"\(\s*\d+(?:\.\d+)?%\s*\)")
RESISTANCE_CLASS_RE = re.compile(r"RESISTANCE TO\s*:?\s*(INSTI|NNRTI|NRTI|PI)")
PROFILE_ID_HREF_RE = re.compile(r"patientProfile\?id=\d+")
BARRIER_ID_RE = re.compile(r"^barrier(\d+)__\d+$")


def make_soup(markup: str) -> BeautifulSoup:
    return BeautifulSoup(markup, "lxml")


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

    soup = make_soup(response.text)
    table = soup.find("table", id="patientTable")
    if table is None:
        return [], []

    headers = []
    thead = table.find("thead")
    if thead is not None:
        headers = [th.get_text(" ", strip=True) for th in thead.find_all("th")]

    tbody = table.find("tbody")
    if tbody is None:
        return headers, []

    records = []
    for row in tbody.find_all("tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td")]
        if not cells:
            continue

        link = row.find("a", href=PROFILE_ID_HREF_RE)
        profile_url = urljoin(LISTING_URL, link["href"]) if link else ""

        records.append({"cells": cells, "profile_url": profile_url})

    print(f"Found {len(records)} amplified result row(s) to process.")
    return headers, records


def extract_dr_mutations(profile_html: str) -> tuple[dict[str, str], int]:
    soup = make_soup(profile_html)
    button_count = len(soup.find_all("button", class_="dr-result-btn"))

    raw_results = {dr_class: [] for dr_class in DR_CLASSES}
    for table in soup.find_all("table", class_="drTable"):
        current_class = None
        for row in table.find_all("tr"):
            for cell in row.find_all("td"):
                text = cell.get_text(" ", strip=True)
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
    soup = make_soup(profile_html)
    container = soup.find(id="socialProfileDiv")
    if container is None:
        return "NO DATA"

    entries = []
    for element in container.find_all(attrs={"profiledata": True}):
        text = re.sub(r"\s+", " ", element.get("profiledata", "")).strip()
        if text:
            entries.append(text)

    return " || ".join(entries) if entries else "NO DATA"


def clean_shortened_text(element) -> str:
    if element is None:
        return ""
    clone = BeautifulSoup(str(element), "lxml")
    for junk in clone.find_all(class_=["morelink", "moreellipses"]):
        junk.decompose()
    return re.sub(r"\s+", " ", clone.get_text(" ")).strip()


def extract_iac_profile(profile_html: str) -> str:
    soup = make_soup(profile_html)

    entries = []
    for barrier_div in soup.find_all(id=BARRIER_ID_RE):
        iac_id = BARRIER_ID_RE.match(barrier_div["id"]).group(1)
        action_div = soup.find(id=re.compile(rf"^action{iac_id}__\d+$"))

        # The IAC Date and Score cells share the same "editIAC {id}" class
        # token and have no other distinguishing attribute; in document order
        # the date cell comes first (above the barrier/action cells) and the
        # score cell second.
        editiac_divs = [
            div
            for div in soup.find_all("div", class_="editIAC")
            if iac_id in (div.get("class") or [])
        ]
        date_div = editiac_divs[0] if len(editiac_divs) > 0 else None
        score_div = editiac_divs[1] if len(editiac_divs) > 1 else None

        entries.append(
            {
                "date": date_div.get_text(" ", strip=True) if date_div else "",
                "barrier": clean_shortened_text(barrier_div),
                "action": clean_shortened_text(action_div),
                "score": score_div.get_text(" ", strip=True) if score_div else "",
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
