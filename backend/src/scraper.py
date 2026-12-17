"""Web scraping orchestration: HTML parsing, captcha flow, full case data extraction."""

from __future__ import annotations

import base64
import re
from collections.abc import Callable
from typing import TypedDict

from bs4 import BeautifulSoup
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from src.browser import Browser
from src.config import CASE_URL, FIR_URL, HEADLESS, MAX_CAPTCHA_RETRIES, get_logger
from src.district import get_district_and_ps
from src.errors import InputExpired, OperationError
from src.llm import solve_captcha
from src.models import SSEvent, SSEventType

logger = get_logger(__name__)

_TABLE_BORDER_CSS = """
table, th, td {
    border: 1px solid black !important;
    border-collapse: collapse !important;
}
div { padding: 10px; }
"""


class CaseRecords(TypedDict):
    overview_img_b64: str
    history: list[dict[str, str]]
    fir_file_url: str | None


def html_table_to_rows(table_html: str) -> list[list]:
    """Parse an HTML table fragment into a list of rows (list of cell values).

    Cells containing `<a>` tags are returned as dicts with *text*, *onclick*, and *aria_label* keys.
    """
    soup = BeautifulSoup(table_html, "html.parser")
    rows: list[list] = []
    for tr in soup.select("tr"):
        cells: list = []
        for cell in tr.select("th, td"):
            link = cell.find("a")
            if link:
                cells.append(
                    {
                        "text": link.get_text(strip=True),
                        "onclick": link.get("onclick"),
                        "aria_label": link.get("aria-label"),
                    }
                )
            else:
                cells.append(cell.get_text(strip=True))
        if cells:
            rows.append(cells)
    return rows


def get_fir_details(fir_rows: list[list]) -> tuple[str, str, str]:
    """Extract (police_station, padded_fir_number, year) from FIR table rows."""
    stn_row, num_row, year_row = fir_rows[-3:]
    police_stn = stn_row[1].strip()
    num = num_row[1].strip().zfill(4)
    year = year_row[1].strip()
    return police_stn, num, year


def _try_get_fir_details(page: Page) -> tuple[str, str, str] | None:
    """Return FIR details when the case page exposes them, otherwise None."""
    fir_table = page.locator("table.FIR_details_table")
    if fir_table.count() == 0:
        return None

    try:
        fir_html = fir_table.inner_html()
        fir_rows = html_table_to_rows(fir_html)
        if len(fir_rows) < 3:
            return None
        return get_fir_details(fir_rows)
    except (PlaywrightError, IndexError, AttributeError) as exc:
        logger.warning("Failed to parse FIR details: %s", exc)
        return None


# ── Captcha + CNR entry ──────────────────────────────────────────────────────
def _search_case(
    page: Page, cnr: str, read_captcha: Callable[[str, int], str]
) -> None:
    for attempt in range(1, MAX_CAPTCHA_RETRIES + 1):
        page.locator("#cino").fill(cnr)
        # eCourts replaces the initial image after a delayed getCaptcha request.
        try:
            page.wait_for_function("""() => {
                const image = document.querySelector('#captcha_image');
                if (!image?.complete || !image.naturalWidth) return false;
                const refresh = performance.getEntriesByType('resource')
                    .findLast(entry => entry.name.includes('casestatus/getCaptcha'));
                const download = performance.getEntriesByName(image.currentSrc, 'resource').at(-1);
                return refresh && download && download.startTime >= refresh.responseEnd;
            }""")
        except PlaywrightTimeout as exc:
            raise OperationError(
                "The court portal did not finish loading the CAPTCHA. Please try again."
            ) from exc
        image = page.locator("#captcha_image").screenshot()
        captcha = read_captcha(base64.b64encode(image).decode("ascii"), attempt)
        page.locator("#fcaptcha_code").fill(captcha)
        page.locator("#searchbtn").click()

        try:
            result = page.wait_for_function("""() => {
                const error = document.querySelector('#validateError.show .alert-danger-cust');
                const message = error?.textContent.trim();
                if (message) return {error: message};
                const overview = document.querySelector('#history_cnr');
                if (overview?.querySelector('table')) return {ready: true};
                const text = overview?.textContent.trim();
                if (text) return {text};
                return false;
            }""").json_value()
        except PlaywrightTimeout as exc:
            raise OperationError(
                "The court portal took too long to return the case."
            ) from exc

        if result.get("ready"):
            return
        if "text" in result:
            if re.search(
                r"no (?:case|record)s? found|(?:case|cnr).{0,40}does not exists?",
                result["text"],
                flags=re.IGNORECASE,
            ):
                raise OperationError("The court portal found no case for this CNR.")
            return
        if "captcha" not in result["error"].casefold():
            raise OperationError(
                "The court portal could not load this case. Check the CNR and try again."
            )
        if attempt < MAX_CAPTCHA_RETRIES:
            page.reload(wait_until="domcontentloaded")

    raise OperationError(
        f"The court portal rejected the CAPTCHA {MAX_CAPTCHA_RETRIES} times. "
        "Start the lookup again."
    )


# ── Case history extraction ──────────────────────────────────────────────────
def _extract_history(
    page: Page, report: Callable[[str], None] = logger.debug
) -> list[dict[str, str]]:
    """Click through each history row and collect structured data."""
    table = page.locator("#history_cnr table.history_table")
    table_rows = table.locator("tr")
    rows = table_rows.evaluate_all("""rows => rows.slice(1).map(row => ({
        cells: Array.from(row.cells, cell => cell.textContent.trim()),
        onclick: row.cells[1]?.querySelector('a[onclick]')?.getAttribute('onclick'),
    }))""")
    detail_panel = page.locator("#caseBusinessDiv_cnr")
    detail = page.locator("#caseBusinessDiv_cnr:visible #mydiv")
    back = page.locator("#caseBusinessDiv_back")

    history: list[dict[str, str]] = []
    for row_num, row in enumerate(rows, start=1):
        if len(row["cells"]) != 4:
            continue
        judge, business_on_date, hearing_date, purpose = row["cells"]
        content = ""
        if onclick := row.get("onclick"):
            arguments = onclick.split(",", 7)
            if len(arguments) > 7:
                business_on_date = arguments[6].strip(" \t\"'") or business_on_date
            link = table_rows.nth(row_num).locator("td:nth-child(2) a[onclick]").first
            try:
                link.click()
                content = re.sub(r"\t+", "\t", detail.inner_text())
                back.click()
                detail_panel.wait_for(state="hidden")
            except PlaywrightTimeout as exc:
                raise OperationError(
                    "The court portal did not return the full hearing history. "
                    "Try the lookup again."
                ) from exc

        history.append(
            {
                "judge": judge,
                "business_on_date": business_on_date,
                "hearing_date": hearing_date,
                "purpose": purpose,
                "content": content,
                "row_num": str(row_num),
            }
        )

        if row_num % 5 == 0 and row_num < len(rows):
            report(f"Loaded {row_num} of {len(rows)} hearing rows")

    logger.info("Extracted %d history entries", len(history))
    return history


# ── FIR PDF lookup ───────────────────────────────────────────────────────────
def _lookup_fir_pdf_url(
    page: Page,
    district: str,
    police_stn: str,
    fir_num: str,
    fir_year: str,
) -> str | None:
    page.locator("#district_id").select_option(label=district)
    page.locator("#ps_id").select_option(label=police_stn)
    page.locator("#fir_num").fill(fir_num)
    page.locator("#captcha").fill(page.locator("div.captcha").inner_text())
    page.locator("#year").select_option(label=fir_year)

    # Navigate through popups to reach PDF
    with page.expect_popup() as popup_info:
        page.click("input.btn.btn-primary.btn-lg.pull-right.btnfir")
    fir_list_page = popup_info.value
    fir_list_page.wait_for_load_state("domcontentloaded")

    heading = fir_list_page.locator("body > div > h1").first
    if heading.is_visible() and "not" in heading.inner_text().lower():
        return None

    with fir_list_page.expect_popup() as popup_info:
        fir_list_page.click("a.btn")
    fir_pdf_page = popup_info.value
    fir_pdf_page.wait_for_load_state("domcontentloaded")

    url = fir_pdf_page.url
    logger.info("FIR PDF URL: %s", url)
    return url


# ── Public orchestrator ──────────────────────────────────────────────────────
def scrape_case_data(
    cnr: str,
    *,
    headless: bool | None = None,
    extract_fir: bool = True,
) -> CaseRecords:
    logger.info("Starting scrape for CNR: %s", cnr)
    if headless is None:
        headless = HEADLESS

    with Browser(headless=headless) as b:
        page = b.page

        # eCourts: enter CNR + captcha
        page.goto(CASE_URL, wait_until="domcontentloaded")
        _search_case(page, cnr, lambda image, _: solve_captcha(image))

        # Screenshot overview (inject borders first)
        page.add_style_tag(content=_TABLE_BORDER_CSS)
        overview_img_b64 = base64.b64encode(
            page.locator("#history_cnr").screenshot()
        ).decode("utf-8")

        # Case history
        history = _extract_history(page)

        fir_file_url = None
        if extract_fir:
            fir_details = _try_get_fir_details(page)
            if fir_details is None:
                logger.warning(
                    "FIR details missing for CNR %s; continuing without FIR", cnr
                )
            else:
                police_stn, fir_num, fir_year = fir_details
                logger.debug(
                    f"FIR details: station={police_stn}, num={fir_num}, year={fir_year}"
                )
                try:
                    district, station = get_district_and_ps(police_stn)
                    if district is not None:
                        page.goto(FIR_URL, wait_until="domcontentloaded")
                        fir_file_url = _lookup_fir_pdf_url(
                            page, district, station, fir_num, fir_year
                        )
                except (PlaywrightError, ValueError, OSError) as exc:
                    logger.warning("FIR lookup failed for CNR %s: %s", cnr, exc)

    logger.info("Scrape complete for CNR: %s", cnr)
    return {
        "overview_img_b64": overview_img_b64,
        "history": history,
        "fir_file_url": fir_file_url,
    }


# ── Interactive orchestrator (SSE-driven) ────────────────────────────────────
def _report(publish: Callable[[SSEvent], None], content: str) -> None:
    publish(SSEvent(type=SSEventType.SUMMARY_LOG, content=content))


def scrape_case_data_interactive(
    cnr: str,
    publish: Callable[[SSEvent], None],
    request_input: Callable[[dict[str, str]], dict[str, str]],
    *,
    extract_fir: bool = True,
) -> CaseRecords:
    logger.info("Starting interactive scrape for CNR: %s", cnr)

    _report(publish, "Thinking")

    def read_captcha(image: str, attempt: int) -> str:
        _report(publish, "Requesting user to solve captcha")
        prompt = {"type": "solve_captcha", "captcha_img": image}
        if attempt > 1:
            prompt["error"] = "The portal rejected the previous CAPTCHA. Enter the new one."
        return request_input(prompt)["captcha_text"]

    with Browser(headless=HEADLESS) as b:
        page = b.page

        _report(publish, "Starting gathering of case info")
        page.goto(CASE_URL, wait_until="domcontentloaded")
        _search_case(page, cnr, read_captcha)

        # ── Case data extraction ─────────────────────────────────────
        _report(publish, "Loading all hearings' data for case history")

        page.add_style_tag(content=_TABLE_BORDER_CSS)
        overview_img_b64 = base64.b64encode(
            page.locator("#history_cnr").screenshot()
        ).decode("utf-8")

        history = _extract_history(page, lambda message: _report(publish, message))

        fir_file_url = None
        if extract_fir:
            fir_details = _try_get_fir_details(page)
            if fir_details is None:
                _report(publish, "FIR not available — generating summary without it")
            else:
                police_stn, fir_num, fir_year = fir_details
                try:
                    # ── FIR PDF lookup (user picks district / PS) ────────────────
                    _report(publish, "Loading FIR details")
                    page.goto(FIR_URL, wait_until="domcontentloaded")

                    _report(
                        publish,
                        "Requesting user to select FIR police station and district",
                    )
                    answer = request_input(
                        {"type": "district_ps", "police_station": police_stn}
                    )
                    fir_file_url = _lookup_fir_pdf_url(
                        page, answer["district"], answer["ps"], fir_num, fir_year
                    )
                except (PlaywrightError, InputExpired) as exc:
                    logger.warning(
                        "FIR extraction failed; continuing without FIR: %s", exc
                    )
                if fir_file_url is None:
                    _report(publish, "FIR not available — generating summary without it")
        else:
            _report(publish, "Skipping FIR extraction per user preference")

    logger.info("Interactive scrape complete for CNR: %s", cnr)
    return {
        "overview_img_b64": overview_img_b64,
        "history": history,
        "fir_file_url": fir_file_url,
    }
