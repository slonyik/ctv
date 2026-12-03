import pytest

ADMIN = {"username": "admin", "password": "admin-pass"}


def sign_in_admin(client):
    """Create the first admin (or sign in as it) so the client carries a session cookie."""
    r = client.post("/api/auth/setup", json=ADMIN)
    if r.status_code == 409:
        r = client.post("/api/auth/login", json=ADMIN)
    assert r.status_code == 200, r.text
    return r.json()["user"]


@pytest.fixture
def signin():
    return sign_in_admin
