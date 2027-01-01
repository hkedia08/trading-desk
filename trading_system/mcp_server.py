"""Read-only MCP 2024-11-05 server, using newline-delimited JSON-RPC on stdio."""

from __future__ import annotations

import json
import math
import sys
from dataclasses import asdict, replace
from typing import Any, BinaryIO, TextIO

from trading_system.ui import backtest_lab as lab

PROTOCOL = "2024-11-05"
MAX_LINE = 64 * 1024
STRATEGY = {"type": "string", "enum": sorted(lab.STRATEGY_IDS)}
FIELDS = {
    "symbol": {"type": "string", "maxLength": 20},
    "strategy": STRATEGY,
    "range": {"type": "string", "enum": list(lab.VALID_RANGES)},
    "benchmark": {"type": "string", "maxLength": 20, "description": "AUTO, NONE, or a same-market ticker"},
    "cost_mode": {"type": "string", "enum": ["AUTO", *sorted(lab.COST_MODE_IDS)]},
    "offline": {"type": "boolean", "description": "Use deterministic synthetic prices, not market data"},
    **{key: {"type": "integer"} for key in ("fast_window", "slow_window", "rsi_period", "mc_paths", "seed")},
    **{key: {"type": "number"} for key in (
        "capital", "slippage_bps", "position_size_pct", "stop_loss_pct", "take_profit_pct",
        "rsi_oversold", "rsi_overbought",
    )},
}


def _tool(description: str, properties: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": list(required), "additionalProperties": False,
    }}


TOOLS = {
    "list_strategies_and_costs": _tool("List supported research settings and defaults.", {}),
    "run_backtest": _tool("Simulate one strategy without placing trades or writing files.", FIELDS),
    "compare_strategies": _tool(
        "Compare two strategies on identical data and costs. Block incomplete or invalid data.",
        {**FIELDS, "second_strategy": STRATEGY}, ("strategy", "second_strategy"),
    ),
    "export_tradegate_policy": _tool(
        "Simulate with verified inputs and return calibrated policy YAML as text.", FIELDS,
    ),
}


def _arguments(name: str, arguments: dict[str, Any]) -> None:
    schema = TOOLS[name]["inputSchema"]
    if not set(schema["required"]) <= arguments.keys() <= schema["properties"].keys():
        raise lab.LabValidationError("Missing or unsupported tool arguments.")
    types = {"number": (int, float), "integer": (int,), "string": (str,), "boolean": (bool,)}
    for key, value in arguments.items():
        prop = schema["properties"][key]
        if (type(value) not in types[prop["type"]] or
                (isinstance(value, float) and not math.isfinite(value)) or
                ("enum" in prop and value not in prop["enum"]) or
                ("maxLength" in prop and not 0 < len(value) <= prop["maxLength"])):
            raise lab.LabValidationError(f"Invalid argument: {key}.")
    if arguments.get("fast_window", 20) >= arguments.get("slow_window", 60):
        raise lab.LabValidationError("Use a fast window below the slow window.")


def _research_params(arguments: dict[str, Any]) -> lab.LabParams:
    params = lab.parse_lab_params(arguments)
    if params.benchmark and (lab.infer_market(params.benchmark) != params.market or
                             params.benchmark == params.symbol):
        raise lab.LabValidationError("Choose a distinct same-market benchmark or explicitly select NONE.")
    if arguments.get("benchmark", "AUTO") == "AUTO" and not params.benchmark:
        raise lab.LabValidationError("The default benchmark is the ticker itself. Select a distinct benchmark or NONE.")
    if not any(c["id"] == params.cost_mode and c["market"] in (params.market, "ANY") for c in lab.COST_MODES):
        raise lab.LabValidationError("Choose a matching market cost model.")
    return params


def _run(params: lab.LabParams, cache: lab.MarketDataCache) -> dict[str, Any]:
    result = lab.run_backtest(params, cache=cache, counters=None, require_verified_inputs=True)
    for key in ("elapsed_ms", "charts", "trades", "monte_carlo", "stats"):
        result.pop(key)
    return result


def _execute(name: str, arguments: dict[str, Any]) -> Any:
    _arguments(name, arguments)
    if name == "list_strategies_and_costs":
        catalog = lab.lab_catalog()
        defaults = asdict(lab.parse_lab_params({}))
        defaults["range"] = defaults.pop("range_key")
        defaults.pop("market")
        defaults.pop("end_date")  # browser replay only, not a research tool argument
        return {key: catalog[key] for key in ("strategies", "cost_modes", "ranges")} | {
            "defaults": defaults,
        }
    params = _research_params(arguments)
    cache = lab.MarketDataCache()
    if name == "compare_strategies" and (
        params.strategy == arguments["second_strategy"] or params.cost_mode == "none"
    ):
        raise lab.LabValidationError("Choose two distinct strategies and a market cost model other than none.")
    first = _run(params, cache)
    if name == "export_tradegate_policy":
        return first["tradegate_policy"]["yaml"]
    if name == "run_backtest":
        return first
    second = _run(replace(params, strategy=arguments["second_strategy"]), cache)
    if any(first[key] != second[key] for key in (
        "data_fingerprint", "benchmark_fingerprint", "currency", "engine_version", "provisional_date",
        "benchmark_provisional_date",
    )):
        raise lab.LabValidationError("Price data changed between runs; no comparison produced.")
    blocked = any(run["entries"]["attempted"] and not run["entries"]["filled"] for run in (first, second))
    gap = round(first["metrics"]["net_return_pct"] - second["metrics"]["net_return_pct"], 2)
    return {
        "runs": [first, second], "ranked": not blocked,
        "net_return_gap_percentage_points": None if blocked else gap,
        "gross_return_gap_percentage_points": (
            None if blocked else round(first["metrics"]["gross_return_pct"] - second["metrics"]["gross_return_pct"], 2)
        ),
        "higher_net_return_strategy": None if blocked or not gap else (first if gap > 0 else second)["strategy"]["id"],
        "warning": "Not ranked: one or more strategies attempted buys but none filled." if blocked else None,
    }


def _error(code: int, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


class Server:
    def __init__(self) -> None:
        self.initialized = False

    def _dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            if self.initialized:
                return _error(-32600, "Already initialized.")
            if (not isinstance(params.get("protocolVersion"), str) or
                    not isinstance(params.get("capabilities"), dict) or not isinstance(params.get("clientInfo"), dict)):
                return _error(-32602, "Invalid initialize parameters.")
            self.initialized = True
            return {"result": {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                               "serverInfo": {"name": "trading-desk-mcp", "version": "0.1.0"}}}
        if method == "ping":
            return {"result": {}}
        if method not in ("tools/list", "tools/call"):
            return _error(-32601, "Method not found.")
        if not self.initialized:
            return _error(-32002, "Server not initialized.")
        if method == "tools/list":
            return {"result": {"tools": [{"name": name, **tool} for name, tool in TOOLS.items()]}}
        name, args = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or name not in TOOLS or not isinstance(args, dict):
            return _error(-32602, "Unknown tool or invalid tool call.")
        try:
            result = _execute(name, args)
            text = result if isinstance(result, str) else json.dumps(result, allow_nan=False)
            return {"result": {"content": [{"type": "text", "text": text}]}}
        except (lab.LabValidationError, lab.LabDataUnavailable) as exc:
            return {"result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]}}

    def message(self, request: Any) -> dict[str, Any] | None:
        header: dict[str, Any] = {"jsonrpc": "2.0", "id": None}
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or
                not isinstance(request.get("method"), str) or
                ("id" in request and type(request["id"]) not in (str, int))):
            return header | _error(-32600, "Invalid request.")
        if "id" not in request:
            return None
        header["id"] = request["id"]
        params = request.get("params", {})
        if not isinstance(params, dict):
            return header | _error(-32602, "Invalid params.")
        try:
            return header | self._dispatch(request["method"], params)
        except Exception as exc:
            sys.stderr.write(f"MCP internal error: {type(exc).__name__}\n")
            return header | _error(-32603, "Internal error.")


def _reject_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value}")


def serve(source: BinaryIO, sink: TextIO) -> int:
    server = Server()
    while line := source.readline(MAX_LINE + 1):
        if len(line) > MAX_LINE:
            while line and not line.endswith(b"\n"):
                line = source.readline(MAX_LINE + 1)
            reply: Any = {"jsonrpc": "2.0", "id": None, **_error(-32700, "Message too large.")}
        else:
            try:
                request = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                reply = {"jsonrpc": "2.0", "id": None, **_error(-32700, "Parse error.")}
            else:
                if isinstance(request, list) and request:
                    reply = [r for item in request if (r := server.message(item)) is not None] or None
                else:
                    reply = server.message(request)
        if reply is not None:
            print(json.dumps(reply, allow_nan=False), file=sink, flush=True)
    return 0
