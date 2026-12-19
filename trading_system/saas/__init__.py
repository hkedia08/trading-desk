"""Opt-in hosted accounts for Trading Desk (disabled by default).

Everything here is inert unless ``SAAS_ENABLED=1`` *and* every required setting is present and valid.
Partial configuration never simulates sign-in: the app stays anonymous and ``/api/account`` reports
``enabled: false``. This package never imports the broker, OMS or paper ledger; it only stores
explicitly saved research records, preferences, inbox items, opt-in metrics and feedback, scoped by
verified OpenID Connect ``issuer`` + ``subject`` and product.
"""

PRODUCT = "trading-desk"
