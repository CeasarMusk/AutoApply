"""`accounts`: logins for sites that need one per employer (Workday)."""

from __future__ import annotations

import questionary
import typer
from rich.console import Console
from rich.markup import escape as esc
from rich.table import Table

from . import config
from .apply.accounts import Accounts, site_key

console = Console()
accounts_app = typer.Typer(help="Logins for sites that need an account per employer (Workday).", no_args_is_help=True)


def _fail(msg: str) -> None:
    console.print(f"[red]{esc(msg)}[/red]")
    raise typer.Exit(1)


def _find(accounts: Accounts, text: str) -> str:
    """A saved site from its key, a page link, or a unique part of its name ("nvidia")."""
    key = site_key(text) or text.lower()
    if accounts.get(key):
        return key
    hits = [s for s in accounts.items if text.lower() in s]
    if len(hits) != 1:
        _fail(f"More than one account matches '{text}': {', '.join(hits)}" if hits else f"No saved account for '{text}'.")
    return hits[0]


@accounts_app.command("list")
def accounts_list() -> None:
    """Saved site accounts (without passwords)."""
    accounts = Accounts.load()
    if not accounts.items:
        console.print("No accounts yet. AutoApply makes one when you apply on a Workday site.")
        return
    t = Table(title="Site accounts", expand=True)
    for col in ("Site", "Email", "Status", "Password in", "Created"):
        t.add_column(col)
    for a in accounts.items.values():
        t.add_row(esc(a.site), esc(a.email), "signed in before" if a.state == "confirmed" else "sign-up not finished",
                  "system keyring" if a.where == "keyring" else "accounts.yaml", a.created)
    console.print(t)


@accounts_app.command("show")
def accounts_show(site: str = typer.Argument(..., help="Site, page link, or part of the name")) -> None:
    """Show one account's email and password."""
    accounts = Accounts.load()
    key = _find(accounts, site)
    password = accounts.password(key)
    console.print(f"Email:    {esc(accounts.get(key).email)}", highlight=False)
    console.print(f"Password: {esc(password) if password else '(not found in the keyring)'}", highlight=False, soft_wrap=True)


@accounts_app.command("set")
def accounts_set(site: str = typer.Argument(..., help="A link to any page of the employer's Workday site")) -> None:
    """Save the login of an account you already have."""
    accounts = Accounts.load()
    key = site_key(site) or _find(accounts, site)
    old = accounts.get(key)
    email = questionary.text(f"Email for {key}:", default=old.email if old else "").ask()
    password = questionary.password("Password (hidden):").ask() if email else None
    if not email or not password:
        console.print("Nothing saved.")
        return
    a = accounts.set(key, email.strip(), password)
    where = "your system keyring" if a.where == "keyring" else f"{config.accounts_path()} (no keyring available; only you can read it)"
    console.print(f"[green]Saved[/green] in {esc(where)}.")


@accounts_app.command("forget")
def accounts_forget(site: str = typer.Argument(..., help="Site, page link, or part of the name")) -> None:
    """Delete a saved login. The account on the employer's site isn't touched."""
    accounts = Accounts.load()
    key = _find(accounts, site)
    if not questionary.confirm(f"Delete the saved login for {key}?", default=False).ask():
        return
    accounts.forget(key)
    console.print(f"Forgot {esc(key)}.")


def register(app: typer.Typer) -> None:
    app.add_typer(accounts_app, name="accounts")
