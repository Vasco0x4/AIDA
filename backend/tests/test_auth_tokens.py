"""
Session and API tokens: HS256 JWTs signed with SECRET_KEY, by PyJWT.

AIDA used python-jose until v1.2, dropped because it has no fix for
GHSA-3qf3-8w2g-rqmx. The tokens it issued, including the CLI's one-year API
tokens, must still be accepted after the switch.
"""
import base64
import json

import jwt
import pytest

import auth

# 64 bytes, like the keys bootstrap_secrets generates (token_urlsafe(48)).
LEGACY_KEY = "legacy-python-jose-test-key-0123456789abcdefghijklmnopqrstuvwxyz"

# Minted by python-jose 3.5.0 with LEGACY_KEY, as create_access_token and
# create_api_token did: sub "42", username "legacy", exp 2100-01-01. The last
# one expired on 2001-01-01.
JOSE_ACCESS = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiI0MiIsInVzZXJuYW1lIjoibGVnYWN5IiwiZXhwIjo0MTAyNDQ0ODAwfQ."
    "Wt3pn1dEvJ7mhbkD7xKzdLfr2SbDcbBL36gEID81iBI"
)
JOSE_API = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiI0MiIsInVzZXJuYW1lIjoibGVnYWN5IiwiZXhwIjo0MTAyNDQ0ODAwLCJ0eXBlIjoiYXBpIn0."
    "YVjYOy0wJtBQeXaOJIDe0tVasVoT2QE4e_U9rkan7Z8"
)
JOSE_EXPIRED = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiI0MiIsInVzZXJuYW1lIjoibGVnYWN5IiwiZXhwIjo5NzgzMDcyMDB9."
    "XRS2yV-n4ywbRYDzkQod0T8ewnxtCOX8nhEqoWlJJmg"
)


@pytest.fixture
def legacy_key(monkeypatch):
    monkeypatch.setattr(auth, "SECRET_KEY", LEGACY_KEY)


def _b64(data: dict) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def test_tokens_issued_by_python_jose_are_still_accepted(legacy_key):
    assert auth.decode_token(JOSE_ACCESS) == {
        "sub": "42", "username": "legacy", "exp": 4102444800,
    }
    assert auth.decode_token(JOSE_API)["type"] == "api"
    assert auth.decode_token(JOSE_EXPIRED) is None


def test_issued_tokens_round_trip(legacy_key):
    claims = auth.decode_token(auth.create_access_token(7, "alice"))
    assert claims["sub"] == "7" and claims["username"] == "alice"
    assert "type" not in claims
    assert auth.decode_token(auth.create_api_token(7, "alice"))["type"] == "api"


def test_bad_tokens_are_refused(legacy_key, monkeypatch):
    token = auth.create_access_token(7, "alice")
    payload = {"sub": "7", "username": "alice", "exp": 4102444800}

    # Unsigned (alg "none") and other algorithms than HS256, even with the key.
    unsigned = f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(payload)}."
    hs512 = jwt.encode(payload, LEGACY_KEY, algorithm="HS512")
    for bad in (unsigned, hs512, "not-a-jwt", "", token[:-2] + "xx"):
        assert auth.decode_token(bad) is None, bad

    monkeypatch.setattr(auth, "SECRET_KEY", "another-key-0123456789abcdefghijkl")
    assert auth.decode_token(token) is None
    assert auth.decode_token(JOSE_ACCESS) is None
