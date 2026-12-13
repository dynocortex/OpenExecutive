"""What the screens call the principal, in every refusal the API shows.

The web app, its cards and the guide say "the account owner"; a route's
403/409/422 text says the same (``tests/unit/test_owner_words.py`` scans
``api/routes`` for any that doesn't). Code, logs and audit rows keep
"principal"."""
from __future__ import annotations

ACCOUNT_OWNER = "the account owner"
