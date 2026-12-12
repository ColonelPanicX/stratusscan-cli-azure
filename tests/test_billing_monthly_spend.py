"""Billing monthly spend exporter — month window, query shape, missing-month handling, workbook layout. Fake Cost Management client, no live Azure."""

import datetime
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

openpyxl = pytest.importorskip("openpyxl")
azure_core = pytest.importorskip("azure.core.exceptions")

import billing_monthly_spend_export as billing  # noqa: E402

import utils  # noqa: E402

MONTHS = billing.month_window(datetime.date(2026, 9, 15))


def _in_latest_window(rows):
    """Cost Management answers each date window separately: only the window holding the latest month has this spend."""
    latest = billing.query_windows(MONTHS)[-1]
    start = f"{latest[0][:4]}-{latest[0][4:]}"

    def answer(body):
        return _result(rows) if body["timePeriod"]["from"].startswith(start) else _result([])

    return answer


def _months_between(body):
    start, end = body["timePeriod"]["from"][:7], body["timePeriod"]["to"][:7]
    return [m for m in MONTHS if f"{m[:4]}-{m[4:]}" >= start and f"{m[:4]}-{m[4:]}" <= end]


def _every_month(cost=1.0, skip=()):
    """An answer carrying one row per requested month, except the months in `skip`."""

    def answer(body):
        return _result([[cost, int(m + "01"), "USD"] for m in _months_between(body) if m not in skip])

    return answer


def _result(rows, next_link=None, currency=True):
    names = ["PreTaxCost", "UsageDate"] + (["Currency"] if currency else [])
    return SimpleNamespace(columns=[SimpleNamespace(name=n) for n in names], rows=rows, next_link=next_link)


class _FakeCostClient:
    """query.usage answers per subscription scope; a callable answer sees the request body."""

    def __init__(self, answers, pages=()):
        self._answers = answers
        self._pages = list(pages)
        self.usage_calls = []
        self.requests = []
        self.query = SimpleNamespace(usage=self._usage)

    def _usage(self, scope, parameters):
        self.usage_calls.append((scope, parameters))
        answer = self._answers[scope]
        answer = answer(parameters) if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        return answer

    def send_request(self, request, **kwargs):
        self.requests.append(request)
        return self._pages.pop(0)


class _Page:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _denied():
    return azure_core.HttpResponseError(message="AuthorizationFailed")


# --- month window and query shape ------------------------------------------------


def test_month_window_is_twelve_closed_months_ending_with_the_last_complete_one():
    window = billing.month_window(datetime.date(2026, 10, 7))
    assert len(window) == 12
    assert (window[0], window[-1]) == ("202510", "202609")
    assert "202610" not in window


def test_month_window_excludes_the_current_partial_month_on_its_first_and_last_day():
    assert billing.month_window(datetime.date(2026, 10, 1))[-1] == "202609"
    assert billing.month_window(datetime.date(2026, 10, 31))[-1] == "202609"


def test_month_window_crosses_a_year_boundary_in_january():
    window = billing.month_window(datetime.date(2026, 1, 15))
    assert (window[0], window[-1]) == ("202501", "202512")
    assert window == sorted(window) and len(set(window)) == 12


def test_month_window_in_december_ends_in_november_of_the_same_year():
    window = billing.month_window(datetime.date(2026, 12, 31))
    assert (window[0], window[-1]) == ("202512", "202611")


def test_month_window_is_contiguous_across_the_year_end():
    window = billing.month_window(datetime.date(2026, 3, 9))
    assert window[:4] == ["202503", "202504", "202505", "202506"] and window[-1] == "202602"
    assert "202601" in window and "202512" in window


def test_twelve_months_are_queried_in_two_windows_of_six():
    windows = billing.query_windows(MONTHS)
    assert [len(w) for w in windows] == [6, 6]
    assert [m for w in windows for m in w] == MONTHS


def test_today_utc_is_a_date():
    assert isinstance(billing.today_utc(), datetime.date)


def test_query_asks_for_monthly_actual_cost_over_whole_calendar_months():
    body = billing.build_query(["202601", "202602"])
    assert body["type"] == "ActualCost"
    assert body["timeframe"] == "Custom"
    assert body["timePeriod"] == {"from": "2026-01-01T00:00:00+00:00", "to": "2026-02-28T23:59:59+00:00"}
    assert body["dataset"]["granularity"] == "Monthly"
    assert body["dataset"]["aggregation"] == {"totalCost": {"name": "PreTaxCost", "function": "Sum"}}
    assert "grouping" not in body["dataset"]


def test_query_end_date_honors_leap_years():
    assert billing.build_query(["202402"])["timePeriod"]["to"].startswith("2024-02-29")


# --- collection ------------------------------------------------------------------


def test_spend_from_every_window_is_merged_by_month():
    window_one, window_two = billing.query_windows(MONTHS)

    def answer(body):
        first = body["timePeriod"]["from"][:7].replace("-", "")
        month = window_one[0] if first == window_one[0] else window_two[0]
        return _result([[10.0, int(month + "01"), "USD"], [2.5, int(month + "01"), "USD"]])

    client = _FakeCostClient({"/subscriptions/s1": answer})
    spend, currencies = billing.collect_subscription_spend(client, "s1", MONTHS)

    assert spend == {window_one[0]: 12.5, window_two[0]: 12.5}
    assert currencies == {"USD"}
    assert len(client.usage_calls) == 2


def test_usage_date_is_read_from_ints_and_iso_strings():
    client = _FakeCostClient({"/subscriptions/s1": _result([[1.0, 20260801, "USD"], [2.0, "2026-08-01T00:00:00", "USD"]])})
    spend, _ = billing.collect_subscription_spend(client, "s1", ["202608"])
    assert spend == {"202608": 3.0}


def test_next_link_pages_are_re_posted_with_the_same_body():
    pytest.importorskip("azure.mgmt.costmanagement.models")
    page = {"properties": {
        "columns": [{"name": "PreTaxCost", "type": "Number"}, {"name": "UsageDate", "type": "Number"}],
        "rows": [[4.0, 20260801]], "nextLink": None,
    }}
    client = _FakeCostClient(
        {"/subscriptions/s1": _result([[1.0, 20260801, "USD"]], next_link="https://management.azure.com/next")},
        pages=[_Page(page)],
    )
    spend, _ = billing.collect_subscription_spend(client, "s1", ["202608"])

    assert spend == {"202608": 5.0}
    (request,) = client.requests
    assert request.method == "POST" and request.url == "https://management.azure.com/next"
    assert json.loads(request.content) == client.usage_calls[0][1]


def test_a_204_window_contributes_no_spend():
    client = _FakeCostClient({"/subscriptions/s1": None})
    assert billing.collect_subscription_spend(client, "s1", MONTHS) == ({}, set())


def test_a_denied_subscription_is_recorded_and_the_rest_still_export(monkeypatch):
    client = _FakeCostClient({
        "/subscriptions/ok": _every_month(5.0),
        "/subscriptions/denied": _denied(),
    })
    monkeypatch.setattr(utils, "get_azure_client", lambda *a, **k: client)
    errors = []
    failed = set()

    rows, currencies = billing.collect_spend([("denied", "Denied"), ("ok", "Ok")], MONTHS, errors, failed_ids=failed)

    assert [name for name, _ in rows] == ["Ok"]
    assert [e["Scope"] for e in errors] == ["/subscriptions/denied"]
    assert failed == {"denied"}
    assert currencies == {"USD"}


def test_every_subscription_denied_fails_the_run_instead_of_reporting_empty(monkeypatch):
    client = _FakeCostClient({"/subscriptions/a": _denied(), "/subscriptions/b": _denied()})
    monkeypatch.setattr(utils, "get_azure_client", lambda *a, **k: client)
    errors = []

    with pytest.raises(azure_core.HttpResponseError):
        billing.collect_spend([("a", "A"), ("b", "B")], MONTHS, errors)
    assert len(errors) == 2


def test_a_month_with_no_rows_is_left_out_of_the_spend_and_recorded(monkeypatch, capsys, caplog):
    client = _FakeCostClient({"/subscriptions/s1": _every_month(2.0, skip={MONTHS[-1]})})
    monkeypatch.setattr(utils, "get_azure_client", lambda *a, **k: client)
    errors = []

    with caplog.at_level("WARNING"):
        rows, _ = billing.collect_spend([("s1", "Sub One")], MONTHS, errors)

    (_, spend), = rows
    assert MONTHS[-1] not in spend and billing.missing_months(spend, MONTHS) == [MONTHS[-1]]
    assert all(spend[m] == 2.0 for m in MONTHS[:-1])
    (record,) = errors
    assert record == {
        "Scope": "/subscriptions/s1 month 2026-08", "Operation": "query.usage",
        "Error Code": "NoCostRows", "Message": "Aug 2026: no cost rows returned",
    }
    out = capsys.readouterr().out
    assert "Sub One" in out and "Aug 2026" in out and "left blank, not 0.00" in out
    assert "Sub One" in caplog.text and "Aug 2026" in caplog.text and "not 0.00" in caplog.text


def test_a_present_month_costing_zero_is_not_missing():
    spend = dict.fromkeys(MONTHS, 0.0)
    assert billing.missing_months(spend, MONTHS) == []


def test_a_failed_call_is_recorded_as_a_failure_not_as_missing_months(monkeypatch):
    client = _FakeCostClient({"/subscriptions/ok": _every_month(), "/subscriptions/bad": _denied()})
    monkeypatch.setattr(utils, "get_azure_client", lambda *a, **k: client)
    errors = []

    billing.collect_spend([("bad", "Bad"), ("ok", "Ok")], MONTHS, errors)

    assert [e["Scope"] for e in errors] == ["/subscriptions/bad"]
    assert errors[0]["Error Code"] != "NoCostRows"


def test_rows_are_ordered_by_latest_month_descending_then_name():
    latest = MONTHS[-1]
    rows = [("small", {latest: 1.0}), ("zeta", {latest: 5.0}), ("alpha", {latest: 5.0}), ("big", {latest: 50.0})]
    assert [n for n, _ in billing.ordered_rows(rows, MONTHS)] == ["big", "alpha", "zeta", "small"]


# --- workbook layout -------------------------------------------------------------


def _workbook(count=3, prefix="FCC", currency="USD", about=None):
    rows = [(f"SUB-{i}", {m: float(i + 1) for m in MONTHS}) for i in range(count)]
    return billing.build_workbook(billing.ordered_rows(rows, MONTHS), MONTHS, prefix, currency, about)


def _about(subscriptions=(("s1", "Alpha", "Queried; all months returned"),)):
    return billing.AboutInfo(
        generated=datetime.datetime(2026, 12, 11, 15, 30, 5, tzinfo=datetime.timezone.utc),
        environment="government",
        subscriptions=list(subscriptions),
    )


def test_workbook_has_summary_then_monthly_sheet():
    assert _workbook().sheetnames == ["Azure Summary", "Azure Monthly Spend"]


def test_workbook_with_about_info_adds_an_about_sheet_last():
    assert _workbook(about=_about()).sheetnames == ["Azure Summary", "Azure Monthly Spend", "About"]


def test_monthly_sheet_layout_matches_the_tracker_template():
    ws = _workbook(count=3)["Azure Monthly Spend"]
    assert ws["A1"].value == "FCC Azure Monthly Spend by Subscription — Actual Cost (USD)"
    assert {str(r) for r in ws.merged_cells.ranges} == {"A1:N1", "A10:N10"}
    assert ws["A2"].value == "Azure Subscription"
    assert [ws.cell(row=2, column=c).value for c in (2, 13, 14)] == ["Sep 2025", "Aug 2026", "Missing Months"]
    assert ws["B2"].fill.fgColor.rgb == "FF808080" and ws["C2"].fill.fgColor.rgb == "FF1F3864"
    assert ws["B3"].fill.fgColor.rgb == "FFEDEDED" and ws["B3"].font.i
    assert ws["A4"].fill.fgColor.rgb == "FFF2F5FB" and ws["A3"].fill.fill_type is None
    assert ws["A6"].value == "TOTAL" and ws["C6"].value == "=SUM(C3:C5)"
    assert ws["B7"].value == "MoM base"
    assert ws["C7"].value == '=IF(OR(B6=0,C8>0,B8>0),"",(C6-B6)/B6)'
    assert ws["A8"].value == "Subscriptions with no data" and ws["C8"].value == "=COUNTBLANK(C3:C5)"
    assert ws["C7"].number_format == r"\+0.0%;\-0.0%"
    assert ws["C3"].number_format == '"$"#,##0.00'
    assert ws["A10"].value.startswith("Source: StratusScan billing-monthly-spend export")
    assert "not zero" in ws["A10"].value
    assert ws.freeze_panes == "B3"
    assert (ws.column_dimensions["A"].width, ws.column_dimensions["B"].width) == (34, 14)


def test_largest_subscription_is_listed_first():
    ws = _workbook(count=3)["Azure Monthly Spend"]
    assert [ws[f"A{r}"].value for r in (3, 4, 5)] == ["SUB-2", "SUB-1", "SUB-0"]


def test_summary_sheet_links_the_last_four_months_to_the_monthly_totals():
    ws = _workbook(count=3)["Azure Summary"]
    assert ws["A1"].value == "FCC Azure Monthly Spend — Summary — Actual Cost (USD)"
    assert [ws.cell(row=2, column=c).value for c in (2, 5)] == ["May 2026", "Aug 2026"]
    assert ws["A3"].value == "Microsoft Azure (3 subscriptions)"
    assert [ws.cell(row=3, column=c).value for c in (2, 5)] == ["='Azure Monthly Spend'!J6", "='Azure Monthly Spend'!M6"]
    assert ws["B4"].value == "=SUM(B3:B3)"
    assert ws["B5"].value == (
        "=IF(OR('Azure Monthly Spend'!I6=0,B6>0,'Azure Monthly Spend'!I8>0),\"\","
        "(B4-'Azure Monthly Spend'!I6)/'Azure Monthly Spend'!I6)"
    )
    assert ws["C5"].value == '=IF(OR(B4=0,C6>0,B6>0),"",(C4-B4)/B4)'
    assert ws["A6"].value == "Subscriptions with no data" and ws["B6"].value == "='Azure Monthly Spend'!J8"
    assert (ws.column_dimensions["A"].width, ws.freeze_panes) == (48, "B3")


def test_summary_names_a_single_subscription_in_the_singular():
    assert _workbook(count=1)["Azure Summary"]["A3"].value == "Microsoft Azure (1 subscription)"


def test_title_has_no_stray_space_without_a_prefix():
    assert _workbook(prefix="")["Azure Monthly Spend"]["A1"].value.startswith("Azure Monthly Spend by Subscription")


def test_non_usd_workbooks_do_not_claim_dollars():
    ws = _workbook(currency="EUR")["Azure Monthly Spend"]
    assert "(EUR)" in ws["A1"].value and "$" not in ws["C3"].number_format


def test_subscription_names_that_look_like_formulas_are_neutralized():
    rows = [("=HYPERLINK(\"http://x\")", dict.fromkeys(MONTHS, 1.0))]
    ws = billing.build_workbook(rows, MONTHS)["Azure Monthly Spend"]
    assert ws["A3"].value.startswith("'=")


def _gappy_workbook():
    full = dict.fromkeys(MONTHS, 3.0)
    gap = {m: 4.0 for m in MONTHS if m != MONTHS[-1]}
    return billing.build_workbook([("Full", full), ("Gappy", gap)], MONTHS, "FCC", "USD")


def test_a_missing_month_is_a_blank_shaded_cell_never_zero():
    ws = _gappy_workbook()["Azure Monthly Spend"]
    cell = ws["M4"]
    assert cell.value is None and cell.fill.fgColor.rgb == "FFFFE699"
    assert ws["M3"].value == 3.0 and ws["L4"].value == 4.0
    assert ws["M4"].number_format == '"$"#,##0.00'


def test_missing_months_column_names_the_gaps_and_stays_empty_for_complete_rows():
    ws = _gappy_workbook()["Azure Monthly Spend"]
    assert ws["N3"].value is None
    assert ws["N4"].value == "Aug 2026" and ws["N4"].fill.fgColor.rgb == "FFFFE699"


def test_missing_cells_stay_numeric_for_sums_and_are_counted():
    ws = _gappy_workbook()["Azure Monthly Spend"]
    assert ws["M5"].value == "=SUM(M3:M4)"
    assert ws["M7"].value == "=COUNTBLANK(M3:M4)"
    assert ws["L7"].value == "=COUNTBLANK(L3:L4)"


def test_month_over_month_change_is_blanked_by_the_missing_count_not_shown_as_a_drop():
    ws = _gappy_workbook()["Azure Monthly Spend"]
    assert ws["M6"].value == '=IF(OR(L5=0,M7>0,L7>0),"",(M5-L5)/L5)'


def test_about_sheet_states_metric_query_timeframe_version_cloud_and_subscriptions(monkeypatch):
    monkeypatch.setattr(utils, "get_version", lambda: "9.8.7")
    about = _about((("s1", "Alpha", "Queried; all months returned"), ("s2", "=Beta", "FAILED: cost query rejected (see Errors sheet)")))
    ws = _workbook(count=2, about=about)["About"]
    facts = {ws.cell(row=r, column=1).value: ws.cell(row=r, column=2).value for r in range(2, 12)}

    assert facts["Tool version"] == "StratusScanCLI-Azure 9.8.7"
    assert facts["Generated (UTC)"] == "2026-12-11 15:30:05 UTC"
    assert facts["Cloud environment"] == "government"
    assert "ActualCost" in facts["Cost metric"] and "PreTaxCost" in facts["Cost metric"]
    assert "timeframe Custom" in facts["Query"] and "granularity Monthly" in facts["Query"]
    assert "azure-mgmt-costmanagement" in facts["Query"]
    assert facts["Months covered"].startswith("Sep 2025 to Aug 2026: 12 complete calendar months")
    assert facts["Currency"] == "USD"
    assert facts["Months with no data"].startswith("0 subscription-month(s)")
    values = [c.value for row in ws.iter_rows() for c in row if c.value]
    assert "Alpha (s1)" in values and "'=Beta (s2)" in values
    assert "Subscriptions covered" in values and "2 in scope" in values
    assert "FAILED: cost query rejected (see Errors sheet)" in values


def test_about_sheet_counts_missing_subscription_months():
    gap = dict.fromkeys(MONTHS[:-2], 4.0)
    ws = billing.build_workbook([("Gappy", gap)], MONTHS, "", "USD", _about())["About"]
    assert any(str(c.value).startswith("2 subscription-month(s)") for row in ws.iter_rows() for c in row if c.value)


# --- end to end ------------------------------------------------------------------


@pytest.fixture
def run_main(monkeypatch, tmp_path):
    monkeypatch.setenv(utils.OUTPUT_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(utils, "detect_environment", lambda: "public")
    monkeypatch.setattr(billing, "month_window", lambda today, count=12: MONTHS)
    monkeypatch.setattr(utils, "get_config", lambda: {billing.TITLE_PREFIX_KEY: "FCC"})

    def run(answers, subscriptions):
        monkeypatch.setattr(utils, "get_azure_client", lambda *a, **k: _FakeCostClient(answers))
        monkeypatch.setenv(utils.SCOPE_SUBSCRIPTIONS_ENV, utils.encode_scope_subscriptions(subscriptions))
        return billing.main(subscriptions[0][0], subscriptions[0][1])

    return run


def test_main_writes_one_workbook_covering_every_subscription_in_scope(run_main):
    result = run_main(
        {"/subscriptions/a": _every_month(10.0), "/subscriptions/b": _every_month(30.0)},
        [("a", "Alpha"), ("b", "Beta")],
    )

    assert result.rows == 2 and result.errors == []
    assert Path(result.filename).name.startswith("ALL-SUBSCRIPTIONS-billing-monthly-spend-12-months-export-")
    wb = openpyxl.load_workbook(result.filename)
    assert wb.sheetnames == ["Azure Summary", "Azure Monthly Spend", "About"]
    ws = wb["Azure Monthly Spend"]
    assert [ws["A3"].value, ws["M3"].value, ws["A4"].value, ws["M4"].value] == ["Beta", 30.0, "Alpha", 10.0]
    assert ws["A1"].value.startswith("FCC ")


def test_main_with_one_subscription_names_the_file_after_it(run_main):
    result = run_main({"/subscriptions/a": _every_month()}, [("a", "Alpha Sub")])
    assert Path(result.filename).name.startswith("ALPHA-SUB-billing-monthly-spend-")


def test_main_adds_an_errors_sheet_when_a_subscription_is_denied(run_main):
    result = run_main(
        {"/subscriptions/a": _every_month(), "/subscriptions/b": _denied()},
        [("a", "Alpha"), ("b", "Beta")],
    )

    assert len(result.errors) == 1
    wb = openpyxl.load_workbook(result.filename)
    assert wb.sheetnames[-1] == "Errors"
    assert wb["Errors"]["A2"].value == "/subscriptions/b"
    about = [c.value for row in wb["About"].iter_rows() for c in row if c.value]
    assert "FAILED: cost query rejected (see Errors sheet)" in about


def test_main_flags_mixed_currencies_instead_of_summing_them_silently(run_main):
    def priced(currency):
        return lambda body: _result([[1.0, int(m + "01"), currency] for m in _months_between(body)])

    result = run_main(
        {"/subscriptions/a": priced("USD"), "/subscriptions/b": priced("EUR")},
        [("a", "A"), ("b", "B")],
    )
    assert [e["Error Code"] for e in result.errors] == ["MixedCurrencies"]


def test_main_with_a_missing_month_writes_a_blank_cell_and_an_errors_row(run_main, capsys):
    result = run_main({"/subscriptions/a": _every_month(5.0, skip={MONTHS[-1]})}, [("a", "Alpha")])

    assert [e["Error Code"] for e in result.errors] == ["NoCostRows"]
    assert result.errors[0]["Scope"] == "/subscriptions/a month 2026-08"
    wb = openpyxl.load_workbook(result.filename)
    ws = wb["Azure Monthly Spend"]
    assert ws["M3"].value is None and ws["L3"].value == 5.0 and ws["N3"].value == "Aug 2026"
    assert wb["Errors"]["B2"].value == "query.usage" and wb["Errors"]["D2"].value == "Aug 2026: no cost rows returned"
    assert "no cost rows returned for Aug 2026" in capsys.readouterr().out


def test_main_one_subscription_missing_entirely_flags_every_month_but_the_other_exports(run_main):
    result = run_main(
        {"/subscriptions/a": _every_month(), "/subscriptions/b": _result([])}, [("a", "Alpha"), ("b", "Beta")]
    )
    assert len(result.errors) == 12 and {e["Error Code"] for e in result.errors} == {"NoCostRows"}
    assert {e["Scope"].split(" ")[0] for e in result.errors} == {"/subscriptions/b"}


def test_main_runs_through_the_runner_as_partial_exit_4_when_a_month_is_missing(run_main, monkeypatch):
    import runner

    monkeypatch.setattr(sys, "argv", ["billing_monthly_spend_export.py"])
    monkeypatch.setenv("STRATUSSCAN_RUN_ID", "t-partial")
    monkeypatch.setattr(utils, "record_run_result", lambda **kw: None)
    monkeypatch.setattr(utils, "resolve_target_subscription", lambda: ("a", "Alpha"))
    monkeypatch.setattr(utils, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(utils, "get_azure_client", lambda *a, **k: _FakeCostClient({"/subscriptions/a": _every_month(skip={MONTHS[0]})}))
    monkeypatch.setenv(utils.SCOPE_SUBSCRIPTIONS_ENV, utils.encode_scope_subscriptions([("a", "Alpha")]))

    with pytest.raises(SystemExit) as exit_info:
        runner.run_exporter(billing.main, "billing-monthly-spend")
    assert exit_info.value.code == runner.EXIT_PARTIAL == 4


def test_main_with_every_month_missing_everywhere_is_empty_not_a_zero_workbook(run_main, tmp_path):
    with pytest.raises(utils.NoResourcesFound):
        run_main({"/subscriptions/a": None, "/subscriptions/b": _result([])}, [("a", "Alpha"), ("b", "Beta")])
    assert list(tmp_path.glob("*.xlsx")) == []


def test_main_http_failure_on_every_subscription_is_failed_not_empty(run_main, tmp_path):
    with pytest.raises(azure_core.HttpResponseError):
        run_main({"/subscriptions/a": _denied(), "/subscriptions/b": _denied()}, [("a", "Alpha"), ("b", "Beta")])
    assert list(tmp_path.glob("*.xlsx")) == []


def test_a_subscription_with_no_rows_at_all_gets_one_screen_warning_not_twelve(run_main, capsys):
    with pytest.raises(utils.NoResourcesFound):
        run_main({"/subscriptions/a": None}, [("a", "Alpha")])
    out = capsys.readouterr().out
    assert out.count("WARNING: Alpha (a)") == 1
    assert "Sep 2025 to Aug 2026" in out


def test_main_zero_rows_from_a_204_is_distinct_from_a_failed_call(run_main, capsys):
    with pytest.raises(utils.NoResourcesFound):
        run_main({"/subscriptions/a": None}, [("a", "Alpha")])
    assert "204" in capsys.readouterr().out


def test_main_with_no_spend_anywhere_is_empty_and_writes_nothing(run_main, tmp_path):
    with pytest.raises(utils.NoResourcesFound):
        run_main({"/subscriptions/a": _result([])}, [("a", "Alpha")])
    assert list(tmp_path.glob("*.xlsx")) == []


def test_run_directly_covers_only_the_targeted_subscription(monkeypatch):
    monkeypatch.delenv(utils.SCOPE_SUBSCRIPTIONS_ENV, raising=False)
    assert utils.get_scope_subscriptions("s1", "One") == [("s1", "One")]


def test_scope_subscriptions_round_trip_and_ignore_garbage(monkeypatch):
    pairs = [("s1", "One"), ("s2", "Two")]
    monkeypatch.setenv(utils.SCOPE_SUBSCRIPTIONS_ENV, utils.encode_scope_subscriptions(pairs))
    assert utils.get_scope_subscriptions("x", "X") == pairs
    monkeypatch.setenv(utils.SCOPE_SUBSCRIPTIONS_ENV, "not json")
    assert utils.get_scope_subscriptions("x", "X") == [("x", "X")]


def test_rows_without_a_usable_usage_date_are_skipped_loudly(caplog):
    client = _FakeCostClient({"/subscriptions/s1": SimpleNamespace(
        columns=[SimpleNamespace(name="PreTaxCost"), SimpleNamespace(name="Currency")],
        rows=[[5.0, "USD"]], next_link=None,
    )})

    with caplog.at_level("WARNING"):
        spend, _ = billing.collect_subscription_spend(client, "s1", ["202608"])

    assert spend == {}
    assert "no usable UsageDate/BillingMonth" in caplog.text and "PreTaxCost" in caplog.text


def test_no_data_prints_what_to_check_before_exiting_empty(run_main, capsys):
    with pytest.raises(utils.NoResourcesFound):
        run_main({"/subscriptions/a": _result([])}, [("a", "Alpha")])
    assert "Cost Management Reader" in capsys.readouterr().out


def test_empty_result_prints_what_each_query_returned(run_main, capsys):
    with pytest.raises(utils.NoResourcesFound):
        run_main({"/subscriptions/a": _result([])}, [("a", "Alpha")])
    out = capsys.readouterr().out
    assert "a 202509..202602" in out and "a 202603..202608" in out
    assert "0 row(s)" in out and "PreTaxCost" in out


def test_billing_month_column_is_read_when_azure_names_it_instead_of_usage_date():
    result = SimpleNamespace(
        columns=[SimpleNamespace(name=n) for n in ("PreTaxCost", "BillingMonth", "Currency")],
        rows=[[7.0, "2026-08-01T00:00:00", "USD"], [1.5, "2026-08-01T00:00:00", "USD"], [2.0, "2026-07-01T00:00:00", "USD"]],
        next_link=None,
    )
    client = _FakeCostClient({"/subscriptions/s1": result})

    spend, currencies = billing.collect_subscription_spend(client, "s1", ["202607", "202608"])

    assert spend == {"202608": 8.5, "202607": 2.0}
    assert currencies == {"USD"}
