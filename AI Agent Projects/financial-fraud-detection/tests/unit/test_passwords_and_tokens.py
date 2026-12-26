from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from auth.passwords import MAX_PASSWORD_LENGTH, PasswordPolicyError, PasswordService, password_problems, validate_password
from auth.tokens import TokenError, TokenService, generate_refresh_token, hash_refresh_token

SECRET = "unit-test-secret-" + "k" * 40


@pytest.fixture(scope="module")
def passwords() -> PasswordService:
    return PasswordService()


def make_tokens(clock=None, secret: str = SECRET, **kw) -> TokenService:  # type: ignore[no-untyped-def]
    args = {"issuer": "fraud-platform", "audience": "fraud-platform-api", "access_ttl": timedelta(minutes=15)}
    args.update(kw)
    if clock is not None:
        args["clock"] = clock
    return TokenService(secret, **args)


# ------------------------------------------------------------------ passwords
def test_argon2id_hash_and_verify(passwords: PasswordService) -> None:
    digest = passwords.hash("S3cure-Passphrase!")
    assert digest.startswith("$argon2id$")
    assert "S3cure-Passphrase!" not in digest
    assert passwords.verify(digest, "S3cure-Passphrase!")
    assert not passwords.verify(digest, "s3cure-passphrase!")


def test_hashes_are_salted(passwords: PasswordService) -> None:
    assert passwords.hash("Same-Passw0rd!!") != passwords.hash("Same-Passw0rd!!")


def test_verify_handles_missing_or_garbage_hash(passwords: PasswordService) -> None:
    assert not passwords.verify(None, "anything")
    assert not passwords.verify("not-a-hash", "anything")
    assert not passwords.verify(passwords.hash("Valid-Passw0rd!"), "x" * (MAX_PASSWORD_LENGTH + 1))


def test_fresh_hash_needs_no_rehash(passwords: PasswordService) -> None:
    assert not passwords.needs_rehash(passwords.hash("Valid-Passw0rd!"))


@pytest.mark.parametrize(
    ("password", "fragment"),
    [
        ("Sh0rt!", "at least 12"),
        ("alllowercaseletters", "three of"),
        ("Password123", "at least 12"),
        ("Password1234", "too common"),
        ("Alice-Strong-Pass1", "username"),
        ("A1!" + "a" * 200, "at most"),
    ],
)
def test_password_policy_rejects(password: str, fragment: str) -> None:
    problems = password_problems(password, min_length=12, username="alice")
    assert any(fragment in p for p in problems), problems


def test_password_policy_accepts_strong_password() -> None:
    validate_password("Corr3ct-Horse-Battery!", min_length=12, username="alice")


def test_password_policy_error_does_not_contain_password() -> None:
    with pytest.raises(PasswordPolicyError) as err:
        validate_password("weakpass", min_length=12)
    assert "weakpass" not in str(err.value)


# --------------------------------------------------------------------- tokens
def test_access_token_round_trip() -> None:
    tokens = make_tokens()
    token, claims = tokens.create_access_token(user_id="u1", username="alice", roles=["ADMIN"], version=3)
    decoded = tokens.decode_access_token(token)
    assert decoded.sub == "u1" and decoded.roles == ["ADMIN"] and decoded.ver == 3
    assert decoded.jti == claims.jti
    assert decoded.exp - decoded.iat == 15 * 60


def test_each_token_has_unique_jti() -> None:
    tokens = make_tokens()
    a, _ = tokens.create_access_token(user_id="u", username="a", roles=[], version=0)
    b, _ = tokens.create_access_token(user_id="u", username="a", roles=[], version=0)
    assert tokens.decode_access_token(a).jti != tokens.decode_access_token(b).jti


def test_expired_token_rejected() -> None:
    past = make_tokens(clock=lambda: datetime.now(UTC) - timedelta(hours=1))
    token, _ = past.create_access_token(user_id="u", username="a", roles=[], version=0)
    with pytest.raises(TokenError, match="expired"):
        make_tokens().decode_access_token(token)


def test_token_signed_with_other_secret_rejected() -> None:
    token, _ = make_tokens(secret="another-secret-" + "z" * 40).create_access_token(
        user_id="u", username="a", roles=["ADMIN"], version=0)
    with pytest.raises(TokenError):
        make_tokens().decode_access_token(token)


def test_tampered_payload_rejected() -> None:
    tokens = make_tokens()
    token, _ = tokens.create_access_token(user_id="u", username="a", roles=["READ_ONLY"], version=0)
    header, payload, signature = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
    claims["roles"] = ["ADMIN"]  # privilege escalation attempt
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    with pytest.raises(TokenError):
        tokens.decode_access_token(f"{header}.{forged}.{signature}")


@pytest.mark.parametrize(("field", "value"), [("aud", "other-api"), ("iss", "evil-issuer"), ("typ", "refresh")])
def test_wrong_audience_issuer_or_type_rejected(field: str, value: str) -> None:
    tokens = make_tokens()
    _, claims = tokens.create_access_token(user_id="u", username="a", roles=[], version=0)
    payload = claims.model_dump() | {field: value}
    with pytest.raises(TokenError):
        tokens.decode_access_token(jwt.encode(payload, SECRET, algorithm="HS256"))


def test_alg_none_token_rejected() -> None:
    tokens = make_tokens()
    _, claims = tokens.create_access_token(user_id="u", username="a", roles=["ADMIN"], version=0)
    unsigned = jwt.encode(claims.model_dump(), key=None, algorithm="none")
    with pytest.raises(TokenError):
        tokens.decode_access_token(unsigned)


def test_algorithm_not_in_allow_list_rejected() -> None:
    long_secret = SECRET + "p" * 20  # >= 64 bytes, so HS512 itself is not the problem
    tokens = make_tokens(secret=long_secret)
    _, claims = tokens.create_access_token(user_id="u", username="a", roles=[], version=0)
    with pytest.raises(TokenError):
        tokens.decode_access_token(jwt.encode(claims.model_dump(), long_secret, algorithm="HS512"))


def test_secret_length_must_match_algorithm() -> None:
    from pydantic import ValidationError

    from app.config import Settings

    with pytest.raises(ValidationError, match="64"):
        Settings(jwt_algorithm="HS512", jwt_secret_key="s" * 40, _env_file=None)
    Settings(jwt_algorithm="HS512", jwt_secret_key="s" * 64, _env_file=None)


def test_missing_required_claim_rejected() -> None:
    tokens = make_tokens()
    _, claims = tokens.create_access_token(user_id="u", username="a", roles=[], version=0)
    payload = claims.model_dump()
    del payload["jti"]
    with pytest.raises(TokenError):
        tokens.decode_access_token(jwt.encode(payload, SECRET, algorithm="HS256"))


@pytest.mark.parametrize("garbage", ["", "abc", "a.b.c", "Bearer x.y.z"])
def test_garbage_tokens_rejected(garbage: str) -> None:
    with pytest.raises(TokenError):
        make_tokens().decode_access_token(garbage)


def test_short_secret_refused() -> None:
    with pytest.raises(ValueError):
        make_tokens(secret="too-short")


def test_refresh_tokens_are_random_and_stored_hashed() -> None:
    raw1, hash1 = generate_refresh_token()
    raw2, _ = generate_refresh_token()
    assert raw1 != raw2 and len(raw1) >= 60
    assert hash1 == hash_refresh_token(raw1) and raw1 not in hash1 and len(hash1) == 64
