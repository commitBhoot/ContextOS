import json
import re
from dataclasses import asdict

from contextos.ingest import RULESET_ID, redact, redact_deep

SECRETS = {
    "anthropic": "sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789",
    "openai": "sk-proj-ZyXwVuTsRqPoNmLkJiHgFeDcBa9876543210",
    "github": "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "awsId": "AKIAIOSFODNN7EXAMPLE",
    "awsSecret": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "password": "hunter2-Sup3rS3cret",
    "bearer": "abcDEF1234567890ghijKLMN",
    "pemBody": "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7",
    "urlPass": "p4ssw0rdInUrl",
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
}

SAMPLE = "\n".join([
    f"export ANTHROPIC_API_KEY={SECRETS['anthropic']}",
    f"openai key {SECRETS['openai']} and token {SECRETS['github']}",
    f"aws_access_key_id = {SECRETS['awsId']}",
    f"aws_secret_access_key = {SECRETS['awsSecret']}",
    f'db password="{SECRETS["password"]}"',
    f'curl -H "Authorization: Bearer {SECRETS["bearer"]}" https://x',
    f"-----BEGIN RSA PRIVATE KEY-----\n{SECRETS['pemBody']}\n-----END RSA PRIVATE KEY-----",
    f"postgres://admin:{SECRETS['urlPass']}@db.local:5432/app",
    f"jwt {SECRETS['jwt']}",
])


def test_redact_removes_every_secret_and_reports_offsets_of_placeholders():
    r = redact(SAMPLE)
    for name, s in SECRETS.items():
        assert s not in r.body, f"secret {name} leaked"
    assert r.count >= len(SECRETS) - 1, f"count {r.count}"
    for red in r.redactions:
        assert re.fullmatch(r"\[REDACTED:[a-z_]+\]", r.body[red.start:red.end])
        assert len(red.rule_id) > 0
        assert ",".join(sorted(asdict(red))) == "end,kind,rule_id,start"
    assert r.ruleset == RULESET_ID
    assert re.fullmatch(r"redact-v1-[0-9a-f]{12}", RULESET_ID)
    # Non-secret context survives
    assert "postgres://admin:" in r.body
    assert "-----BEGIN" not in r.body or SECRETS["pemBody"] not in r.body


def test_redact_is_deterministic_and_leaves_clean_text_untouched():
    assert redact(SAMPLE) == redact(SAMPLE)
    clean = "Refactor the ingest runner; see docs/design/02-schema-notes.md for checkpoint semantics."
    r = redact(clean)
    assert r.body == clean
    assert r.count == 0
    assert r.redactions == []


def test_redact_skips_obvious_placeholders():
    r = redact("password=${DB_PASSWORD} and api_key: <your-key-here>")
    assert r.count == 0


def test_redact_deep_redacts_nested_strings():
    d = redact_deep({"key": f'Bash:curl -u x:y -H "Authorization: Bearer {SECRETS["bearer"]}"', "n": 1,
                     "arr": [SECRETS["awsId"]]})
    assert SECRETS["bearer"] not in json.dumps(d.value)
    assert SECRETS["awsId"] not in json.dumps(d.value)
    assert d.count == 2
