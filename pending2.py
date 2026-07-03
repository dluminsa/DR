#!/usr/bin/env python3
"""
Fast IRRDS pending/packaging/in-transit collection using the requests library (no browser).
Replicates pending.py functionality using the discovered IRRDS viralLoad.getRequests API.
"""

import json
from pathlib import Path

import pandas as pd
import requests
import streamlit as st

# Configuration
LOGIN_URL = "https://irrds.cphl.go.ug/api/auth/login"
ME_URL = "https://irrds.cphl.go.ug/api/auth/me"
API_BASE = "https://irrds.cphl.go.ug/api/trpc"

CREDENTIALS_FILE = Path(r"C:\Users\Desire Luminsa\Desktop\PROGRAM\VLS\CREDENTIALSM.csv")
FINAL_OUTPUT_DIR = Path(r"C:\Users\Desire Luminsa\Desktop\PROJECT CENTCOM\EXTRACTS\PENDING")
PACKAGING_OUTPUT_DIR = FINAL_OUTPUT_DIR / "PACKAGING"
TRANSIT_OUTPUT_DIR = FINAL_OUTPUT_DIR / "TRANSIT"
FACILITY_CODE_COLUMN = "facility"

# viralLoad.getRequests filter values captured from the browser (see pendingcopy.py /
# pendingcopy_network_log.jsonl). "Pending Collection" is the default view and is
# requested with filter left undefined rather than a string.
FILTER_PENDING_COLLECTION = None
FILTER_PENDING_PACKAGING = "pending-packaging"
FILTER_IN_TRANSIT = "in-transit"

REQUEST_PAGE_SIZE = 200

# Value maps confirmed against the real "Pending Collection" table in the UI
# (same 22 rows, same order, same "Not assigned"/"Unknown" placeholders).
# Only "P" and "C" have been observed for sampleType/testMethod so far; anything
# else falls back to the raw code rather than guessing a label.
SAMPLE_TYPE_MAP = {"P": "Plasma"}
TEST_METHOD_MAP = {"C": "Conventional"}
STATUS_BY_FILTER = {
    None: "Pending Collection",
    "pending-packaging": "Pending Packaging",
    "in-transit": "In Transit",
}


# ---------------------------------------------------------------------------
# API layer
# ---------------------------------------------------------------------------

def login(session: requests.Session, username: str, password: str) -> None:
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
        "Origin": "https://irrds.cphl.go.ug",
        "Referer": "https://irrds.cphl.go.ug/auth/login",
    })
    response = session.post(
        LOGIN_URL,
        json={"username": username, "password": password},
    )
    response.raise_for_status()


def get_current_user(session: requests.Session) -> dict:
    response = session.get(ME_URL)
    response.raise_for_status()
    return response.json()["user"]


def get_requests_page(
    session: requests.Session,
    filter_value: str | None,
    limit: int = REQUEST_PAGE_SIZE,
    offset: int = 0,
) -> dict:
    if filter_value is None:
        # Matches the browser's request for the default "Pending Collection" view,
        # where filter is sent as superjson-undefined rather than the string "null".
        input_payload = {
            "0": {
                "json": {"limit": limit, "offset": offset, "filter": None},
                "meta": {"values": {"filter": ["undefined"]}, "v": 1},
            }
        }
    else:
        input_payload = {
            "0": {"json": {"limit": limit, "offset": offset, "filter": filter_value}}
        }

    response = session.get(
        f"{API_BASE}/viralLoad.getRequests",
        params={"batch": "1", "input": json.dumps(input_payload)},
    )
    response.raise_for_status()
    return response.json()[0]["result"]["data"]["json"]


def get_all_requests(session: requests.Session, filter_value: str | None) -> list[dict]:
    """Page through viralLoad.getRequests until every sample for this filter is collected."""
    samples: list[dict] = []
    offset = 0
    total = None

    while total is None or offset < total:
        page = get_requests_page(session, filter_value, limit=REQUEST_PAGE_SIZE, offset=offset)
        page_samples = page.get("samples", [])
        if not page_samples:
            break
        samples.extend(page_samples)
        total = page.get("total", len(samples))
        offset += REQUEST_PAGE_SIZE

    return samples


# ---------------------------------------------------------------------------
# Data / CSV / UI helpers (mirroring pending.py)
# ---------------------------------------------------------------------------

def samples_to_dataframe(
    samples: list[dict], selected_facility: pd.Series, filter_value: str | None
) -> pd.DataFrame:
    if not samples:
        return pd.DataFrame()

    status = STATUS_BY_FILTER[filter_value]
    rows = [
        {
            "CLUSTER": selected_facility["CLUSTER"],
            "DISTRICT": selected_facility["DISTRICT"],
            "FACILITY": selected_facility["FACILITY"],
            "ART Number": sample.get("artNumber") or "",
            "Barcode/Sample ID": sample.get("vlSampleId") or "Not assigned",
            "Sample Type": SAMPLE_TYPE_MAP.get(sample.get("sampleType"), "Unknown"),
            "Test Method": TEST_METHOD_MAP.get(
                sample.get("testMethod"), sample.get("testMethod") or "Unknown"
            ),
            "Date Collected": sample.get("dateCollected") or "Not collected",
            "Date Received": sample.get("dateReceived") or "Not received",
            "Status": status,
        }
        for sample in samples
    ]
    return pd.DataFrame(rows)


def safe_filename(value: str) -> str:
    return "".join("_" if char in '<>:"/\\|?*' else char for char in str(value)).strip()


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


# ---------------------------------------------------------------------------
# Core collection function
# ---------------------------------------------------------------------------

def collect_pending_data(
    username: str,
    password: str,
    selected_facility: pd.Series,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    with requests.Session() as session:
        login(session, username, password)
        user = get_current_user(session)
        print(f"[LOGIN] {user.get('username')} @ {user.get('facility_name')}")

        pending_samples = get_all_requests(session, FILTER_PENDING_COLLECTION)
        packaging_samples = get_all_requests(session, FILTER_PENDING_PACKAGING)
        transit_samples = get_all_requests(session, FILTER_IN_TRANSIT)

    print(
        f"[API] pending={len(pending_samples)} "
        f"packaging={len(packaging_samples)} transit={len(transit_samples)}"
    )

    pending_df = samples_to_dataframe(pending_samples, selected_facility, FILTER_PENDING_COLLECTION)
    packaging_df = samples_to_dataframe(packaging_samples, selected_facility, FILTER_PENDING_PACKAGING)
    transit_df = samples_to_dataframe(transit_samples, selected_facility, FILTER_IN_TRANSIT)
    return pending_df, packaging_df, transit_df


# ---------------------------------------------------------------------------
# Streamlit UI
# ---------------------------------------------------------------------------

def main() -> None:
    st.set_page_config(page_title="IRRDS Pending (API)", layout="centered")
    st.title("IRRDS Pending (API)")

    credentials = pd.read_csv(CREDENTIALS_FILE)
    selected_facility = get_selected_facility(credentials)

    if selected_facility is None:
        st.stop()

    if st.button("Collect pending data"):
        with st.spinner("Fetching pending/packaging/in-transit data via API..."):
            try:
                pending_df, packaging_df, transit_df = collect_pending_data(
                    str(selected_facility["user"]).strip(),
                    str(selected_facility["pwd"]).strip(),
                    selected_facility,
                )
            except Exception as exc:
                st.error(f"Collection failed: {exc}")
                st.stop()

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
            f"and {len(transit_df)} in-transit row(s)."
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
