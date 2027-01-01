import logging
import subprocess
from unittest.mock import Mock

import pytest

from core import update_check


@pytest.fixture(autouse=True)
def clean_tokens(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)


def test_private_zip_uses_authenticated_api_and_pinned_commit(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "test-token")
    url, headers = update_check._archive_request("abcdef0")
    assert url == "https://api.github.com/repos/matule123/Ultrapilot/zipball/abcdef0"
    assert headers["Authorization"] == "Bearer test-token"


def test_public_zip_does_not_need_token():
    url, headers = update_check._archive_request("abcdef0")
    assert url == "https://github.com/matule123/Ultrapilot/archive/abcdef0.zip"
    assert "Authorization" not in headers


@pytest.mark.parametrize("status, headers", [
    (429, {}),
    (403, {"X-RateLimit-Remaining": "0"}),
    (403, {"Retry-After": "30"}),
])
def test_rate_limited_check_uses_public_git_ref(monkeypatch, status, headers):
    sha = "abcdef0" + "1" * 33
    get = Mock(return_value=Mock(status_code=status, headers=headers))
    run = Mock(return_value=subprocess.CompletedProcess(
        [], 0, stdout=f"{sha}\trefs/heads/main\n"))
    monkeypatch.setattr("requests.get", get)
    monkeypatch.setattr(update_check.subprocess, "run", run)
    monkeypatch.setattr(update_check, "git_commit", lambda: "1234567")
    assert update_check.check_for_update() == (True, "abcdef0")
    get.assert_called_once()
    assert run.call_args.args[0][-2:] == [update_check.GIT_REMOTE, "refs/heads/main"]
    assert run.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert update_check.latest_commit_info()["sha"] == "abcdef0"


@pytest.mark.parametrize("stdout, error", [
    ("abc\trefs/heads/main\n", None),
    ("1" * 40 + "\trefs/heads/other\n", None),
    ("", FileNotFoundError()),
    ("", subprocess.TimeoutExpired("git", 8)),
])
def test_failed_git_fallback_does_not_claim_update_status(monkeypatch, stdout, error):
    get = Mock(return_value=Mock(status_code=429, headers={}))
    monkeypatch.setattr("requests.get", get)
    monkeypatch.setattr(update_check.subprocess, "run", Mock(
        return_value=subprocess.CompletedProcess([], 0, stdout=stdout),
        side_effect=error))
    monkeypatch.setattr(update_check, "_LATEST_COMMIT_INFO", {"sha": "1234567"})
    assert update_check.latest_release() is None
    assert not update_check.latest_commit_info()
    get.assert_called_once()


def test_rate_limited_zip_retries_same_revision_without_token(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "test-token")
    limited = Mock(status_code=429, headers={})
    ok = Mock(status_code=200)
    get = Mock(side_effect=[limited, ok])
    assert update_check._download_archive(get, "abcdef0") is ok
    limited.close.assert_called_once()
    assert get.call_args_list[0].kwargs["headers"]["Authorization"] == "Bearer test-token"
    assert get.call_args.args[0] == "https://github.com/matule123/Ultrapilot/archive/abcdef0.zip"
    assert "Authorization" not in get.call_args.kwargs["headers"]


@pytest.mark.parametrize("status, message, calls", [
    (401, "rejected the update token", 1),
    (404, "not visible", 2),
    (403, "commits API returned HTTP 403", 2),
])
def test_access_error_has_distinct_diagnostic(monkeypatch, caplog, status, message, calls):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    get = Mock(return_value=Mock(status_code=status, headers={}))
    monkeypatch.setattr("requests.get", get)
    with caplog.at_level(logging.WARNING):
        assert update_check.latest_release() is None
    assert get.call_count == calls
    assert get.call_args_list[0].args[0] == (
        "https://api.github.com/repos/matule123/Ultrapilot/commits/main")
    assert message in caplog.text
    assert "test-token" not in caplog.text
