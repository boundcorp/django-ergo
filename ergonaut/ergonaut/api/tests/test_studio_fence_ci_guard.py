"""The closure suite must not pass silently in CI. Needs no ergo-bots checkout."""

from __future__ import annotations

import pytest

from ergonaut.api.tests import studio_closure_support as closure_support


@pytest.mark.parametrize(
    ("checkout", "ci", "outcome"),
    [
        ("", "true", pytest.fail.Exception),
        ("", "", pytest.skip.Exception),
        ("/nonexistent/ergo-bots", "", pytest.fail.Exception),
    ],
    ids=["ci without checkout", "local without checkout", "wrong checkout"],
)
def test_missing_checkout_fails_in_ci(monkeypatch, checkout, ci, outcome):
    monkeypatch.setattr(closure_support, "CHECKOUT", checkout)
    monkeypatch.setenv("CI", ci)
    with pytest.raises(outcome):
        closure_support.require_checkout()
