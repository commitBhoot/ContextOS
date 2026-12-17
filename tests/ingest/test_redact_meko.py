from contextos.ingest.redact import redact

FAKE = "mko_tkn_" + "a1b2c3d4e5" * 4


def test_bare_meko_token_is_redacted():
    for text in (FAKE, f"key is {FAKE}", f"{FAKE}\napi key for meko"):
        result = redact(text)
        assert FAKE not in result.body
        assert result.count == 1
