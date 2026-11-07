from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from trading_system.risk.lrs import (
    LRSCheck,
    LRSConfig,
    LRSLedger,
    LRSLedgerError,
    LRSLimitError,
    LRSSummary,
    Remittance,
    financial_year,
    financial_year_bounds,
)

D = Decimal
TODAY = date(2026, 11, 7)


def make_ledger(config: LRSConfig | None = None, path: Path | None = None) -> LRSLedger:
    return LRSLedger(config, path, today=lambda: TODAY)


def rem(
    rid: str,
    on: date,
    inr: str,
    usd: str,
    purpose: str = "investment",
    note: str = "",
) -> Remittance:
    return Remittance(rid, on, D(inr), D(usd), purpose, note)


@pytest.mark.parametrize(
    ("d", "start_month", "expected"),
    [
        (date(2026, 11, 7), 4, "FY2026-27"),
        (date(2027, 3, 31), 4, "FY2026-27"),
        (date(2027, 4, 1), 4, "FY2027-28"),
        (date(2026, 4, 1), 4, "FY2026-27"),
        (date(2026, 3, 31), 4, "FY2025-26"),
        (date(2099, 6, 1), 4, "FY2099-00"),
        (date(2026, 6, 30), 7, "FY2025-26"),
        (date(2026, 7, 1), 7, "FY2026-27"),
        (date(2026, 1, 1), 1, "FY2026"),
        (date(2026, 12, 31), 1, "FY2026"),
    ],
)
def test_financial_year(d: date, start_month: int, expected: str) -> None:
    assert financial_year(d, start_month) == expected


@pytest.mark.parametrize(
    ("label", "start_month", "expected"),
    [
        ("FY2026-27", 4, (date(2026, 4, 1), date(2027, 3, 31))),
        ("FY2023-24", 4, (date(2023, 4, 1), date(2024, 3, 31))),
        ("FY2099-00", 4, (date(2099, 4, 1), date(2100, 3, 31))),
        ("FY2026-27", 7, (date(2026, 7, 1), date(2027, 6, 30))),
        ("FY2027-28", 3, (date(2027, 3, 1), date(2028, 2, 29))),
        ("FY2026", 1, (date(2026, 1, 1), date(2026, 12, 31))),
    ],
)
def test_financial_year_bounds(label: str, start_month: int, expected: tuple[date, date]) -> None:
    assert financial_year_bounds(label, start_month) == expected
    start, end = expected
    assert financial_year(start, start_month) == label
    assert financial_year(end, start_month) == label


@pytest.mark.parametrize(
    ("label", "start_month"),
    [
        ("FY2026-28", 4),
        ("2026-27", 4),
        ("FY26-27", 4),
        ("fy2026-27", 4),
        ("FY2026-27 ", 4),
        ("FY2026/27", 4),
        ("", 4),
        ("FY2026", 4),
        ("FY2026-27", 1),
        ("FY0000-01", 4),
    ],
)
def test_financial_year_bounds_rejects_bad_labels(label: str, start_month: int) -> None:
    with pytest.raises(ValueError):
        financial_year_bounds(label, start_month)


@pytest.mark.parametrize("start_month", [0, 13, -1])
def test_invalid_start_month(start_month: int) -> None:
    with pytest.raises(ValueError):
        financial_year(date(2026, 1, 1), start_month)
    with pytest.raises(ValueError):
        financial_year_bounds("FY2026-27", start_month)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"annual_limit_usd": D("0")},
        {"annual_limit_usd": D("-1")},
        {"tcs_threshold_inr": D("-0.01")},
        {"default_tcs_rate": D("1.01")},
        {"default_tcs_rate": D("-0.1")},
        {"tcs_rates": {"investment": D("1.5")}},
        {"tcs_rates": {"": D("0.1")}},
        {"fy_start_month": 0},
        {"fy_start_month": 13},
        {"unknown_field": 1},
    ],
)
def test_config_validation(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        LRSConfig(**kwargs)  # type: ignore[arg-type]


def test_config_defaults_and_frozen() -> None:
    cfg = LRSConfig()
    assert cfg.annual_limit_usd == D("250000")
    assert cfg.tcs_threshold_inr == D("1000000")
    assert cfg.tcs_rates == {"investment": D("0.20")}
    assert cfg.default_tcs_rate == D("0.20")
    assert cfg.tcs_rates_verified is False
    assert cfg.fy_start_month == 4
    assert cfg.ledger_path is None
    with pytest.raises(ValidationError):
        cfg.annual_limit_usd = D("1")  # type: ignore[misc]


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"remittance_id": ""}, ValueError),
        ({"remittance_id": "   "}, ValueError),
        ({"inr_amount": D("0")}, ValueError),
        ({"usd_amount": D("-1")}, ValueError),
        ({"inr_amount": D("NaN")}, ValueError),
        ({"inr_amount": 100.0}, TypeError),
        ({"purpose": ""}, ValueError),
        ({"remitted_on": "2026-11-07"}, TypeError),
    ],
)
def test_remittance_validation(kwargs: dict[str, object], error: type[Exception]) -> None:
    base: dict[str, object] = {
        "remittance_id": "r1",
        "remitted_on": TODAY,
        "inr_amount": D("85000"),
        "usd_amount": D("1000"),
    }
    base.update(kwargs)
    with pytest.raises(error):
        Remittance(**base)  # type: ignore[arg-type]


def test_remittance_implied_rate() -> None:
    assert rem("r", TODAY, "85000", "1000").implied_rate == D("85")


@pytest.mark.parametrize(
    ("used", "amount", "allowed"),
    [
        ("249000", "1000", True),
        ("249000", "1000.01", False),
        ("249999.99", "0.01", True),
        ("250000", "0.01", False),
        ("0", "250000", True),
        ("0", "250000.01", False),
    ],
)
def test_limit_boundary(used: str, amount: str, allowed: bool) -> None:
    ledger = make_ledger()
    if D(used) > 0:
        ledger.record(rem("seed", date(2026, 5, 1), str(D(used) * 85), used))
    result = ledger.check(D(amount) * 85, D(amount), date(2026, 6, 1))
    assert result.allowed is allowed
    assert result.usd_used_before == D(used)
    assert result.usd_used_after == D(used) + D(amount)
    assert result.usd_headroom_after == D("250000") - D(used) - D(amount)
    if not allowed:
        assert any("LRS limit exceeded: FY2026-27" in r for r in result.reasons)


def test_limit_reason_text() -> None:
    ledger = make_ledger()
    ledger.record(rem("seed", date(2026, 5, 1), "21165000", "249000"))
    result = ledger.check(D("170000"), D("2000"), date(2026, 6, 1))
    assert not result.allowed
    assert result.reasons == ("LRS limit exceeded: FY2026-27 used 249000.00 + 2000.00 > 250000",)


@pytest.mark.parametrize(
    ("inr", "usd", "purpose", "fragment"),
    [
        (D("0"), D("100"), "investment", "inr_amount must be > 0"),
        (D("-1"), D("100"), "investment", "inr_amount must be > 0"),
        (D("8500"), D("0"), "investment", "usd_amount must be > 0"),
        (D("8500"), D("100"), "", "purpose must be non-empty"),
        (D("8500"), D("100"), "  ", "purpose must be non-empty"),
    ],
)
def test_check_rejects_invalid_inputs(inr: Decimal, usd: Decimal, purpose: str, fragment: str) -> None:
    result = make_ledger().check(inr, usd, TODAY, purpose)
    assert not result.allowed
    assert any(fragment in r for r in result.reasons)


def test_check_rejects_float() -> None:
    with pytest.raises(TypeError):
        make_ledger().check(85000.0, D("1000"), TODAY)  # type: ignore[arg-type]


def test_check_is_pure() -> None:
    ledger = make_ledger()
    ledger.check(D("85000"), D("1000"), TODAY)
    assert ledger.remittances() == ()


def test_fy_reset_across_years() -> None:
    ledger = make_ledger()
    ledger.record(rem("a", date(2027, 3, 31), "21250000", "250000"))
    assert not ledger.check(D("85"), D("1"), date(2027, 3, 31)).allowed
    nxt = ledger.check(D("21250000"), D("250000"), date(2027, 4, 1))
    assert nxt.allowed
    assert nxt.financial_year == "FY2027-28"
    assert nxt.usd_used_before == D("0")
    assert nxt.inr_cumulative_before == D("0")


def test_fy_reset_custom_start_month() -> None:
    ledger = make_ledger(LRSConfig(fy_start_month=1))
    ledger.record(rem("a", date(2026, 12, 31), "21250000", "250000"))
    assert ledger.check(D("85"), D("1"), date(2027, 1, 1)).financial_year == "FY2027"
    assert ledger.check(D("85"), D("1"), date(2027, 1, 1)).allowed
    assert not ledger.check(D("85"), D("1"), date(2026, 1, 1)).allowed


@pytest.mark.parametrize(
    ("prior_inr", "inr", "expected_tcs"),
    [
        ("0", "500000", "0.00"),
        ("0", "1000000", "0.00"),
        ("400000", "600000", "0.00"),
        ("900000", "300000", "40000.00"),
        ("0", "1500000", "100000.00"),
        ("1000000", "100000", "20000.00"),
        ("2000000", "250000", "50000.00"),
        ("999999.99", "0.06", "0.01"),
        ("1000000", "0.02", "0.00"),
        ("1000000", "0.03", "0.01"),
    ],
)
def test_tcs_threshold(prior_inr: str, inr: str, expected_tcs: str) -> None:
    ledger = make_ledger()
    if D(prior_inr) > 0:
        ledger.record(rem("seed", date(2026, 5, 1), prior_inr, str(D(prior_inr) / 85)))
    result = ledger.check(D(inr), D(inr) / 85, date(2026, 6, 1))
    assert result.estimated_tcs_inr == D(expected_tcs)
    assert result.inr_cumulative_before == D(prior_inr)
    assert result.inr_cumulative_after == D(prior_inr) + D(inr)


def test_tcs_rounding_half_up() -> None:
    cfg = LRSConfig(tcs_threshold_inr=D("0"), tcs_rates={"investment": D("0.5")})
    result = make_ledger(cfg).check(D("0.05"), D("0.001"), TODAY)
    assert result.estimated_tcs_inr == D("0.03")


@pytest.mark.parametrize(
    ("purpose", "expected"),
    [
        ("investment", "20000.00"),
        ("education", "5000.00"),
        ("gift", "10000.00"),
        ("medical", "0.00"),
    ],
)
def test_multi_purpose_rates(purpose: str, expected: str) -> None:
    cfg = LRSConfig(
        tcs_rates={"investment": D("0.20"), "education": D("0.05"), "medical": D("0")},
        default_tcs_rate=D("0.10"),
    )
    ledger = make_ledger(cfg)
    ledger.record(rem("edu", date(2026, 5, 1), "1000000", "11764.70", "education"))
    result = ledger.check(D("100000"), D("1176.47"), date(2026, 6, 1), purpose)
    assert result.inr_cumulative_before == D("1000000")
    assert result.estimated_tcs_inr == D(expected)


def test_summary_tcs_chronological_and_multi_purpose() -> None:
    cfg = LRSConfig(tcs_rates={"investment": D("0.20"), "education": D("0.05")})
    ledger = make_ledger(cfg)
    ledger.record(rem("late", date(2026, 9, 1), "600000", "7000", "investment"))
    ledger.record(rem("early", date(2026, 5, 1), "800000", "9400", "education"))
    ledger.record(rem("other-fy", date(2027, 4, 1), "5000000", "58000"))
    summary = ledger.summary("FY2026-27")
    assert isinstance(summary, LRSSummary)
    assert summary.remittance_count == 2
    assert summary.usd_total == D("16400")
    assert summary.usd_headroom == D("233600")
    assert summary.inr_total == D("1400000")
    assert summary.inr_until_tcs_threshold == D("0")
    assert summary.estimated_tcs_total_inr == D("80000.00")


def test_summary_same_day_uses_insertion_order() -> None:
    cfg = LRSConfig(tcs_rates={"investment": D("0.20"), "education": D("0.05")})
    ledger = make_ledger(cfg)
    ledger.record(rem("first", date(2026, 5, 1), "1000000", "11700", "education"))
    ledger.record(rem("second", date(2026, 5, 1), "100000", "1170", "investment"))
    assert ledger.summary("FY2026-27").estimated_tcs_total_inr == D("20000.00")


def test_summary_empty_and_bad_label() -> None:
    ledger = make_ledger()
    summary = ledger.summary("FY2026-27")
    assert summary.remittance_count == 0
    assert summary.usd_headroom == D("250000")
    assert summary.inr_until_tcs_threshold == D("1000000")
    assert summary.estimated_tcs_total_inr == D("0")
    with pytest.raises(ValueError):
        ledger.summary("FY2026-28")
    with pytest.raises(ValueError):
        ledger.remittances("bogus")


def test_remittances_filter() -> None:
    ledger = make_ledger()
    a = rem("a", date(2026, 5, 1), "85000", "1000")
    b = rem("b", date(2027, 5, 1), "85000", "1000")
    ledger.record(a)
    ledger.record(b)
    assert ledger.remittances() == (a, b)
    assert ledger.remittances("FY2026-27") == (a,)
    assert ledger.remittances("FY2027-28") == (b,)
    assert ledger.remittances("FY2025-26") == ()


@pytest.mark.parametrize(("verified", "present"), [(False, True), (True, False)])
def test_unverified_warning(verified: bool, present: bool) -> None:
    ledger = make_ledger(LRSConfig(tcs_rates_verified=verified))
    check = ledger.check(D("85000"), D("1000"), TODAY)
    summary = ledger.summary("FY2026-27")
    for warnings in (check.warnings, summary.warnings):
        assert any("UNVERIFIED" in w for w in warnings) is present
        assert any("ALL LRS purposes" in w for w in warnings)


@pytest.mark.parametrize(
    ("inr", "usd", "on", "fragment", "present"),
    [
        (D("85000"), D("1000"), TODAY, "future", False),
        (D("85000"), D("1000"), date(2026, 11, 8), "future", True),
        (D("49000"), D("1000"), TODAY, "sanity band", True),
        (D("151000"), D("1000"), TODAY, "sanity band", True),
        (D("50000"), D("1000"), TODAY, "sanity band", False),
        (D("150000"), D("1000"), TODAY, "sanity band", False),
    ],
)
def test_check_warnings(inr: Decimal, usd: Decimal, on: date, fragment: str, present: bool) -> None:
    result = make_ledger().check(inr, usd, on)
    assert result.allowed
    assert any(fragment in w for w in result.warnings) is present


def test_record_returns_check_and_refuses_over_limit(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "lrs.jsonl"
    ledger = make_ledger(path=path)
    result = ledger.record(rem("a", date(2026, 5, 1), "21165000", "249000"))
    assert isinstance(result, LRSCheck)
    assert result.allowed
    content = path.read_text(encoding="utf-8")
    with pytest.raises(LRSLimitError, match="LRS limit exceeded"):
        ledger.record(rem("b", date(2026, 6, 1), "170000", "2000"))
    assert path.read_text(encoding="utf-8") == content
    assert [r.remittance_id for r in ledger.remittances()] == ["a"]
    assert issubclass(LRSLimitError, LRSLedgerError)


def test_duplicate_id_rejected(tmp_path: Path) -> None:
    path = tmp_path / "lrs.jsonl"
    ledger = make_ledger(path=path)
    ledger.record(rem("a", date(2026, 5, 1), "85000", "1000"))
    with pytest.raises(LRSLedgerError, match="duplicate"):
        ledger.record(rem("a", date(2026, 6, 1), "85000", "1000"))
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_persistence_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "lrs.jsonl"
    original = make_ledger(path=path)
    records = [
        rem("a", date(2026, 5, 1), "850000.50", "10000.01", note="first ₹ transfer"),
        rem("b", date(2026, 9, 1), "425000", "5000", "education"),
        rem("c", date(2027, 4, 2), "85000", "1000"),
    ]
    for r in records:
        original.record(r)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    first = json.loads(lines[0])
    assert set(first) == {
        "remittance_id",
        "remitted_on",
        "inr_amount",
        "usd_amount",
        "purpose",
        "note",
        "recorded_at",
    }
    assert first["remitted_on"] == "2026-05-01"
    assert first["inr_amount"] == "850000.50"
    assert first["recorded_at"].endswith("+00:00")

    reloaded = make_ledger(path=path)
    assert reloaded.remittances() == tuple(records)
    assert reloaded.summary("FY2026-27") == original.summary("FY2026-27")
    reloaded.record(rem("d", date(2027, 5, 1), "85000", "1000"))
    assert len(make_ledger(path=path).remittances()) == 4


def test_config_ledger_path_and_override(tmp_path: Path) -> None:
    cfg_path = tmp_path / "cfg.jsonl"
    override = tmp_path / "override.jsonl"
    cfg = LRSConfig(ledger_path=str(cfg_path))
    LRSLedger(cfg).record(rem("a", date(2026, 5, 1), "85000", "1000"))
    assert cfg_path.exists()
    LRSLedger(cfg, override).record(rem("b", date(2026, 5, 1), "85000", "1000"))
    assert override.exists()
    assert [r.remittance_id for r in LRSLedger(cfg).remittances()] == ["a"]


def test_in_memory_ledger_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    ledger = LRSLedger()
    ledger.record(rem("a", date(2026, 5, 1), "85000", "1000"))
    assert ledger.path is None
    assert list(tmp_path.iterdir()) == []


VALID_LINE = json.dumps(
    {
        "remittance_id": "a",
        "remitted_on": "2026-05-01",
        "inr_amount": "85000",
        "usd_amount": "1000",
        "purpose": "investment",
        "note": "",
        "recorded_at": "2026-05-01T10:00:00+00:00",
    }
)


def _variant(**changes: object) -> str:
    data = json.loads(VALID_LINE)
    for key, value in changes.items():
        if value is None:
            data.pop(key)
        else:
            data[key] = value
    return json.dumps(data)


@pytest.mark.parametrize(
    "bad_line",
    [
        "{not json",
        "[1, 2, 3]",
        _variant(inr_amount=85000.5),
        _variant(inr_amount="abc"),
        _variant(inr_amount="-5"),
        _variant(usd_amount="NaN"),
        _variant(remitted_on="2026-13-01"),
        _variant(remittance_id=""),
        _variant(purpose=""),
        _variant(recorded_at="yesterday"),
        _variant(note=None),
        _variant(extra="x"),
        VALID_LINE[:-5],
    ],
)
def test_malformed_line_reports_line_number(tmp_path: Path, bad_line: str) -> None:
    path = tmp_path / "lrs.jsonl"
    second = _variant(remittance_id="b")
    path.write_text(f"{VALID_LINE}\n{second}\n\n{bad_line}\n", encoding="utf-8")
    with pytest.raises(LRSLedgerError, match=r"line 4"):
        make_ledger(path=path)


def test_duplicate_id_in_file_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "lrs.jsonl"
    path.write_text(f"{VALID_LINE}\n{VALID_LINE}\n", encoding="utf-8")
    with pytest.raises(LRSLedgerError, match=r"line 2"):
        make_ledger(path=path)


def test_property_tcs_sum_matches_closed_form() -> None:
    hypothesis = pytest.importorskip("hypothesis")
    st = pytest.importorskip("hypothesis.strategies")

    amounts = st.decimals(min_value=D("0.01"), max_value=D("2000000"), places=2)
    rates = st.decimals(min_value=D("0"), max_value=D("1"), places=3)
    thresholds = st.decimals(min_value=D("0"), max_value=D("3000000"), places=2)

    @hypothesis.settings(max_examples=150, deadline=None)
    @hypothesis.given(st.lists(amounts, min_size=1, max_size=12), rates, thresholds)
    def run(inr_amounts: list[Decimal], rate: Decimal, threshold: Decimal) -> None:
        cfg = LRSConfig(
            annual_limit_usd=D("1e12"),
            tcs_threshold_inr=threshold,
            tcs_rates={"investment": rate},
        )
        ledger = make_ledger(cfg)
        per_check = D("0")
        for i, inr in enumerate(inr_amounts):
            per_check += ledger.record(rem(f"r{i}", date(2026, 5, 1), str(inr), str(inr / 85))).estimated_tcs_inr
        total = sum(inr_amounts, D("0"))
        exact = rate * max(D("0"), total - threshold)
        summary = ledger.summary("FY2026-27")
        tolerance = D("0.01") * len(inr_amounts)
        assert abs(summary.estimated_tcs_total_inr - exact) <= tolerance
        assert summary.estimated_tcs_total_inr == per_check
        assert summary.inr_total == total

    run()


def test_property_usd_never_exceeds_limit() -> None:
    hypothesis = pytest.importorskip("hypothesis")
    st = pytest.importorskip("hypothesis.strategies")

    attempts = st.lists(
        st.tuples(
            st.decimals(min_value=D("0.01"), max_value=D("120000"), places=2),
            st.dates(min_value=date(2026, 1, 1), max_value=date(2028, 12, 31)),
        ),
        min_size=1,
        max_size=25,
    )

    @hypothesis.settings(max_examples=150, deadline=None)
    @hypothesis.given(attempts, st.decimals(min_value=D("1"), max_value=D("250000"), places=2))
    def run(seq: list[tuple[Decimal, date]], limit: Decimal) -> None:
        ledger = make_ledger(LRSConfig(annual_limit_usd=limit))
        for i, (usd, on) in enumerate(seq):
            label = financial_year(on)
            before = ledger.summary(label).usd_total
            try:
                result = ledger.record(rem(f"r{i}", on, str(usd * 85), str(usd)))
            except LRSLimitError:
                assert before + usd > limit
                assert ledger.summary(label).usd_total == before
            else:
                assert result.usd_used_after == before + usd
                assert result.usd_headroom_after >= 0
            for fy in {financial_year(r.remitted_on) for r in ledger.remittances()}:
                assert ledger.summary(fy).usd_total <= limit

    run()


MIXED_CFG = LRSConfig(tcs_rates={"investment": D("0.20"), "education": D("0.05")})


def test_backdated_higher_rate_check_matches_summary_delta() -> None:
    ledger = make_ledger(MIXED_CFG)
    ledger.record(rem("edu", date(2026, 9, 1), "1200000", "14100", "education"))
    before = ledger.summary("FY2026-27").estimated_tcs_total_inr
    assert before == D("10000.00")

    check = ledger.check(D("300000"), D("3500"), date(2026, 5, 1), "investment")
    assert check.estimated_tcs_inr == D("15000.00")
    assert any("dated before an existing remittance" in w for w in check.warnings)

    recorded = ledger.record(rem("inv", date(2026, 5, 1), "300000", "3500", "investment"))
    assert recorded.estimated_tcs_inr == check.estimated_tcs_inr
    after = ledger.summary("FY2026-27").estimated_tcs_total_inr
    assert after == D("25000.00")
    assert after - before == check.estimated_tcs_inr


def test_same_date_candidate_goes_after_existing_entries() -> None:
    ledger = make_ledger(MIXED_CFG)
    ledger.record(rem("edu", date(2026, 5, 1), "1000000", "11700", "education"))
    check = ledger.check(D("100000"), D("1170"), date(2026, 5, 1), "investment")
    assert check.estimated_tcs_inr == D("20000.00")
    assert not any("dated before an existing remittance" in w for w in check.warnings)


def test_property_check_estimates_sum_to_summary_total() -> None:
    hypothesis = pytest.importorskip("hypothesis")
    st = pytest.importorskip("hypothesis.strategies")

    steps = st.lists(
        st.tuples(
            st.dates(min_value=date(2026, 4, 1), max_value=date(2027, 3, 31)),
            st.sampled_from(["investment", "education", "gift", "medical"]),
            st.decimals(min_value=D("0.01"), max_value=D("900000"), places=2),
        ),
        min_size=1,
        max_size=15,
    )
    cfg = LRSConfig(
        annual_limit_usd=D("1e12"),
        tcs_rates={"investment": D("0.20"), "education": D("0.05"), "medical": D("0")},
        default_tcs_rate=D("0.10"),
    )

    @hypothesis.settings(max_examples=200, deadline=None)
    @hypothesis.given(steps)
    def run(seq: list[tuple[date, str, Decimal]]) -> None:
        ledger = make_ledger(cfg)
        estimates = D("0")
        for i, (on, purpose, inr) in enumerate(seq):
            prev = ledger.summary("FY2026-27").estimated_tcs_total_inr
            pre = ledger.check(inr, inr / 85, on, purpose)
            result = ledger.record(rem(f"r{i}", on, str(inr), str(inr / 85), purpose))
            assert result.estimated_tcs_inr == pre.estimated_tcs_inr
            assert ledger.summary("FY2026-27").estimated_tcs_total_inr == prev + result.estimated_tcs_inr
            estimates += result.estimated_tcs_inr
        assert estimates == ledger.summary("FY2026-27").estimated_tcs_total_inr

    run()


def test_two_instances_share_limit_on_record(tmp_path: Path) -> None:
    path = tmp_path / "lrs.jsonl"
    first = make_ledger(path=path)
    second = make_ledger(path=path)
    first.record(rem("a", date(2026, 5, 1), "21165000", "249000"))
    assert second.remittances() == ()

    with pytest.raises(LRSLimitError, match=r"used 249000\.00"):
        second.record(rem("b", date(2026, 6, 1), "170000", "2000"))
    assert [r.remittance_id for r in second.remittances()] == ["a"]

    second.record(rem("c", date(2026, 6, 1), "85000", "1000"))
    with pytest.raises(LRSLimitError):
        first.record(rem("d", date(2026, 7, 1), "85", "0.01"))
    with pytest.raises(LRSLedgerError, match="duplicate"):
        first.record(rem("c", date(2027, 6, 1), "85000", "1000"))
    assert [r.remittance_id for r in first.remittances()] == ["a", "c"]
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2
    assert (tmp_path / "lrs.jsonl.lock").exists()


def test_reload_picks_up_other_writers(tmp_path: Path) -> None:
    path = tmp_path / "lrs.jsonl"
    reader = make_ledger(path=path)
    make_ledger(path=path).record(rem("a", date(2026, 5, 1), "85000", "1000"))
    assert reader.summary("FY2026-27").remittance_count == 0
    reader.reload()
    assert reader.summary("FY2026-27").remittance_count == 1


_RACE_SCRIPT = """
import sys
from datetime import date
from decimal import Decimal
from trading_system.risk.lrs import LRSLedger, LRSLimitError, Remittance

path, rid = sys.argv[1], sys.argv[2]
ledger = LRSLedger(path=path)
try:
    ledger.record(Remittance(rid, date(2026, 5, 1), Decimal("8500000"), Decimal("100000")))
except LRSLimitError:
    print("REFUSED")
else:
    print("OK")
"""


def test_concurrent_processes_cannot_both_pass_limit(tmp_path: Path) -> None:
    import subprocess
    import sys

    path = tmp_path / "lrs.jsonl"
    repo_root = Path(__file__).resolve().parents[2]
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _RACE_SCRIPT, str(path), f"p{i}"],
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(5)
    ]
    outcomes = []
    for proc in procs:
        out, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err
        outcomes.append(out.strip())
    assert sorted(outcomes) == ["OK", "OK", "REFUSED", "REFUSED", "REFUSED"]
    ledger = make_ledger(path=path)
    assert len(ledger.remittances()) == 2
    assert ledger.summary("FY2026-27").usd_total == D("200000")
