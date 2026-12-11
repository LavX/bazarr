import hashlib
import hmac
from unittest.mock import patch, MagicMock  # noqa: F401

import pytest  # noqa: F401
from subtitles.tools.translate.services.auth import get_translator_auth_headers


KEY_HEX = "79866a5b6ef41b78681a7f774f6628fe66c49b0f0c96808cc3f48acbbfe1ac41"
AUTH_MESSAGE = b"subtitle-translator-auth-v1"


class TestGetTranslatorAuthHeaders:
    def test_no_key_returns_empty(self):
        with patch("subtitles.tools.translate.services.auth.settings") as mock_settings:
            mock_settings.translator.openrouter_encryption_key = ""
            result = get_translator_auth_headers()
            assert result == {}

    def test_with_key_returns_token_header(self):
        with patch("subtitles.tools.translate.services.auth.settings") as mock_settings:
            mock_settings.translator.openrouter_encryption_key = KEY_HEX
            result = get_translator_auth_headers()
            assert "X-Auth-Token" in result

    def test_token_is_correct_hmac(self):
        with patch("subtitles.tools.translate.services.auth.settings") as mock_settings:
            mock_settings.translator.openrouter_encryption_key = KEY_HEX
            result = get_translator_auth_headers()
            expected = hmac.new(
                bytes.fromhex(KEY_HEX),
                AUTH_MESSAGE,
                hashlib.sha256,
            ).hexdigest()
            assert result["X-Auth-Token"] == expected

    def test_token_is_deterministic(self):
        with patch("subtitles.tools.translate.services.auth.settings") as mock_settings:
            mock_settings.translator.openrouter_encryption_key = KEY_HEX
            r1 = get_translator_auth_headers()
            r2 = get_translator_auth_headers()
            assert r1 == r2

    def test_override_key_takes_precedence(self):
        other_key = "a" * 64
        with patch("subtitles.tools.translate.services.auth.settings") as mock_settings:
            mock_settings.translator.openrouter_encryption_key = KEY_HEX
            result = get_translator_auth_headers(encryption_key=other_key)
            expected = hmac.new(
                bytes.fromhex(other_key),
                AUTH_MESSAGE,
                hashlib.sha256,
            ).hexdigest()
            assert result["X-Auth-Token"] == expected

    def test_override_empty_key_returns_empty(self):
        """Explicit empty override should skip auth even if settings has a key."""
        with patch("subtitles.tools.translate.services.auth.settings") as mock_settings:
            mock_settings.translator.openrouter_encryption_key = ""
            result = get_translator_auth_headers(encryption_key="")
            assert result == {}

    def test_explicit_empty_override_ignores_the_stored_key(self):
        """An empty key typed into the form means encryption off, not "use the saved key"."""
        with patch("subtitles.tools.translate.services.auth.settings") as mock_settings:
            mock_settings.translator.openrouter_encryption_key = KEY_HEX
            assert get_translator_auth_headers(encryption_key="") == {}

    def test_omitted_override_still_uses_the_stored_key(self):
        with patch("subtitles.tools.translate.services.auth.settings") as mock_settings:
            mock_settings.translator.openrouter_encryption_key = KEY_HEX
            assert "X-Auth-Token" in get_translator_auth_headers(encryption_key=None)

    def test_token_length(self):
        with patch("subtitles.tools.translate.services.auth.settings") as mock_settings:
            mock_settings.translator.openrouter_encryption_key = KEY_HEX
            result = get_translator_auth_headers()
            assert len(result["X-Auth-Token"]) == 64  # SHA-256 hex


class TestAuthHeadersInProxy:
    """Test that auth headers are used in the translator proxy module."""

    def test_proxy_imports_shared_auth(self):
        """Verify translator.py imports the shared auth function (source inspection)."""
        import ast
        import os

        # Read the source directly to avoid triggering api.__init__ side effects
        translator_path = os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "bazarr",
            "api",
            "translator",
            "translator.py",
        )
        with open(translator_path) as f:
            tree = ast.parse(f.read())
        # Check that there's an import of get_translator_auth_headers from the shared module
        found = False
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.module == "subtitles.tools.translate.services.auth" and any(
                    alias.name == "get_translator_auth_headers" for alias in node.names
                ):
                    found = True
                    break
        assert found, (
            "translator.py should import get_translator_auth_headers from shared auth module"
        )

    def test_translator_service_imports_shared_auth(self):
        """Verify openrouter_translator.py uses the shared auth function."""
        from subtitles.tools.translate.services.openrouter_translator import (
            get_translator_auth_headers as svc_fn,
        )
        from subtitles.tools.translate.services.auth import (
            get_translator_auth_headers as shared_fn,
        )

        assert svc_fn is shared_fn
