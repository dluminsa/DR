import asyncio
import json
import sys
import tempfile
import traceback
import warnings
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd
import streamlit as st
from playwright.async_api import TimeoutError as PlaywrightTimeoutError, async_playwright


LOGIN_URL = "https://irrds.cphl.go.ug/auth/login"
CREDENTIALS_FILE = Path(r"C:\Users\Desire Luminsa\Desktop\PROGRAM\VLS\CREDENTIALSM.csv")
FINAL_OUTPUT_DIR = Path(r"C:\Users\Desire Luminsa\Desktop\PROJECT CENTCOM\EXTRACTS\PENDING")
PACKAGING_OUTPUT_DIR = FINAL_OUTPUT_DIR / "PACKAGING"
TRANSIT_OUTPUT_DIR = FINAL_OUTPUT_DIR / "TRANSIT"
FACILITY_CODE_COLUMN = "facility"

NETWORK_LOG_FILE = Path("pendingcopy_network_log.jsonl")
MAX_RESPONSE_BODY_CHARS = 20000

NETWORK_KEYWORDS = [
    "/api/",
    "/viral-load",
    "viral-load",
    "trpc",
    "pending",
    "packaging",
    "transit",
    "collection",
    "sample",
]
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
    "accessToken",
    "refreshToken",
}


if sys.platform.startswith("win"):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        if hasattr(asyncio, "WindowsProactorEventLoopPolicy"):
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())


# ---------------------------------------------------------------------------
# Network logging (mirrors vlscopy.py)
# ---------------------------------------------------------------------------

def should_log_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.netloc.lower() != "irrds.cphl.go.ug":
        return False

    low_url = url.lower()
    return any(keyword in low_url for keyword in NETWORK_KEYWORDS)


def cleaned_headers(headers: dict) -> dict:
    return {
        key: "[REDACTED]" if key.lower() in SENSITIVE_HEADERS else value
        for key, value in headers.items()
    }


def cleaned_post_data(url: str, post_data: str | None):
    if not post_data:
        return None
    if "/api/auth/login" in url.lower():
        return "[REDACTED]"

    try:
        data = json.loads(post_data)
    except json.JSONDecodeError:
        return post_data

    def redact(value):
        if isinstance(value, dict):
            return {
                key: "[REDACTED]" if key in SENSITIVE_BODY_KEYS else redact(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [redact(item) for item in value]
        return value

    return json.dumps(redact(data), ensure_ascii=True)


def cleaned_response_body(url: str, body: str | None):
    if not body:
        return None
    if "/api/auth/login" in url.lower():
        return "[REDACTED]"
    if len(body) > MAX_RESPONSE_BODY_CHARS:
        return body[:MAX_RESPONSE_BODY_CHARS] + "...[TRUNCATED]"
    return body


def append_network_log(event: dict) -> None:
    with NETWORK_LOG_FILE.open("a", encoding="utf-8") as log_file:
        log_file.write(json.dumps(event, ensure_ascii=True) + "\n")


def append_failure_log(facility: str | None, error: Exception) -> None:
    event = {
        "facility": facility or "UNKNOWN",
        "event": "failure",
        "error_type": type(error).__name__,
        "error": str(error),
        "traceback": traceback.format_exc(),
    }
    print("\n[FAILURE]", flush=True)
    print(f"{event['error_type']}: {event['error']}", flush=True)
    append_network_log(event)


def append_debug_log(facility: str | None, message: str, data: dict | None = None) -> None:
    event = {
        "facility": facility or "UNKNOWN",
        "event": "debug",
        "message": message,
        "data": data or {},
    }
    print(f"\n[DEBUG] {message}", flush=True)
    if data:
        print(json.dumps(data, ensure_ascii=True), flush=True)
    append_network_log(event)


def install_network_logger(page, facility: str | None):
    label = facility or "UNKNOWN"

    def log_request(request):
        if not should_log_url(request.url):
            return

        event = {
            "facility": label,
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

    async def log_response(response):
        if not should_log_url(response.url):
            return

        content_type = response.headers.get("content-type", "")
        body = None
        if (
            "application/json" in content_type
            or "text/x-component" in content_type
            or "text/plain" in content_type
        ):
            try:
                body = cleaned_response_body(response.url, await response.text())
            except Exception as exc:
                body = f"[COULD NOT READ BODY: {exc}]"

        event = {
            "facility": label,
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
    page.on("response", lambda response: asyncio.create_task(log_response(response)))


# ---------------------------------------------------------------------------
# Data / UI helpers (mirroring pending.py)
# ---------------------------------------------------------------------------

def sorted_options(series: pd.Series) -> list[str]:
    return sorted(
        value
        for value in series.dropna().astype(str).str.strip().unique().tolist()
        if value
    )


def facility_label(row: pd.Series) -> str:
    facility_name = str(row["FACILITY"]).strip()
    facility_code = str(row.get(FACILITY_CODE_COLUMN, "")).strip()
    if facility_code and facility_code.lower() != "nan":
        return f"{facility_name} ({facility_code})"
    return facility_name


def safe_filename(value: str) -> str:
    return "".join("_" if char in '<>:"/\\|?*' else char for char in str(value)).strip()


async def select_200_rows_per_page(page) -> None:
    rows_per_page = page.locator("#rows-per-page")
    try:
        await rows_per_page.wait_for(state="visible", timeout=5_000)
    except PlaywrightTimeoutError:
        return

    if (await rows_per_page.inner_text()).strip() == "200":
        return

    await rows_per_page.click()
    try:
        await page.get_by_role("option", name="200", exact=True).click(timeout=5_000)
    except PlaywrightTimeoutError:
        await page.keyboard.press("Escape")
        return
    await page.wait_for_load_state("networkidle")
    await page.wait_for_timeout(1_000)


async def extract_visible_table(page) -> list[dict[str, str]]:
    table = page.locator('table[data-slot="table"]').first
    try:
        await table.wait_for(state="visible", timeout=10_000)
    except PlaywrightTimeoutError:
        return []

    return await table.evaluate(
        """
        (table) => {
            const clean = (value) => (value || "").replace(/\\s+/g, " ").trim();
            const headers = Array.from(table.querySelectorAll("thead th")).map((th, index) => {
                const text = clean(th.innerText);
                return text || `Column ${index + 1}`;
            });
            return Array.from(table.querySelectorAll("tbody tr")).map((tr) => {
                const cells = Array.from(tr.querySelectorAll("td"));
                if (cells.length < Math.max(2, headers.length - 1)) {
                    return null;
                }
                const row = {};
                cells.forEach((td, index) => {
                    row[headers[index] || `Column ${index + 1}`] = clean(td.innerText);
                });
                return row;
            }).filter(Boolean);
        }
        """
    )


async def next_button_is_disabled(page) -> bool:
    next_button = page.get_by_role("button", name="Go to next page").first
    try:
        await next_button.wait_for(state="visible", timeout=5_000)
    except PlaywrightTimeoutError:
        return True
    return await next_button.is_disabled()


async def extract_all_pending_pages(
    page,
    selected_facility: pd.Series,
    temp_prefix: str = "irrds_pending_",
) -> tuple[pd.DataFrame, list[Path]]:
    page_files = []
    all_frames = []
    facility_name = str(selected_facility["FACILITY"]).strip()

    with tempfile.TemporaryDirectory(prefix=temp_prefix) as temp_dir:
        temp_path = Path(temp_dir)
        page_number = 1

        while True:
            rows = await extract_visible_table(page)
            page_df = pd.DataFrame(rows)
            if not page_df.empty:
                page_df.insert(0, "FACILITY", selected_facility["FACILITY"])
                page_df.insert(0, "DISTRICT", selected_facility["DISTRICT"])
                page_df.insert(0, "CLUSTER", selected_facility["CLUSTER"])

            page_file = temp_path / f"{safe_filename(facility_name)}_page_{page_number}.csv"
            page_df.to_csv(page_file, index=False)
            page_files.append(page_file)
            all_frames.append(page_df)

            if await next_button_is_disabled(page):
                break

            first_row_before = ""
            if rows:
                first_row_before = "|".join(str(value) for value in rows[0].values())

            await page.get_by_role("button", name="Go to next page").first.click()
            await page.wait_for_load_state("networkidle")
            await page.wait_for_timeout(1_000)

            if first_row_before:
                try:
                    await page.wait_for_function(
                        """
                        (previous) => {
                            const firstRow = document.querySelector('table[data-slot="table"] tbody tr');
                            if (!firstRow) return true;
                            const current = Array.from(firstRow.querySelectorAll("td"))
                                .map((td) => (td.innerText || "").replace(/\\s+/g, " ").trim())
                                .join("|");
                            return current !== previous;
                        }
                        """,
                        arg=first_row_before,
                        timeout=10_000,
                    )
                except PlaywrightTimeoutError:
                    pass

            page_number += 1

        if all_frames:
            return pd.concat(all_frames, ignore_index=True), page_files.copy()
        return pd.DataFrame(), page_files.copy()


async def wait_for_view_all_buttons(page, minimum_count: int) -> None:
    try:
        await page.wait_for_function(
            """
            (minimumCount) => {
                const visible = (element) => {
                    const style = window.getComputedStyle(element);
                    const box = element.getBoundingClientRect();
                    return style.display !== "none"
                        && style.visibility !== "hidden"
                        && box.width > 0
                        && box.height > 0;
                };
                const buttons = Array.from(document.querySelectorAll("button"))
                    .filter((button) => visible(button) && button.innerText.trim() === "View All");
                return buttons.length >= minimumCount;
            }
            """,
            arg=minimum_count,
            timeout=8_000,
        )
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(f"Could not find {minimum_count} View All button(s).") from exc


async def return_to_cards_page(page, cards_url: str, minimum_view_all_count: int) -> None:
    for _ in range(3):
        try:
            await wait_for_view_all_buttons(page, minimum_view_all_count)
            return
        except RuntimeError:
            try:
                await page.go_back(wait_until="networkidle", timeout=10_000)
            except PlaywrightTimeoutError:
                break

    await page.goto(cards_url, wait_until="networkidle")
    try:
        await wait_for_view_all_buttons(page, minimum_view_all_count)
    except RuntimeError:
        await page.reload(wait_until="networkidle")
        await wait_for_view_all_buttons(page, minimum_view_all_count)


async def collect_view_all_table(
    page,
    cards_url: str,
    view_all_index: int,
    selected_facility: pd.Series,
    temp_prefix: str,
    facility_label_for_log: str | None = None,
) -> tuple[pd.DataFrame, list[Path]]:
    await return_to_cards_page(page, cards_url, view_all_index + 1)

    view_all_buttons = page.get_by_role("button", name="View All")
    try:
        await view_all_buttons.nth(view_all_index).wait_for(state="visible", timeout=15_000)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(f"Could not find View All button number {view_all_index + 1}.") from exc

    append_debug_log(
        facility_label_for_log,
        f"Clicking View All #{view_all_index + 1}",
    )
    await view_all_buttons.nth(view_all_index).click()
    await page.wait_for_load_state("networkidle")
    await select_200_rows_per_page(page)
    return await extract_all_pending_pages(
        page,
        selected_facility,
        temp_prefix=temp_prefix,
    )


async def collect_pending_data(
    username: str,
    password: str,
    selected_facility: pd.Series,
) -> tuple[
    pd.DataFrame,
    list[Path],
    pd.DataFrame,
    list[Path],
    pd.DataFrame,
    list[Path],
]:
    facility_label_for_log = str(selected_facility["FACILITY"]).strip()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False)
        context = await browser.new_context()
        page = await context.new_page()
        install_network_logger(page, facility_label_for_log)

        try:
            append_debug_log(facility_label_for_log, "Navigating to login page")
            await page.goto(LOGIN_URL, wait_until="domcontentloaded")
            await page.get_by_role("textbox", name="Username or Email").fill(username)
            await page.get_by_role("textbox", name="Password").fill(password)
            await page.get_by_role("button", name="Sign In").click()
            await page.wait_for_load_state("networkidle")

            enter_link = page.locator('a[href="/viral-load"]').get_by_text("Enter").first
            try:
                await enter_link.wait_for(state="visible", timeout=15_000)
            except PlaywrightTimeoutError as exc:
                raise RuntimeError("IRRDS login did not reach the post-login page.") from exc

            append_debug_log(facility_label_for_log, "Entering Viral Load section")
            await enter_link.click()
            await page.wait_for_load_state("networkidle")

            view_button = page.get_by_role("button", name="View", exact=True).first
            try:
                await view_button.wait_for(state="visible", timeout=15_000)
            except PlaywrightTimeoutError as exc:
                raise RuntimeError("Could not find the first View button after entering Viral Load.") from exc
            append_debug_log(facility_label_for_log, "Clicking View")
            await view_button.click()
            await page.wait_for_load_state("networkidle")

            cards_url = page.url

            append_debug_log(facility_label_for_log, "Collecting Pending Collection table")
            pending_df, page_files = await collect_view_all_table(
                page,
                cards_url,
                0,
                selected_facility,
                "irrds_pending_collection_",
                facility_label_for_log,
            )

            append_debug_log(facility_label_for_log, "Collecting Pending Packaging table")
            packaging_df, packaging_page_files = await collect_view_all_table(
                page,
                cards_url,
                1,
                selected_facility,
                "irrds_pending_packaging_",
                facility_label_for_log,
            )

            append_debug_log(facility_label_for_log, "Collecting In Transit table")
            transit_df, transit_page_files = await collect_view_all_table(
                page,
                cards_url,
                2,
                selected_facility,
                "irrds_pending_transit_",
                facility_label_for_log,
            )

            return (
                pending_df,
                page_files,
                packaging_df,
                packaging_page_files,
                transit_df,
                transit_page_files,
            )
        except Exception:
            append_failure_log(facility_label_for_log, sys.exc_info()[1])
            raise
        finally:
            await context.close()
            await browser.close()


def get_selected_facility(credentials: pd.DataFrame) -> pd.Series | None:
    if "facility" not in credentials.columns and "FACILITY" in credentials.columns:
        credentials["facility"] = credentials["FACILITY"]

    cluster = st.radio(
        "Cluster",
        sorted_options(credentials["CLUSTER"]),
        index=None,
        horizontal=True,
    )
    if cluster is None:
        return None

    cluster_rows = credentials[
        credentials["CLUSTER"].astype(str).str.strip() == cluster
    ]

    district = st.radio(
        "District",
        sorted_options(cluster_rows["DISTRICT"]),
        index=None,
        horizontal=True,
    )
    if district is None:
        return None

    district_rows = cluster_rows[
        cluster_rows["DISTRICT"].astype(str).str.strip() == district
    ]
    facility_rows = district_rows.drop_duplicates(subset=["FACILITY"]).copy()
    facility_options = {
        facility_label(row): row
        for _, row in facility_rows.sort_values("FACILITY").iterrows()
    }

    facility = st.selectbox(
        "Facility",
        list(facility_options),
        index=None,
        placeholder="Choose facility",
    )
    if facility is None:
        return None

    return facility_options[facility]


def main() -> None:
    st.title("IRRDS Pending — API Discovery")
    st.caption(f"Network log: {NETWORK_LOG_FILE.resolve()}")
    st.caption(
        "Same filtering and collection flow as pending.py, with network "
        "requests/responses logged for selector/API discovery."
    )

    credentials = pd.read_csv(CREDENTIALS_FILE)
    selected_facility = get_selected_facility(credentials)

    if selected_facility is None:
        st.stop()

    if st.button("Collect pending data"):
        with st.spinner("Logging into IRRDS and extracting pending table data..."):
            (
                pending_df,
                page_files,
                packaging_df,
                packaging_page_files,
                transit_df,
                transit_page_files,
            ) = asyncio.run(
                collect_pending_data(
                    str(selected_facility["user"]).strip(),
                    str(selected_facility["pwd"]).strip(),
                    selected_facility,
                )
            )

        FINAL_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        PACKAGING_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        TRANSIT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        output_file = FINAL_OUTPUT_DIR / f"{safe_filename(selected_facility['FACILITY'])}_pending.csv"
        packaging_output_file = PACKAGING_OUTPUT_DIR / f"{safe_filename(selected_facility['FACILITY'])}_packaging.csv"
        transit_output_file = TRANSIT_OUTPUT_DIR / f"{safe_filename(selected_facility['FACILITY'])}_transit.csv"
        pending_df.to_csv(output_file, index=False)
        packaging_df.to_csv(packaging_output_file, index=False)
        transit_df.to_csv(transit_output_file, index=False)

        result = pd.DataFrame(
            [
                {
                    "CLUSTER": selected_facility["CLUSTER"],
                    "DISTRICT": selected_facility["DISTRICT"],
                    "FACILITY": selected_facility["FACILITY"],
                    "Pending Collection": len(pending_df),
                    "Pending Packaging": len(packaging_df),
                    "In Transit": len(transit_df),
                }
            ]
        )
        st.success(
            f"Collected {len(pending_df)} pending collection row(s), "
            f"{len(packaging_df)} pending packaging row(s), "
            f"and {len(transit_df)} in-transit row(s). "
            f"Review {NETWORK_LOG_FILE} for the captured API calls."
        )
        st.dataframe(result, width="stretch")
        if not pending_df.empty:
            st.subheader("Pending Collection")
            st.dataframe(pending_df, width="stretch")
        if not packaging_df.empty:
            st.subheader("Pending Packaging")
            st.dataframe(packaging_df, width="stretch")
        if not transit_df.empty:
            st.subheader("In Transit")
            st.dataframe(transit_df, width="stretch")


if __name__ == "__main__":
    main()
