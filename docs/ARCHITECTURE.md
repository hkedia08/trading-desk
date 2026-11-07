# Trading system ownership

`trading_system/core` owns the shared immutable models and structural protocols.
Models use only the standard library; market-data frames have a date index and
`open`, `high`, `low`, `close`, `adj_close`, `volume` columns. Order creation
timestamps are timezone-aware. These contracts do not authorize live trading.

| Package or folder | Owner | Responsibility |
|---|---|---|
| `trading_system/data` | Data session | Market data and exchange calendars |
| `trading_system/broker` | Broker session | Broker protocol implementations |
| `trading_system/oms` | Broker session | Order lifecycle and reconciliation |
| `trading_system/risk` | Risk session | Risk decisions and kill switch |
| `trading_system/ops` and `deploy/` | Ops session | Scheduling, notifications and deployment |
| `honest-test` | Research | Scans, backtests and frozen forward paper experiments |

Parallel implementations integrate against `trading_system/core/interfaces.py`
and `trading_system/core/models.py`. Keep frozen research ledger contents and
strategy versions unchanged; broker connectivity is separate from paper research.
