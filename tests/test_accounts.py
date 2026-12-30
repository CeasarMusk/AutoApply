"""Site accounts: passwords are strong, private, and tied to one exact site."""

import stat
import string

import pytest
from typer.testing import CliRunner

from autoapply import config
from autoapply.apply.accounts import Accounts, generate_password, site_key

SITE = "acme.wd5.myworkdayjobs.com/acme"


def test_generated_passwords():
    seen = {generate_password() for _ in range(200)}
    assert len(seen) == 200
    for p in seen:
        assert len(p) == 20
        assert any(c in string.ascii_uppercase for c in p) and any(c in string.ascii_lowercase for c in p)
        assert any(c.isdigit() for c in p) and any(not c.isalnum() for c in p)


@pytest.mark.parametrize("url,key", [
    ("https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Austin/Dev_R1/apply/applyManually", SITE),
    ("https://acme.wd5.myworkdayjobs.com/Careers/login", SITE),
    ("https://wd5.myworkdaysite.com/recruiting/acme/Careers/job/x", "wd5.myworkdaysite.com/acme"),
    ("http://acme.wd5.myworkdayjobs.com/Careers", None),  # not encrypted
    ("https://acme.wd5.myworkdayjobs.com.evil.com/Careers", None),
    ("https://evil.com/acme.wd5.myworkdayjobs.com/Careers", None),
])
def test_site_key(url, key):
    assert site_key(url) == key


def test_keyring_keeps_password_out_of_the_file(fake_keyring):
    a = Accounts.load().create(SITE, "alex@example.com")
    book = Accounts.load()
    pw = book.password(SITE)
    assert a.where == "keyring" and a.state == "pending" and len(pw) == 20
    assert pw not in config.accounts_path().read_text()
    book.confirm(SITE)
    assert Accounts.load().get(SITE).state == "confirmed" and Accounts.load().password(SITE) == pw
    assert book.forget(SITE) and not fake_keyring and Accounts.load().get(SITE) is None


def test_file_fallback_is_private(monkeypatch):
    import keyring

    def broken(*_):
        raise RuntimeError("no keyring")
    monkeypatch.setattr(keyring, "set_password", broken)
    a = Accounts.load().create(SITE, "alex@example.com")
    assert a.where == "file" and a.password not in repr(a)
    assert stat.S_IMODE(config.accounts_path().stat().st_mode) == 0o600
    assert Accounts.load().password(SITE) == a.password


def test_keyring_that_stores_nothing_falls_back(monkeypatch):
    import keyring

    monkeypatch.setattr(keyring, "set_password", lambda *_: None)
    assert Accounts.load().create(SITE, "alex@example.com").where == "file"


def test_list_hides_passwords():
    from autoapply.cli import app

    Accounts.load().set(SITE, "alex@example.com", "hunter2-Secret")
    out = CliRunner().invoke(app, ["accounts", "list"], env={"COLUMNS": "200"}).output
    assert "alex@example.com" in out and "hunter2" not in out
    assert "hunter2-Secret" in CliRunner().invoke(app, ["accounts", "show", "acme"]).output
