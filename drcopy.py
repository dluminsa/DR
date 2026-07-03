#!/usr/bin/env python3
"""
Same flow as dr.py, with network requests/responses logged for selector/API
discovery (mirrors pendingcopy.py). Used to figure out whether dr.py's
Playwright automation can be replaced by a plain `requests` version (dr2.py),
the way pendingcopy.py -> pending2.py did for the IRRDS pending scraper.

No Streamlit here, unlike the pending* scripts - dr.py is a plain script and
so is this one.
"""

import csv
import json
import re
import sys
import traceback
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import Playwright, TimeoutError as PlaywrightTimeoutError, sync_playwright


LOGIN_URL = "https://hivdr.cphluganda.org/userAuth/login"
USERNAME = "dluminsa@idi.co.ug"
PASSWORD = "M184V-K65R"
PER_PAGE_SELECT = "body > div.container-fluid > span.dynatable-per-page > select"
TABLE_SELECTOR = "table"
NEXT_PAGE_SELECTOR = "a.dynatable-page-next"
PROFILE_LINK_SELECTOR = "a.viewPatient, a[href*='patientProfile']"
DR_RESULT_BUTTON_SELECTOR = "button.dr-result-btn[id^='expand__']"
OUTPUT_DIR = r"C:\Users\Desire Luminsa\Desktop\PROJECT CENTCOM\EXTRACTS\DR"
TEST_OUTPUT_CSV = str(Path(OUTPUT_DIR) / "drcopy_first_12.csv")
TEST_ROW_LIMIT = 12
DEBUG_DIR = "debug_profiles"
DR_CLASSES = ["INSTI", "NNRTI", "NRTI", "PI"]

NETWORK_LOG_FILE = Path("drcopy_network_log.jsonl")
MAX_RESPONSE_BODY_CHARS = 20000
NETWORK_HOST = "hivdr.cphluganda.org"
STATIC_EXTENSIONS = (
    ".css", ".js", ".png", ".jpg", ".jpeg", ".gif", ".svg",
    ".woff", ".woff2", ".ttf", ".eot", ".ico", ".map",
)
SENSITIVE_HEADERS = {
    "authorization",
    "cookie",
    "set-cookie",
    "x-csrf-token",
    "x-xsrf-token",
}
SENSITIVE_BODY_KEYS = {
    "password",
    "pwd",
    "token",
    "accesstoken",
    "refreshtoken",
}


# ---------------------------------------------------------------------------
# Network logging (mirrors pendingcopy.py, adapted for the sync Playwright API)
# ---------------------------------------------------------------------------

def should_log_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.netloc.lower() != NETWORK_HOST:
        return False

    path_lower = parsed.path.lower()
    return not path_lower.endswith(STATIC_EXTENSIONS)


def cleaned_headers(headers: dict) -> dict:
    return {
        key: "[REDACTED]" if key.lower() in SENSITIVE_HEADERS else value
        for key, value in headers.items()
    }


def cleaned_post_data(url: str, post_data: str | None):
    if not post_data:
        return None
    if "userauth/login" in url.lower():
        return "[REDACTED]"

    try:
        data = json.loads(post_data)
    except json.JSONDecodeError:
        return post_data

    def redact(value):
        if isinstance(value, dict):
            return {
                key: "[REDACTED]" if key.lower() in SENSITIVE_BODY_KEYS else redact(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [redact(item) for item in value]
        return value

    return json.dumps(redact(data), ensure_ascii=True)


def cleaned_response_body(url: str, body: str | None):
    if not body:
        return None
    if "userauth/login" in url.lower():
        return "[REDACTED]"
    if len(body) > MAX_RESPONSE_BODY_CHARS:
        return body[:MAX_RESPONSE_BODY_CHARS] + "...[TRUNCATED]"
    return body


def append_network_log(event: dict) -> None:
    with NETWORK_LOG_FILE.open("a", encoding="utf-8") as log_file:
        log_file.write(json.dumps(event, ensure_ascii=True) + "\n")


def append_failure_log(error: Exception) -> None:
    event = {
        "event": "failure",
        "error_type": type(error).__name__,
        "error": str(error),
        "traceback": traceback.format_exc(),
    }
    print("\n[FAILURE]", flush=True)
    print(f"{event['error_type']}: {event['error']}", flush=True)
    append_network_log(event)


def append_debug_log(message: str, data: dict | None = None) -> None:
    event = {
        "event": "debug",
        "message": message,
        "data": data or {},
    }
    print(f"\n[DEBUG] {message}", flush=True)
    if data:
        print(json.dumps(data, ensure_ascii=True), flush=True)
    append_network_log(event)


def install_network_logger(page) -> None:
    def log_request(request):
        if not should_log_url(request.url):
            return

        event = {
            "event": "request",
            "method": request.method,
            "url": request.url,
            "resource_type": request.resource_type,
            "headers": cleaned_headers(request.headers),
            "post_data": cleaned_post_data(request.url, request.post_data),
        }
        print("\n[NETWORK REQUEST]", flush=True)
        print(f"{request.method} {request.url}", flush=True)
        if event["post_data"]:
            print(f"post_data={event['post_data']}", flush=True)
        append_network_log(event)

    def log_response(response):
        if not should_log_url(response.url):
            return

        content_type = response.headers.get("content-type", "")
        body = None
        if (
            "application/json" in content_type
            or "text/html" in content_type
            or "text/plain" in content_type
        ):
            try:
                body = cleaned_response_body(response.url, response.text())
            except Exception as exc:
                body = f"[COULD NOT READ BODY: {exc}]"

        event = {
            "event": "response",
            "status": response.status,
            "url": response.url,
            "headers": cleaned_headers(response.headers),
            "content_type": content_type,
            "body": body,
        }
        print("\n[NETWORK RESPONSE]", flush=True)
        print(f"{response.status} {response.url}", flush=True)
        print(f"content_type={content_type}", flush=True)
        if body:
            print(f"body={body[:500]}", flush=True)
        append_network_log(event)

    page.on("request", log_request)
    page.on("response", log_response)


# ---------------------------------------------------------------------------
# Scraping logic (identical to dr.py)
# ---------------------------------------------------------------------------

def dismiss_dialog(dialog):
    dialog.dismiss()


def get_patient_id(profile_url: str) -> str:
    query = parse_qs(urlparse(profile_url).query)
    return query.get("id", [""])[0]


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


def get_table_headers(page) -> list[str]:
    table = page.locator(TABLE_SELECTOR).first
    table.wait_for(state="visible")

    headers = table.locator("thead tr th").all_inner_texts()
    if headers:
        return [header.strip() for header in headers]

    rows = get_current_table_records(page)
    first_row = rows[0]["cells"] if rows else []
    return [f"Column {index + 1}" for index in range(len(first_row))]


def get_current_table_records(page) -> list[dict[str, str | list[str]]]:
    table = page.locator(TABLE_SELECTOR).first
    table.wait_for(state="visible")

    return table.locator("tbody tr").evaluate_all(
        """
        rows => rows
            .map(row => {
                const profileLink = row.querySelector("a.viewPatient, a[href*='patientProfile']");
                return {
                    cells: Array.from(row.querySelectorAll("td")).map(cell => cell.innerText.trim()),
                    profile_url: profileLink ? profileLink.href : "",
                };
            })
            .filter(row => row.cells.length > 0)
        """
    )


def collect_first_table_rows(
    page,
    row_limit: int,
) -> tuple[list[str], list[dict[str, str | list[str]]]]:
    headers = get_table_headers(page)
    records = get_current_table_records(page)[:row_limit]
    print(f"Collected first {len(records)} rows for testing")
    return headers, records


def expand_profile_dr_results(page, profile_url: str) -> int:
    page.goto(profile_url)
    page.wait_for_load_state("networkidle")

    buttons = page.locator(DR_RESULT_BUTTON_SELECTOR)
    try:
        buttons.first.wait_for(state="visible", timeout=5000)
    except PlaywrightTimeoutError:
        return 0

    button_count = buttons.count()
    for index in range(button_count):
        button = buttons.nth(index)
        if button.is_visible():
            button.click()

    page.wait_for_load_state("networkidle")
    try:
        page.get_by_text(re.compile(r"HIV\s*DR\s+Mutations?", re.IGNORECASE)).first.wait_for(timeout=5000)
    except PlaywrightTimeoutError:
        page.wait_for_timeout(1000)

    return button_count


def extract_dr_mutations(page) -> dict[str, str]:
    raw_results = page.evaluate(
        """
        () => {
            const drClasses = ["INSTI", "NNRTI", "NRTI", "PI"];

            const textOf = element => (element && element.innerText ? element.innerText.trim() : "");
            const normalize = text => (text || "").replace(/\\s+/g, " ").trim().toUpperCase();

            const classFromText = text => {
                const normalized = normalize(text);
                const resistanceMatch = normalized.match(
                    /(?:^|[^A-Z0-9])RESISTANCE TO\\s*:\\s*(INSTI|NNRTI|NRTI|PI)(?:[^A-Z0-9]|$)/
                );
                if (resistanceMatch) {
                    return resistanceMatch[1];
                }

                for (const drClass of ["NNRTI", "INSTI", "NRTI", "PI"]) {
                    const exactClass = new RegExp(`(?:^|[^A-Z0-9])${drClass}(?:[^A-Z0-9]|$)`);
                    if (exactClass.test(normalized)) {
                        return drClass;
                    }
                }

                return "";
            };

            const looksLikeMutationValue = value => {
                const text = normalize(value);
                return /[A-Z][0-9]{2,3}[A-Z]/.test(text) && /\\(\\s*\\d+(\\.\\d+)?%\\s*\\)/.test(text);
            };

            const nearestClassBeforeCell = cell => {
                let sibling = cell.previousElementSibling;
                while (sibling) {
                    const drugClass = classFromText(textOf(sibling));
                    if (drugClass) {
                        return drugClass;
                    }
                    sibling = sibling.previousElementSibling;
                }

                return "";
            };

            const nearestClassFromPreviousRows = cell => {
                let row = cell.closest("tr")?.previousElementSibling;
                let checks = 0;
                while (row && checks < 6) {
                    const rowCells = Array.from(row.children).reverse();
                    for (const rowCell of rowCells) {
                        const drugClass = classFromText(textOf(rowCell));
                        if (drugClass) {
                            return drugClass;
                        }
                    }
                    row = row.previousElementSibling;
                    checks += 1;
                }
                return "";
            };

            const results = { INSTI: [], NNRTI: [], NRTI: [], PI: [] };

            document.querySelectorAll("td").forEach(cell => {
                const mutationValue = textOf(cell);
                if (!looksLikeMutationValue(mutationValue)) {
                    return;
                }

                const drugClass = nearestClassBeforeCell(cell) || nearestClassFromPreviousRows(cell);
                if (!drugClass || !results[drugClass]) {
                    return;
                }

                if (!results[drugClass].includes(mutationValue)) {
                    results[drugClass].push(mutationValue);
                }
            });

            return results;
        }
        """
    )

    return {
        dr_class: clean_mutations(",".join(raw_results.get(dr_class, [])))
        for dr_class in DR_CLASSES
    }


def extract_social_profile(page) -> str:
    entries = page.evaluate(
        """
        () => {
            const container = document.querySelector("#socialProfileDiv");
            if (!container) return [];
            return Array.from(container.querySelectorAll("[profiledata]"))
                .map(el => (el.getAttribute("profiledata") || "").replace(/\\s+/g, " ").trim())
                .filter(text => text.length > 0);
        }
        """
    )
    return " || ".join(entries) if entries else "NO DATA"


def extract_iac_profile(page) -> str:
    entries = page.evaluate(
        """
        () => {
            const stripHelpers = el => {
                if (!el) return "";
                const clone = el.cloneNode(true);
                clone.querySelectorAll(".morelink, .moreellipses").forEach(node => node.remove());
                return clone.textContent.replace(/\\s+/g, " ").trim();
            };

            return Array.from(document.querySelectorAll('[id^="barrier"]'))
                .map(barrierCell => {
                    const row = barrierCell.closest(".row");
                    if (!row) return null;
                    const cols = Array.from(row.children);
                    return {
                        date: stripHelpers(cols[0]),
                        barrier: stripHelpers(cols[1]),
                        action: stripHelpers(cols[2]),
                        score: stripHelpers(cols[3]),
                    };
                })
                .filter(Boolean);
        }
        """
    )

    if not entries:
        return "NO DATA"

    return " || ".join(
        f"IAC Date: {entry['date']}; Barriers: {entry['barrier']}; "
        f"Action: {entry['action']}; Score: {entry['score']}"
        for entry in entries
    )


def save_profile_debug_dump(page, patient_id: str) -> None:
    debug_path = Path(DEBUG_DIR)
    debug_path.mkdir(exist_ok=True)

    tables_text = page.evaluate(
        """
        () => Array.from(document.querySelectorAll("table")).map((table, index) => {
            return `--- TABLE ${index + 1} ---\\n${table.innerText}`;
        }).join("\\n\\n")
        """
    )
    tables_html = page.evaluate(
        """
        () => Array.from(document.querySelectorAll("table")).map((table, index) => {
            return `<!-- TABLE ${index + 1} -->\\n${table.outerHTML}`;
        }).join("\\n\\n")
        """
    )

    name = patient_id or "unknown_patient"
    (debug_path / f"{name}_tables.txt").write_text(tables_text, encoding="utf-8")
    (debug_path / f"{name}_tables.html").write_text(tables_html, encoding="utf-8")
    print(f"Saved debug table dump for patient {name} in {DEBUG_DIR}")


def add_profile_details(page, records: list[dict[str, str | list[str]]]) -> None:
    for index, record in enumerate(records, start=1):
        profile_url = str(record.get("profile_url") or "")
        record["patient_id"] = get_patient_id(profile_url)
        for dr_class in DR_CLASSES:
            record[dr_class] = ""
        record["Social Profile"] = "NO DATA"
        record["IAC Profile"] = "NO DATA"

        if not profile_url:
            record["expanded_dr_results"] = "0"
            print(f"Skipped row {index}: no Profile link found")
            continue

        append_debug_log(f"Opening profile for row {index}", {"profile_url": profile_url})
        expanded_count = expand_profile_dr_results(page, profile_url)
        record["expanded_dr_results"] = str(expanded_count)
        dr_mutations = extract_dr_mutations(page)
        record.update(dr_mutations)
        record["Social Profile"] = extract_social_profile(page)
        record["IAC Profile"] = extract_iac_profile(page)
        found_summary = ", ".join(
            f"{dr_class}={value}" for dr_class, value in dr_mutations.items() if value
        )
        if not found_summary:
            found_summary = "no mutations found"
            save_profile_debug_dump(page, str(record.get("patient_id") or ""))
        print(
            f"Collected DR mutations for row {index} after expanding "
            f"{expanded_count} dropdown(s): {found_summary}"
        )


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


def save_first_table_rows_to_csv(page, output_path: str, row_limit: int) -> None:
    headers, records = collect_first_table_rows(page, row_limit)
    add_profile_details(page, records)
    save_records_to_csv(headers, records, output_path)


def run(playwright: Playwright) -> None:
    browser = playwright.chromium.launch(headless=False)
    context = browser.new_context()
    page = context.new_page()
    install_network_logger(page)

    try:
        append_debug_log("Navigating to login page")
        page.goto(LOGIN_URL)

        page.get_by_role("textbox", name="Input username").fill(USERNAME)
        page.get_by_role("textbox", name="Input your password").fill(PASSWORD)

        page.once("dialog", dismiss_dialog)
        page.get_by_role("button", name="Login").click()

        append_debug_log("Opening HIVDR Results > Amplified")
        page.get_by_role("button", name="HIVDR Results").click()
        page.get_by_role("link", name="Amplified").click()

        page.locator(PER_PAGE_SELECT).wait_for(state="visible")
        page.locator(PER_PAGE_SELECT).select_option("100")

        append_debug_log(f"Collecting first {TEST_ROW_LIMIT} rows for selector/API discovery")
        save_first_table_rows_to_csv(page, TEST_OUTPUT_CSV, TEST_ROW_LIMIT)
    except Exception:
        append_failure_log(sys.exc_info()[1])
        raise
    finally:
        context.close()
        browser.close()


with sync_playwright() as playwright:
    run(playwright)
