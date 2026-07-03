import csv
import re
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
OUTPUT_CSV = str(Path(OUTPUT_DIR) / "amplified_results.csv")
TEST_OUTPUT_CSV = str(Path(OUTPUT_DIR) / "amplified_results_first_12.csv")
TEST_ROW_LIMIT = 12
DEBUG_DIR = "debug_profiles"
DR_CLASSES = ["INSTI", "NNRTI", "NRTI", "PI"]


def dismiss_dialog(dialog):
    dialog.dismiss()


def press_arrow_down(page, times: int) -> None:
    for _ in range(times):
        page.locator("body").press("ArrowDown")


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


def next_page_is_available(page) -> bool:
    next_link = page.locator(NEXT_PAGE_SELECTOR).first
    if next_link.count() == 0 or not next_link.is_visible():
        return False

    class_name = next_link.get_attribute("class") or ""
    aria_disabled = next_link.get_attribute("aria-disabled")
    return "disabled" not in class_name.lower() and aria_disabled != "true"


def collect_all_table_pages(page) -> tuple[list[str], list[dict[str, str | list[str]]]]:
    headers = get_table_headers(page)
    all_records = []
    page_number = 1

    while True:
        records = get_current_table_records(page)
        all_records.extend(records)

        print(f"Collected {len(records)} rows from table page {page_number}")

        if not next_page_is_available(page):
            break

        first_row_text = page.locator(f"{TABLE_SELECTOR} tbody tr").first.inner_text()
        page.locator(NEXT_PAGE_SELECTOR).first.click()
        page.wait_for_function(
            """
            previousText => {
                const firstRow = document.querySelector("table tbody tr");
                return firstRow && firstRow.innerText !== previousText;
            }
            """,
            arg=first_row_text,
        )
        page_number += 1

    return headers, all_records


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


def save_all_table_pages_to_csv(page, output_path: str) -> None:
    headers, records = collect_all_table_pages(page)
    add_profile_details(page, records)
    save_records_to_csv(headers, records, output_path)


def save_first_table_rows_to_csv(page, output_path: str, row_limit: int) -> None:
    headers, records = collect_first_table_rows(page, row_limit)
    add_profile_details(page, records)
    save_records_to_csv(headers, records, output_path)


def run(playwright: Playwright) -> None:
    browser = playwright.chromium.launch(headless=False)
    context = browser.new_context()
    page = context.new_page()

    page.goto(LOGIN_URL)

    page.get_by_role("textbox", name="Input username").fill(USERNAME)
    page.get_by_role("textbox", name="Input your password").fill(PASSWORD)

    page.once("dialog", dismiss_dialog)
    page.get_by_role("button", name="Login").click()

    page.get_by_role("button", name="HIVDR Results").click()
    page.get_by_role("link", name="Amplified").click()

    page.locator(PER_PAGE_SELECT).wait_for(state="visible")
    page.locator(PER_PAGE_SELECT).select_option("100")

    save_all_table_pages_to_csv(page, OUTPUT_CSV)

    # page.get_by_role("link", name="Profile").first.click()
    #
    # profile_header = page.get_by_text("Patient Profile Biography Sex")
    # profile_header.click()
    # press_arrow_down(page, 55)
    #
    # profile_header.click()
    # press_arrow_down(page, 8)

    context.close()
    browser.close()


with sync_playwright() as playwright:
    run(playwright)
