import pytest

from tps.browser.runs import is_terminal_status


@pytest.mark.parametrize("status", ["placed", "dry_run_complete", "cancelled", "expired", "failed"])
def test_terminal_browser_run_statuses(status):
    assert is_terminal_status(status)


@pytest.mark.parametrize("status", ["starting", "needs_human", "adding_items", "awaiting_approval"])
def test_active_browser_run_statuses_are_not_terminal(status):
    assert not is_terminal_status(status)
