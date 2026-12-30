"""Accounts on sites that need one per employer (Workday).

`~/.autoapply/accounts.yaml` lists them; the password itself goes in the system keyring, or in that
file (readable only by you) when there's no working keyring. A password is only ever filled on the
exact site it was saved for, and is never read back from a page.
"""

from __future__ import annotations

import os
import secrets
import string
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

import yaml

from .. import config
from ..sources import urls

SERVICE = "autoapply"
SYMBOLS = "!@#$%*-_+="


@dataclass
class Account:
    site: str  # host/tenant
    email: str
    state: str = "pending"  # pending: filled into a sign-up form / confirmed: got past sign-in
    created: str = ""
    where: str = "keyring"  # keyring / file
    password: str | None = None  # only when where == "file"

    def __repr__(self) -> str:  # never let a password reach a log or traceback
        return f"Account(site={self.site!r}, email={self.email!r}, state={self.state!r}, where={self.where!r})"


def site_key(url: str) -> str | None:
    """The account a page belongs to: exact host + tenant. None if it isn't a Workday page over https."""
    try:
        if urlsplit(url).scheme != "https":
            return None
    except ValueError:
        return None
    ref = urls.parse(url)
    if ref is None or ref.ats != "workday":
        return None
    host, tenant, _ = ref.slug.split("/")
    return f"{host}/{tenant}".lower()


def generate_password(length: int = 20) -> str:
    sets = [string.ascii_uppercase, string.ascii_lowercase, string.digits, SYMBOLS]
    chars = [secrets.choice(s) for s in sets]
    chars += [secrets.choice("".join(sets)) for _ in range(length - len(chars))]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _ring_get(site: str) -> str | None:
    try:
        import keyring

        return keyring.get_password(SERVICE, site)
    except Exception:
        return None


def _ring_set(site: str, password: str) -> bool:
    """Save to the keyring and check it stuck (some systems have a backend that stores nothing)."""
    try:
        import keyring

        keyring.set_password(SERVICE, site, password)
    except Exception:
        return False
    return _ring_get(site) == password


def _ring_delete(site: str) -> None:
    try:
        import keyring

        keyring.delete_password(SERVICE, site)
    except Exception:
        pass


class Accounts:
    def __init__(self, items: dict[str, Account] | None = None):
        self.items = items or {}

    @classmethod
    def load(cls) -> "Accounts":
        path = config.accounts_path()
        raw = (yaml.safe_load(path.read_text()) or {}) if path.exists() else {}
        return cls({site: Account(site=site, **data) for site, data in raw.items()})

    def _save(self) -> None:
        path = config.accounts_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        body = {}
        for site, a in self.items.items():
            d = asdict(a)
            d.pop("site")
            if d["password"] is None:
                d.pop("password")
            body[site] = d
        # mkstemp creates the file as 600, so it's never readable by others, even briefly.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".accounts-")
        try:
            with os.fdopen(fd, "w") as f:
                f.write("# AutoApply site accounts. Manage with `accounts list | show | set | forget`.\n")
                yaml.safe_dump(body, f, sort_keys=False, allow_unicode=True)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise

    def get(self, site: str) -> Account | None:
        return self.items.get(site.lower())

    def password(self, site: str) -> str | None:
        a = self.get(site)
        if a is None:
            return None
        return a.password if a.where == "file" else _ring_get(a.site)

    def set(self, site: str, email: str, password: str, state: str = "confirmed") -> Account:
        site = site.lower()
        ring = _ring_set(site, password)
        a = Account(site, email, state, datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                    "keyring" if ring else "file", None if ring else password)
        self.items[site] = a
        self._save()
        return a

    def create(self, site: str, email: str) -> Account:
        """A new account with a generated password, saved before it's used anywhere."""
        return self.set(site, email, generate_password(), "pending")

    def confirm(self, site: str) -> None:
        a = self.get(site)
        if a and a.state != "confirmed":
            a.state = "confirmed"
            self._save()

    def set_email(self, site: str, email: str) -> None:
        a = self.get(site)
        if a and a.email != email:
            a.email = email
            self._save()

    def forget(self, site: str) -> bool:
        a = self.items.pop(site.lower(), None)
        if a is None:
            return False
        if a.where == "keyring":
            _ring_delete(a.site)
        self._save()
        return True
