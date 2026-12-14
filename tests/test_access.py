import time

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from app import access
from app.config import AccessConfig

CFG = AccessConfig(team_domain="team.cloudflareaccess.com", aud="aud123")
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeJWKS:
    def __init__(self, key):
        self.key = key.public_key()

    def get_signing_key_from_jwt(self, token):
        return self


def token(key=KEY, **over):
    claims = {"aud": ["aud123"], "iss": "https://team.cloudflareaccess.com", "exp": int(time.time()) + 60,
              "email": "me@example.com"} | over
    return jwt.encode(claims, key, algorithm="RS256")


def test_valid_token_passes():
    assert access.verify(CFG, token(), FakeJWKS(KEY))


def test_rejects_bad_tokens():
    j = FakeJWKS(KEY)
    assert not access.verify(CFG, "", j)
    assert not access.verify(CFG, token(aud=["other-app"]), j)
    assert not access.verify(CFG, token(iss="https://evil.cloudflareaccess.com"), j)
    assert not access.verify(CFG, token(exp=int(time.time()) - 10), j)
    assert not access.verify(CFG, token(key=OTHER), j)  # signed by someone else


def test_only_proxied_requests_are_checked():
    assert access.needs_check({"x-forwarded-for": "1.2.3.4"})
    assert not access.needs_check({})
    assert not access.enabled(AccessConfig())
    assert access.enabled(CFG)
