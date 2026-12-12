#!/usr/bin/env python3
"""StratusScanCLI-Azure — Billing Monthly Spend (12 closed months of actual cost, one row per subscription)

Tenant-scoped: runs once and covers every subscription in the run's scope
(utils.get_scope_subscriptions), producing one tracker workbook:

    Azure Summary         last four months, one line per cloud provider
    Azure Monthly Spend   subscription x month grid with TOTAL and month-over-month rows
    About                 metric, query, timeframe, tool version, cloud and subscriptions covered

The window is the last 12 complete calendar months (UTC), so a partial current month
never shows up as a spend drop. Each subscription is queried in short windows and the
months merged.

A month Azure returned no rows for is never written as 0.00: the grid cell stays blank
(so SUM ignores it), is shaded, is named in the row's "Missing Months" column, is counted
in the "Subscriptions with no data" row, and gets an Errors row (exit 4, PARTIAL). When no
month of any subscription has data the run is EMPTY (exit 3). A failed call is never
treated as empty.
"""

import datetime
import re
import sys
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version
from pathlib import Path
from typing import Any

try:
    import utils
except ImportError:
    sys.path.append(str(Path(__file__).parent.parent))
    import utils

import cost_management_export
from azure.core.exceptions import HttpResponseError
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

log = utils.get_logger()

MONTHS_BACK = 12
WINDOW_MONTHS = 6
ABOUT_SHEET = "About"
MISSING_HEADER = "Missing Months"
MISSING_ROW_LABEL = "Subscriptions with no data"
NO_ROWS_CODE = "NoCostRows"
MAIN_SHEET = "Azure Monthly Spend"
SUMMARY_SHEET = "Azure Summary"
SUMMARY_MONTHS = 4
TITLE_PREFIX_KEY = "report_title_prefix"

TITLE_FILL = "FF2E5496"
HEADER_FILL = "FF1F3864"
BASE_HEADER_FILL = "FF808080"
BASE_CELL_FILL = "FFEDEDED"
BASE_CELL_FONT = "FF595959"
ZEBRA_FILL = "FFF2F5FB"
TOTAL_FILL = "FFBDD7EE"
CHANGE_FILL = "FFD9E1F2"
MISSING_FILL = "FFFFE699"
NOTE_FONT = "FF606060"
BORDER_COLOR = "FFAAB4C8"

WHITE = "FFFFFFFF"
BLACK = "FF000000"

CURRENCY_FORMAT = '"$"#,##0.00'
PLAIN_FORMAT = "#,##0.00"
CHANGE_FORMAT = r"\+0.0%;\-0.0%"

MonthKey = str  # YYYYMM

NO_DATA_HINT = (
    "Cost Management returned no cost rows for any subscription in scope. Check that the signed-in identity "
    "has Cost Management Reader on the subscription, that Cost Analysis shows spend for it in the portal, "
    "and see logs/ for the per-query row counts."
)


def month_window(today: datetime.date, count: int = MONTHS_BACK) -> list[MonthKey]:
    """The `count` complete months ending with the month before today's, oldest first."""
    index = today.year * 12 + (today.month - 1) - 1
    return [f"{(i // 12):04d}{(i % 12) + 1:02d}" for i in range(index - count + 1, index + 1)]


def today_utc() -> datetime.date:
    """Cost Management buckets monthly cost by UTC calendar month, so "this month" is the UTC one."""
    return datetime.datetime.now(datetime.timezone.utc).date()


def missing_months(spend: dict[MonthKey, float], months: list[MonthKey]) -> list[MonthKey]:
    """Months Azure returned no row for. A month with a row of 0.0 is present, not missing."""
    return [month for month in months if month not in spend]


def month_label(key: MonthKey) -> str:
    return datetime.date(int(key[:4]), int(key[4:]), 1).strftime("%b %Y")


def _month_start(key: MonthKey) -> datetime.date:
    return datetime.date(int(key[:4]), int(key[4:]), 1)


def _month_end(key: MonthKey) -> datetime.date:
    start = _month_start(key)
    following = datetime.date(start.year + start.month // 12, start.month % 12 + 1, 1)
    return following - datetime.timedelta(days=1)


def query_windows(months: list[MonthKey], size: int = WINDOW_MONTHS) -> list[list[MonthKey]]:
    return [months[i:i + size] for i in range(0, len(months), size)]


def build_query(window: list[MonthKey]) -> dict:
    return {
        "type": "ActualCost",
        "timeframe": "Custom",
        "timePeriod": {
            "from": f"{_month_start(window[0]).isoformat()}T00:00:00+00:00",
            "to": f"{_month_end(window[-1]).isoformat()}T23:59:59+00:00",
        },
        "dataset": {
            "granularity": "Monthly",
            "aggregation": {"totalCost": {"name": "PreTaxCost", "function": "Sum"}},
        },
    }


def _usage_month(value: Any) -> MonthKey:
    return re.sub(r"\D", "", str(value))[:6]


def _accumulate(result, spend: dict[MonthKey, float], currencies: set[str]) -> tuple[int, int]:
    """Fold one result page into spend; return (rows seen, rows skipped for lacking a usable month column)."""
    columns = [getattr(c, "name", "") for c in (result.columns or [])]
    seen = skipped = 0
    for raw in result.rows or []:
        seen += 1
        row = dict(zip(columns, raw, strict=False))
        month = _usage_month(row.get("UsageDate") or row.get("BillingMonth"))
        if not month:
            skipped += 1
            continue
        spend[month] = spend.get(month, 0.0) + float(row.get("PreTaxCost") or row.get("Cost") or 0.0)
        if row.get("Currency"):
            currencies.add(str(row["Currency"]))
    return seen, skipped


def collect_subscription_spend(
    client, subscription_id: str, months: list[MonthKey], diagnostics: list[str] | None = None
) -> tuple[dict[MonthKey, float], set[str]]:
    notes = diagnostics if diagnostics is not None else []
    scope = f"/subscriptions/{subscription_id}"
    spend: dict[MonthKey, float] = {}
    currencies: set[str] = set()
    for window in query_windows(months):
        body = build_query(window)
        result = cost_management_export.call_with_throttle_retry(
            lambda body=body: client.query.usage(scope=scope, parameters=body), "query.usage"
        )
        if result is None:
            log.info("%s %s..%s: Cost Management answered 204 (no rows)", scope, window[0], window[-1])
            notes.append(f"{subscription_id} {window[0]}..{window[-1]}: Azure answered 'no content' (204)")
        while result is not None:
            seen, skipped = _accumulate(result, spend, currencies)
            columns = [getattr(c, "name", "") for c in (result.columns or [])]
            log.info("%s %s..%s: %d row(s), columns %s", scope, window[0], window[-1], seen, columns)
            notes.append(
                f"{subscription_id} {window[0]}..{window[-1]}: {seen} row(s), "
                f"{skipped} unusable, columns {columns}"
            )
            if skipped:
                log.warning(
                    "%s: %d of %d row(s) had no usable UsageDate/BillingMonth and were skipped; columns were %s",
                    scope, skipped, seen, columns,
                )
            if not result.next_link:
                break
            next_link = result.next_link
            result = cost_management_export.call_with_throttle_retry(
                lambda link=next_link, body=body: cost_management_export._next_page(client, link, body),
                "query.usage(nextLink)",
            )
    return spend, currencies


def _no_rows_record(sub_id: str, month: MonthKey) -> dict[str, str]:
    return {
        "Scope": f"/subscriptions/{sub_id} month {month[:4]}-{month[4:]}",
        "Operation": "query.usage",
        "Error Code": NO_ROWS_CODE,
        "Message": f"{month_label(month)}: no cost rows returned",
    }


def collect_spend(
    subscriptions: list[tuple[str, str]], months: list[MonthKey], errors: list,
    diagnostics: list[str] | None = None, failed_ids: set[str] | None = None,
) -> tuple[list[tuple[str, dict[MonthKey, float]]], set[str]]:
    """Query every subscription. A failed call is an Errors row (or a raise when all fail);
    a month with no rows is a different Errors row and never becomes 0.00."""
    client = utils.get_azure_client("costmanagement")
    rows: list[tuple[str, dict[MonthKey, float]]] = []
    currencies: set[str] = set()
    last_failure: HttpResponseError | None = None
    for sub_id, sub_name in subscriptions:
        log.info("Querying %d months of cost for subscription %s", len(months), sub_id)
        try:
            spend, seen = collect_subscription_spend(client, sub_id, months, diagnostics)
        except HttpResponseError as exc:
            errors.append(utils.error_record(f"/subscriptions/{sub_id}", "query.usage", exc))
            log.warning("Cost query failed for %s: %s", sub_name, exc)
            if failed_ids is not None:
                failed_ids.add(sub_id)
            last_failure = exc
            continue
        gaps = missing_months(spend, months)
        for month in gaps:
            errors.append(_no_rows_record(sub_id, month))
        if gaps and len(gaps) == len(months):
            message = (f"{sub_name} ({sub_id}): no cost rows returned for any month, "
                       f"{month_label(months[0])} to {month_label(months[-1])}; left blank, not 0.00")
            log.warning(message)
            print(f"WARNING: {message}")
        else:
            for month in gaps:
                message = f"{sub_name} ({sub_id}): no cost rows returned for {month_label(month)}; left blank, not 0.00"
                log.warning(message)
                print(f"WARNING: {message}")
        rows.append((sub_name, spend))
        currencies |= seen
    if not rows and last_failure is not None:
        raise last_failure
    return rows, currencies


def ordered_rows(
    rows: list[tuple[str, dict[MonthKey, float]]], months: list[MonthKey]
) -> list[tuple[str, dict[MonthKey, float]]]:
    latest = months[-1]
    return sorted(rows, key=lambda row: (-row[1].get(latest, 0.0), row[0].lower()))


def _side() -> Side:
    return Side(style="thin", color=BORDER_COLOR)


def _border() -> Border:
    return Border(left=_side(), right=_side(), top=_side(), bottom=_side())


def _fill(color: str) -> PatternFill:
    return PatternFill("solid", fgColor=color)


def _title_bar(ws, text: str, last_col: int) -> None:
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    cell = ws.cell(row=1, column=1, value=text)
    cell.font = Font(name="Calibri", size=14, bold=True, color=WHITE)
    cell.fill = _fill(TITLE_FILL)
    cell.alignment = Alignment(horizontal="left")
    ws.row_dimensions[1].height = 24


def _header_cell(ws, column: int, text: str, fill: str = HEADER_FILL) -> None:
    cell = ws.cell(row=2, column=column, value=text)
    cell.font = Font(name="Calibri", size=11, bold=True, color=WHITE)
    cell.fill = _fill(fill)
    cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    cell.border = _border()


def _note(ws, row: int, text: str, last_col: int) -> None:
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=last_col)
    cell = ws.cell(row=row, column=1, value=text)
    cell.font = Font(name="Calibri", size=9, italic=True, color=NOTE_FONT)
    cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)


def _money_cell(ws, row: int, column: int, value: Any, number_format: str, *, bold: bool = False,
                fill: str | None = None, color: str | None = None, italic: bool = False) -> None:
    cell = ws.cell(row=row, column=column, value=value)
    cell.font = Font(name="Calibri", size=11, bold=bold, italic=italic, color=color)
    cell.number_format = number_format
    cell.alignment = Alignment(horizontal="right")
    cell.border = _border()
    if fill:
        cell.fill = _fill(fill)


def _label_cell(ws, row: int, text: str, *, bold: bool = False, fill: str | None = None,
                left: bool = False, color: str | None = None) -> None:
    cell = ws.cell(row=row, column=1, value=text)
    cell.font = Font(name="Calibri", size=11, bold=bold, color=color)
    cell.border = _border()
    if left:
        cell.alignment = Alignment(horizontal="left")
    if fill:
        cell.fill = _fill(fill)


def _change_formula(current: str, previous: str, current_missing: str, previous_missing: str) -> str:
    """Blank when either total is understated by a missing month, so a gap never reads as a spend drop."""
    return (f'=IF(OR({previous}=0,{current_missing}>0,{previous_missing}>0),"",'
            f'({current}-{previous})/{previous})')


def _title(prefix: str, body: str, currency: str) -> str:
    return " ".join(part for part in (prefix.strip(), f"{body} — Actual Cost ({currency})") if part)


def _missing_text(spend: dict[MonthKey, float], months: list[MonthKey]) -> str:
    return ", ".join(month_label(m) for m in missing_months(spend, months))


def _build_main_sheet(ws, rows, months, prefix: str, currency: str, number_format: str) -> int:
    month_cols = len(months) + 1
    missing_col = month_cols + 1
    _title_bar(ws, _title(prefix, "Azure Monthly Spend by Subscription", currency), missing_col)

    _header_cell(ws, 1, "Azure Subscription")
    for offset, month in enumerate(months):
        _header_cell(ws, offset + 2, month_label(month), BASE_HEADER_FILL if offset == 0 else HEADER_FILL)
    _header_cell(ws, missing_col, MISSING_HEADER)

    first_data = 3
    for index, (name, spend) in enumerate(rows):
        row = first_data + index
        zebra = ZEBRA_FILL if index % 2 else None
        _label_cell(ws, row, utils._guard_formula(name), fill=zebra, left=True)
        for offset, month in enumerate(months):
            column = offset + 2
            if month not in spend:
                _money_cell(ws, row, column, None, number_format, fill=MISSING_FILL)
            elif offset == 0:
                _money_cell(ws, row, column, spend[month], number_format,
                            fill=BASE_CELL_FILL, color=BASE_CELL_FONT, italic=True)
            else:
                _money_cell(ws, row, column, spend[month], number_format, fill=zebra)
        gaps = ws.cell(row=row, column=missing_col, value=_missing_text(spend, months) or None)
        gaps.font = Font(name="Calibri", size=10, color=BLACK)
        gaps.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
        gaps.border = _border()
        if gaps.value:
            gaps.fill = _fill(MISSING_FILL)

    last_data = first_data + len(rows) - 1
    total_row = last_data + 1
    change_row = total_row + 1
    missing_row = total_row + 2
    _label_cell(ws, total_row, "TOTAL", bold=True, fill=TOTAL_FILL)
    _label_cell(ws, change_row, "Month-over-month change (%)", bold=True)
    _label_cell(ws, missing_row, MISSING_ROW_LABEL, bold=True)
    for offset in range(len(months)):
        column = offset + 2
        letter = get_column_letter(column)
        _money_cell(ws, total_row, column, f"=SUM({letter}{first_data}:{letter}{last_data})",
                    number_format, bold=True, fill=TOTAL_FILL)
        _money_cell(ws, missing_row, column, f"=COUNTBLANK({letter}{first_data}:{letter}{last_data})",
                    "0", bold=True)
        if offset == 0:
            base = ws.cell(row=change_row, column=column, value="MoM base")
            base.font = Font(name="Calibri", size=11, italic=True, color=BASE_CELL_FONT)
            base.fill = _fill(BASE_CELL_FILL)
            base.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            base.border = _border()
        else:
            previous = get_column_letter(column - 1)
            _money_cell(ws, change_row, column,
                        _change_formula(f"{letter}{total_row}", f"{previous}{total_row}",
                                        f"{letter}{missing_row}", f"{previous}{missing_row}"),
                        CHANGE_FORMAT, bold=True, fill=CHANGE_FILL)

    _note(ws, missing_row + 2,
          "Source: StratusScan billing-monthly-spend export (Azure Cost Management Query API, "
          f"ActualCost, monthly), one query per subscription, {len(rows)} subscription(s). "
          "A shaded blank cell means Azure returned no cost rows for that month; it is not zero. "
          "TOTAL for such a month excludes that subscription, and its month-over-month change is left blank.",
          missing_col)
    ws.row_dimensions[missing_row + 2].height = 40
    ws.column_dimensions["A"].width = 34
    for column in range(2, month_cols + 1):
        ws.column_dimensions[get_column_letter(column)].width = 14
    ws.column_dimensions[get_column_letter(missing_col)].width = 30
    ws.freeze_panes = "B3"
    return total_row


def _build_summary_sheet(ws, subscription_count: int, months, total_row: int, prefix: str,
                         currency: str, number_format: str) -> None:
    shown = months[-SUMMARY_MONTHS:]
    first_main_col = len(months) + 2 - len(shown)
    last_col = len(shown) + 1
    main_missing_row = total_row + 2
    _title_bar(ws, _title(prefix, "Azure Monthly Spend — Summary", currency), last_col)

    _header_cell(ws, 1, "Cloud Service Provider")
    for offset, month in enumerate(shown):
        _header_cell(ws, offset + 2, month_label(month))

    plural = "subscription" if subscription_count == 1 else "subscriptions"
    _label_cell(ws, 3, f"Microsoft Azure ({subscription_count} {plural})", left=True, color=BLACK)
    _label_cell(ws, 4, "TOTAL CSP SPEND", bold=True, fill=TOTAL_FILL)
    _label_cell(ws, 5, "Month-over-month change (%)", bold=True)
    _label_cell(ws, 6, MISSING_ROW_LABEL, bold=True)
    quoted = f"'{MAIN_SHEET}'"
    for offset in range(len(shown)):
        column = offset + 2
        letter = get_column_letter(column)
        source = get_column_letter(first_main_col + offset)
        _money_cell(ws, 3, column, f"={quoted}!{source}{total_row}", number_format)
        _money_cell(ws, 4, column, f"=SUM({letter}3:{letter}3)", number_format,
                    bold=True, fill=TOTAL_FILL)
        _money_cell(ws, 6, column, f"={quoted}!{source}{main_missing_row}", "0", bold=True)
        if offset == 0:
            previous_source = get_column_letter(first_main_col - 1)
            previous = f"{quoted}!{previous_source}{total_row}"
            previous_missing = f"{quoted}!{previous_source}{main_missing_row}"
        else:
            previous = f"{get_column_letter(column - 1)}4"
            previous_missing = f"{get_column_letter(column - 1)}6"
        _money_cell(ws, 5, column, _change_formula(f"{letter}4", previous, f"{letter}6", previous_missing),
                    CHANGE_FORMAT, bold=True, fill=CHANGE_FILL)

    _note(ws, 8, f"Totals link to the '{MAIN_SHEET}' sheet. A month with subscriptions that returned no "
                 "cost rows is understated, and its month-over-month change is left blank.", last_col)
    ws.row_dimensions[8].height = 30
    ws.column_dimensions["A"].width = 48
    for column in range(2, last_col + 1):
        ws.column_dimensions[get_column_letter(column)].width = 14
    ws.freeze_panes = "B3"


@dataclass
class AboutInfo:
    """What the About sheet states; the exporter fills it from what it actually ran."""

    generated: datetime.datetime
    environment: str
    subscriptions: list[tuple[str, str, str]] = field(default_factory=list)  # (id, name, status)


def _sdk_version() -> str:
    try:
        return _dist_version("azure-mgmt-costmanagement")
    except PackageNotFoundError:
        return "not installed"


def _build_about_sheet(ws, about: AboutInfo, months: list[MonthKey], rows, currency: str) -> None:
    gaps = sum(len(missing_months(spend, months)) for _, spend in rows)
    facts = [
        ("Report", "Azure Monthly Spend by Subscription (StratusScan billing-monthly-spend export)"),
        ("Tool version", f"StratusScanCLI-Azure {utils.get_version()}"),
        ("Generated (UTC)", about.generated.strftime("%Y-%m-%d %H:%M:%S UTC")),
        ("Cloud environment", about.environment),
        ("Cost metric", "Actual cost: Query API type ActualCost, aggregation PreTaxCost (Sum). Not amortized. "
                        "Cost Management data excludes credits, tax and some purchases, so a month can differ "
                        "from the invoice."),
        ("Query", "Cost Management Query API, POST {scope}/providers/Microsoft.CostManagement/query, "
                  "scope /subscriptions/{id}, timeframe Custom, granularity Monthly, no grouping, "
                  f"{WINDOW_MONTHS}-month windows merged by month. SDK: azure-mgmt-costmanagement {_sdk_version()}."),
        ("Months covered", f"{month_label(months[0])} to {month_label(months[-1])}: {len(months)} complete "
                           "calendar months (UTC). The current partial month is excluded."),
        ("Currency", currency),
        ("Months with no data", f"{gaps} subscription-month(s). Blank shaded cells on the "
                                f"'{MAIN_SHEET}' sheet were not returned by Azure and are not zero; each also has an "
                                "Errors sheet row."),
    ]
    ws.append(["Item", "Detail"])
    for label, value in facts:
        ws.append([label, utils._guard_formula(value)])
    ws.append([])
    ws.append(["Subscriptions covered", f"{len(about.subscriptions)} in scope"])
    ws.append(["Subscription", "Status"])
    header_rows = [1, len(facts) + 3]
    for sub_id, name, status in about.subscriptions:
        ws.append([utils._guard_formula(f"{name} ({sub_id})"), status])
    for row in header_rows:
        for cell in ws[row]:
            cell.font = Font(name="Calibri", size=11, bold=True, color=WHITE)
            cell.fill = _fill(HEADER_FILL)
    ws.cell(row=len(facts) + 2, column=1).font = Font(name="Calibri", size=11, bold=True)
    ws.column_dimensions["A"].width = 34
    ws.column_dimensions["B"].width = 110
    for row in ws.iter_rows(min_row=1, max_row=ws.max_row, min_col=1, max_col=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)


def build_workbook(rows, months: list[MonthKey], prefix: str = "", currency: str = "USD",
                   about: AboutInfo | None = None) -> Workbook:
    number_format = CURRENCY_FORMAT if currency == "USD" else PLAIN_FORMAT
    wb = Workbook()
    summary = wb.active
    summary.title = SUMMARY_SHEET
    main = wb.create_sheet(MAIN_SHEET)
    total_row = _build_main_sheet(main, rows, months, prefix, currency, number_format)
    _build_summary_sheet(summary, len(rows), months, total_row, prefix, currency, number_format)
    if about is not None:
        _build_about_sheet(wb.create_sheet(ABOUT_SHEET), about, months, rows, currency)
    return wb


def _append_errors_sheet(wb: Workbook, errors: list) -> None:
    ws = wb.create_sheet("Errors")
    ws.append(list(utils.ERROR_COLUMNS))
    for record in errors:
        ws.append([utils._guard_formula(record.get(column, "")) for column in utils.ERROR_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for letter, width in zip("ABCD", (48, 24, 28, 100), strict=False):
        ws.column_dimensions[letter].width = width


def _currency_of(currencies: set[str], errors: list) -> str:
    if not currencies:
        return "USD"
    primary = "USD" if "USD" in currencies else sorted(currencies)[0]
    if len(currencies) > 1:
        errors.append({
            "Scope": "tenant",
            "Operation": "currency check",
            "Error Code": "MixedCurrencies",
            "Message": f"Subscriptions bill in {', '.join(sorted(currencies))}; "
                       f"totals add them together without conversion.",
        })
    return primary


def _filename_label(subscriptions: list[tuple[str, str]]) -> str:
    return subscriptions[0][1] if len(subscriptions) == 1 else "ALL-SUBSCRIPTIONS"


def _subscription_statuses(subscriptions, rows, months, failed_ids: set[str]) -> list[tuple[str, str, str]]:
    gaps_by_name: dict[str, int] = {}
    for name, spend in rows:
        gaps_by_name[name] = gaps_by_name.get(name, 0) + len(missing_months(spend, months))
    statuses = []
    for sub_id, name in subscriptions:
        if sub_id in failed_ids:
            status = "FAILED: cost query rejected (see Errors sheet)"
        elif gaps_by_name.get(name):
            status = "Queried; some months returned no cost rows (see Errors sheet)"
        else:
            status = "Queried; all months returned"
        statuses.append((sub_id, name, status))
    return statuses


def main(subscription_id: str, subscription_name: str) -> utils.ExportResult:
    environment = utils.detect_environment()
    if not utils.is_service_available_in_environment("costmanagement", environment):
        sys.exit(0)

    subscriptions = utils.get_scope_subscriptions(subscription_id, subscription_name)
    months = month_window(today_utc())
    errors: list = []
    diagnostics: list[str] = []
    failed_ids: set[str] = set()
    rows, currencies = collect_spend(subscriptions, months, errors, diagnostics, failed_ids)
    if not any(spend for _, spend in rows):
        print(NO_DATA_HINT)
        print(f"Queried {len(subscriptions)} subscription(s), months {months[0]}..{months[-1]}:")
        for note in diagnostics:
            print(f"  {note}")
        for record in errors:
            if record["Error Code"] != NO_ROWS_CODE:
                print(f"  {record['Scope']}: {record['Error Code']} {record['Message']}")
        if failed_ids:
            raise utils.NoResourcesFound("billing data for the subscriptions that could be queried")
        raise utils.NoResourcesFound("billing data")

    currency = _currency_of(currencies, errors)
    prefix = str(utils.get_config().get(TITLE_PREFIX_KEY, "") or "")
    ordered = ordered_rows(rows, months)
    about = AboutInfo(
        generated=datetime.datetime.now(datetime.timezone.utc),
        environment=environment,
        subscriptions=_subscription_statuses(subscriptions, rows, months, failed_ids),
    )
    wb = build_workbook(ordered, months, prefix, currency, about)
    if errors:
        _append_errors_sheet(wb, errors)

    filename = utils.create_export_filename(
        _filename_label(subscriptions), "billing-monthly-spend", f"{len(months)}-months"
    )
    wb.save(filename)
    print(f"Exported {len(rows)} subscription row(s) × {len(months)} months → {filename}")
    log.info("Export complete: %d subscriptions, %d months, %d error row(s)", len(rows), len(months), len(errors))
    return utils.ExportResult(rows=len(rows), filename=filename, errors=errors)


if __name__ == "__main__":
    import runner

    runner.run_exporter(main, "billing-monthly-spend")
