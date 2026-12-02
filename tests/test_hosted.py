# Copyright 2026 UWIT, University of Washington
# SPDX-License-Identifier: Apache-2.0

"""Hosted-mode settings: a missing or wrong setting stops startup with a clear message."""

import pytest

from kb_mcp.auth import DEFAULT_REDIRECT_URIS
from kb_mcp.hosted import SettingsError, provider_from_env

BASE = {
    "KB_PUBLIC_URL": "https://kb.example.uw.edu/",
    "KB_SIGNING_KEY": "k" * 40,
    "GITHUB_ORG": "uw-it-aca",
    "GITHUB_APP_ID": "123",
    "GITHUB_APP_CLIENT_ID": "Iv1.test",
    "GITHUB_APP_CLIENT_SECRET": "shh",
    "GITHUB_APP_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nx\n-----END PRIVATE KEY-----\n",
}


def test_complete_settings():
    provider = provider_from_env(BASE)
    assert provider.config.public_url == "https://kb.example.uw.edu"  # trailing slash dropped
    assert provider.config.callback_url == "https://kb.example.uw.edu/auth/callback"
    assert provider.config.redirect_uris == DEFAULT_REDIRECT_URIS
    assert provider.github.org == "uw-it-aca"
    assert provider.github.web_url == "https://github.com"


@pytest.mark.parametrize("name", [
    "KB_PUBLIC_URL", "KB_SIGNING_KEY", "GITHUB_ORG",
    "GITHUB_APP_ID", "GITHUB_APP_CLIENT_ID", "GITHUB_APP_CLIENT_SECRET",
])
def test_missing_setting_is_named(name):
    env = {k: v for k, v in BASE.items() if k != name}
    with pytest.raises(SettingsError, match=name):
        provider_from_env(env)
    with pytest.raises(SettingsError, match=name):
        provider_from_env({**env, name: ""})


def test_private_key_from_file(tmp_path):
    key = tmp_path / "app.pem"
    key.write_text(BASE["GITHUB_APP_PRIVATE_KEY"])
    env = {k: v for k, v in BASE.items() if k != "GITHUB_APP_PRIVATE_KEY"}
    provider = provider_from_env({**env, "GITHUB_APP_PRIVATE_KEY_FILE": str(key)})
    assert provider.github._private_key.startswith("-----BEGIN PRIVATE KEY-----")


def test_missing_private_key():
    env = {k: v for k, v in BASE.items() if k != "GITHUB_APP_PRIVATE_KEY"}
    with pytest.raises(SettingsError, match="GITHUB_APP_PRIVATE_KEY"):
        provider_from_env(env)


def test_private_key_file_that_doesnt_exist(tmp_path):
    env = {k: v for k, v in BASE.items() if k != "GITHUB_APP_PRIVATE_KEY"}
    with pytest.raises(OSError):
        provider_from_env({**env, "GITHUB_APP_PRIVATE_KEY_FILE": str(tmp_path / "missing.pem")})


def test_extra_redirect_uris():
    provider = provider_from_env({**BASE, "KB_REDIRECT_URIS": " https://a.example/cb , ,https://b.example/cb"})
    assert provider.config.redirect_uris == DEFAULT_REDIRECT_URIS + ("https://a.example/cb", "https://b.example/cb")


def test_short_signing_key_stops_startup():
    with pytest.raises(ValueError, match="at least 32 characters"):
        provider_from_env({**BASE, "KB_SIGNING_KEY": "too-short"})
