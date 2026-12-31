import pytest
from khayyam_math import KhayyamMath


def test_gemini_needs_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        KhayyamMath(provider="gemini")


def test_gemini_default_model_and_endpoint(monkeypatch):
    monkeypatch.delenv("KHAYYAM_MODEL", raising=False)
    k = KhayyamMath(provider="gemini", api_key="test-key")
    assert k.model == "gemini-3.5-flash-lite"
    assert "generativelanguage.googleapis.com" in str(k._backend._client.base_url)
