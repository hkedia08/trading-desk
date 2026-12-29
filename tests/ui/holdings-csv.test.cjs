"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const csv = require("../../trading_system/ui/static/holdings-csv.js");
const HEADER = "symbol,quantity,average_price,last_price";
const MAPPING = { symbol: 0, quantity: 1, average_price: 2, last_price: 3 };
function review(text, mapping = MAPPING, currency = "INR", date = "2026-01-02", confirmed = true) {
  return csv.review(csv.parse(text), mapping, currency, date, confirmed);
}
function row(cells) { return cells.map(v => '"' + String(v).replaceAll('"', '""') + '"').join(","); }

test("canonical and Kite mappings; exact decimal arithmetic, weights, sign and round-trip", () => {
  const table = csv.parse("\uFEFFInstrument,Qty.,Avg. cost,LTP\r\nreliance,10,100.10,110.20\r\nTCS,5,50,40\r\n");
  assert.deepEqual(csv.suggest(table.headers), { mapping: MAPPING, ambiguous: [] });
  const result = csv.review(table, MAPPING, "INR", "2026-01-02", true);
  assert.equal(result.invested, 1251n * 10n ** 16n);
  assert.equal(result.value, 1302n * 10n ** 16n);
  assert.equal(result.pnl, 51n * 10n ** 16n);
  assert.equal(result.largest.symbol, "RELIANCE");
  assert.ok(Math.abs(result.largest.weight - 1102 / 1302 * 100) < 1e-10);
  assert.ok(Math.abs(result.holdings.reduce((n, h) => n + h.weight, 0) - 100) < 1e-10);
  assert.equal(csv.money(result.pnl, "INR"), "\u20b951.00");
  assert.equal(csv.money(result.holdings[1].pnl, "USD"), "-$50.00");
  const exported = csv.canonical(result);
  assert.equal(exported, HEADER + "\r\nRELIANCE,10,100.1,110.2\r\nTCS,5,50,40\r\n");
  assert.deepEqual(review(exported), result);
  const fractional = review(HEADER + "\nFRACTION,0.1,0.1,0.3");
  assert.equal(fractional.pnl, 200000000000000n);
  assert.equal(csv.money(fractional.pnl, "USD"), "$0.02");
});

test("USD fractional shares, valid western/Indian grouping, precise rounding", () => {
  const result = review(HEADER + "\n" + row(["BRK.B", "0001.5000", "1,23,456.500", "123,457.50"]), MAPPING, "USD");
  assert.equal(result.holdings[0].quantity, "1.5");
  assert.equal(result.holdings[0].average_price, "123456.5");
  assert.equal(csv.money(result.pnl, "USD"), "$1.50");
  assert.equal(csv.money(review(HEADER + "\nA,1,1,1.005").pnl, "USD"), "$0.01");
  assert.equal(csv.money(review(HEADER + "\nA,1,1.005,1").pnl, "USD"), "-$0.01");
  assert.equal(review(HEADER + "\nA,1,1,1").pnl, 0n);
  assert.equal(csv.money(review(HEADER + "\nA,1,1,1").pnl, "USD"), "$0.00");
});

test("missing/ambiguous mappings require explicit choices; distinct source columns", () => {
  const table = csv.parse("Ticker,Shares,Average Price,LTP,Current Price\nA,1,10,11,12");
  assert.equal(csv.suggest(table.headers).mapping.last_price, null);
  assert.deepEqual(csv.suggest(table.headers).ambiguous, ["last_price"]);
  assert.throws(() => csv.review(table, csv.suggest(table.headers).mapping, "USD", "2026-01-02", true), /Map each/);
  assert.equal(review("Ticker,Shares,Average Price,LTP,Current Price\nA,1,10,11,12",
    { ...MAPPING, last_price: 4 }).value, 12n * 10n ** 16n);
  assert.throws(() => review(HEADER + "\nA,1,10,11", { ...MAPPING, last_price: 2 }), /different source/);
  assert.deepEqual(csv.suggest(["Security", "Units", "Acquisition", "Mark"]).mapping,
    { symbol: null, quantity: null, average_price: null, last_price: null });
});

test("proper quoted fields, escaped quotes, CRLF, embedded newlines and blank lines", () => {
  const table = csv.parse(HEADER + ',Note\r\nA,1,10,11,"first line\nsecond ""quoted"" line"\r\n\r\n');
  assert.equal(table.rows.length, 1);
  assert.equal(table.rows[0].cells[4], 'first line\nsecond "quoted" line');
  assert.equal(csv.canonical(csv.review(table, MAPPING, "USD", "2026-01-02", true)),
    HEADER + "\r\nA,1,10,11\r\n");
});

test("malformed, empty, duplicate-header, oversized and misaligned CSV is rejected", () => {
  for (const text of [
    "", HEADER, HEADER + "\n", "symbol,qty,Qty.,price\nA,1,10,11",
    HEADER + "\nA,1,10", HEADER + "\nA,1,10,11,extra",
    HEADER + '\n"A,1,10,11', HEADER + '\nA,1,"10"x,11',
    HEADER + '\nA"oops,1,10,11', HEADER + "\nA,1,\u0000,11",
    HEADER + "\n" + "A".repeat(513) + ",1,10,11", "a,b,,d\nA,1,10,11",
    "x".repeat(1048577), HEADER + "\n" + "A,1,10,11\n".repeat(5001)
  ]) assert.throws(() => csv.parse(text), Error, text.slice(0, 100));
});

test("all invalid numbers including zeros block summary rather than becoming zero or partial totals", () => {
  const invalid = ["", "0", "0.000", "-1", "+1", "=1+1", "NaN", "Infinity", "1e2", "1 000", "$12", "\u20b912",
    "1.123456789", ".5", "1.", "12,34", "1,23,45", "1000000000001"];
  for (const field of [1, 2, 3]) for (const value of invalid) {
    const cells = ["BROKEN", "1", "10", "11"]; cells[field] = value;
    assert.throws(() => review(HEADER + "\nVALID,1,10,11\n" + row(cells)), /No totals or export/, String(cells));
  }
  assert.throws(() => review(HEADER + "\nA,1000000000000,2,2"), /aggregate/);
});

test("unsafe, formula-like, exchange-prefixed, derivative and duplicate symbols fail closed", () => {
  for (const symbol of ["=HYPERLINK()", "+ABC", "-ABC", "@ABC", "A,B", "A\nB", "<img src=x>", "NSE:ABC",
    "^NSEI", "1234", "NIFTY24DEC24000CE", "NIFTY24DECFUT", "BTCUSDT", "TOTAL", "A".repeat(33),
    "\u017fPY", "\u00df", "\u0131BM"]) {
    assert.throws(() => review(HEADER + "\n" + row([symbol, 1, 10, 11])), /No totals or export/);
  }
  assert.throws(() => review(HEADER + "\nabc,1,10,11\n ABC ,2,10,11"), /duplicate symbol/);
  const result = review(HEADER + "\nM&M,1,10,11\nBRK-B,1,10,11");
  assert.match(csv.canonical(result), /M&M,1,10,11/);
});

test("asset, exchange, product and currency metadata cannot be silently ignored", () => {
  for (const [header, value] of [
    ["Asset type", "option"], ["Instrument type", "FUT"], ["Type", "bond"], ["Segment", "NFO"],
    ["Exchange", "MCX"], ["Product", "MIS"], ["Product", "MTF"], ["Currency", "USD"], ["CCY", ""]
  ]) assert.throws(() => review(HEADER + "," + header + "\nA,1,10,11," + value), /No totals or export/);
  assert.equal(review(HEADER + ",Asset type,Exchange,Product,Currency\nA,1,10,11,EQ,NSE,CNC,INR").holdings.length, 1);
  assert.equal(review(HEADER + ",Asset type,Exchange,Currency\nSPY,1,10,11,ETF,NYSE ARCA,USD", MAPPING, "USD").holdings.length, 1);
});

test("Kite-style imports reject conflicting venues before the four-column export loses exchange information", () => {
  const kite = "Instrument,Qty.,Avg. cost,LTP,Exchange\r\nSAMPLE,10,100,110,NSE";
  const table = csv.parse(kite);
  const mapping = csv.suggest(table.headers).mapping;
  assert.equal(csv.canonical(review(kite, mapping)), HEADER + "\r\nSAMPLE,10,100,110\r\n");
  assert.throws(() => review(kite, mapping, "USD"), /Row 2: .*INR/);
  assert.throws(() => review(kite + "\r\nPAPER,2,50,40,NASDAQ", mapping),
    /No totals or export produced.*\nRow 3: .*USD.*separate/i);
  assert.throws(() => review(HEADER + ",Segment,Currency\nSAMPLE,1,10,11,BSE-EQ,USD", MAPPING, "USD"),
    /Row 2: .*INR/);
});

test("explicit currency, confirmation and valid past date are mandatory", () => {
  const text = HEADER + "\nA,1,10,11";
  for (const currency of ["", "AUTO", "EUR", "inr"]) assert.throws(() => review(text, MAPPING, currency), /Choose one currency/);
  for (const date of ["", "2026-02-30", "2026-1-2", "9999-12-31"]) assert.throws(() => review(text, MAPPING, "USD", date), /snapshot date/);
  assert.throws(() => review(text, MAPPING, "USD", "2026-01-02", false), /Confirm/);
});
