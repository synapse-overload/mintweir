"""The questions that ``foundry setup`` asks in a terminal.

Each screen is skipped when a flag, or the account itself, already answers it.
Nothing is changed here, except that a missing Azure sign-in is saved: the
answers become a Plan that the caller applies.
"""

from collections.abc import Sequence
from typing import override

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.document import Document
from prompt_toolkit.filters import has_focus
from prompt_toolkit.key_binding import (
    KeyBindings,
    KeyPressEvent,
    merge_key_bindings,
)
from prompt_toolkit.layout import HSplit, Layout
from prompt_toolkit.shortcuts import input_dialog, yes_no_dialog
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.validation import ValidationError, Validator
from prompt_toolkit.widgets import Button, Dialog, Label, RadioList

from mintweir.foundry import account as foundry_account
from mintweir.foundry import azure, login
from mintweir.foundry import firewall as foundry_firewall
from mintweir.foundry.account import AccountSelection, Target
from mintweir.foundry.azure import FoundryError
from mintweir.proxy.address import launch_port
from mintweir.setup.plan import Plan, SetupOptions, check_port, port_value
from mintweir.shared import settings

TITLE = "Foundry proxy setup"

# What has the focus is a bar in one color, whether an entry or a button. The library
# gives entries no color of their own. It also draws buttons as "<  Next  >", whose
# brackets are hidden here in the color behind them.
STYLE = Style.from_dict(
    {
        "button": "bg:#cccccc",
        "button.arrow": "#cccccc",
        "button.focused button": "bg:#aa0000 #ffffff",
        "button.focused button.arrow": "#aa0000",
        "radio-selected": "bg:#cccccc",
        "focused-list radio-selected": "bg:#aa0000 #ffffff",
    }
)

# Longer lists show where they are; for a short one a scrollbar is only in the way.
LONG_LIST = 10

SIGN_IN_METHODS = (
    ("device-code", "Enter a code in a browser on any device (also over SSH)"),
    ("browser", "Open a browser on this machine (security keys, single sign-on)"),
    ("managed-identity", "Use the managed identity of this Azure machine"),
)


class Cancelled(Exception):
    """The user left a screen without answering."""


def ask(options: SetupOptions) -> Plan | None:
    """Ask whatever the flags leave open. Returns None if the user cancels."""
    try:
        subscriptions = _signed_in_subscriptions()
        target = _account(options.account, subscriptions)
        port = options.port or _port()
        update_firewall = _firewall(options, target)

        plan = Plan(target, port, update_firewall, options.old_ip)
        _confirm(plan)
    except Cancelled:
        return None
    return plan


# --- Screens ------------------------------------------------------------------


def _show[Answer](screen: Application[Answer]) -> Answer:
    """Run a screen. Ctrl+C leaves setup, which the library's dialogs ignore."""
    keys = KeyBindings()

    @keys.add("c-c")
    def _(event: KeyPressEvent) -> None:
        event.app.exit(exception=Cancelled())

    present = [screen.key_bindings] if screen.key_bindings is not None else []
    screen.key_bindings = merge_key_bindings([*present, keys])
    return screen.run()


def _choose(text: str, options: Sequence[tuple[str, str]], default: str) -> str:
    """Let the user pick one of the (value, label) options.

    The library's own dialog has a highlighted entry and, apart from it, a chosen
    one. Here they are the same, so that "Next" takes what the user sees.
    """
    width = max(get_cwidth(label) for _, label in options) + 1
    padded = [
        (value, label + " " * (width - get_cwidth(label))) for value, label in options
    ]
    entries = RadioList(
        padded,
        default=default,
        select_on_focus=True,
        show_cursor=False,
        show_scrollbar=len(options) > LONG_LIST,
    )

    def accept() -> None:
        get_app().exit(result=entries.current_value)

    keys = KeyBindings()

    @keys.add("enter", filter=has_focus(entries), eager=True)
    def _(event: KeyPressEvent) -> None:
        accept()

    def list_style() -> str:
        return "class:focused-list" if get_app().layout.has_focus(entries) else ""

    help_text = "Arrow keys choose, Enter goes on, Tab reaches the buttons."
    dialog = Dialog(
        title=TITLE,
        body=HSplit(
            [
                Label(f"{text}\n\n{help_text}", dont_extend_height=True),
                HSplit([entries], style=list_style),
            ],
            padding=1,
        ),
        buttons=[
            Button("Next", accept),
            Button("Cancel", lambda: get_app().exit(result=None)),
        ],
        with_background=True,
    )
    screen = Application[str | None](
        layout=Layout(dialog),
        key_bindings=keys,
        style=STYLE,
        mouse_support=True,
        full_screen=True,
    )
    answer = _show(screen)
    if answer is None:
        raise Cancelled
    return answer


def _progress(message: str) -> None:
    """Say what takes time while no screen is shown."""
    print(f"{message}...", flush=True)


def _signed_in_subscriptions() -> list[tuple[str, str]]:
    """Return the usable subscriptions, offering to sign in if necessary."""
    _progress("Checking the Azure sign-in")
    try:
        return foundry_account.list_subscriptions()
    except login.SignInRequired:
        pass

    method = _choose(
        "How do you want to sign in to Azure?", SIGN_IN_METHODS, "device-code"
    )
    login.login(login.LoginOptions(method, login.DEFAULT_TENANT))
    azure.forget_sign_in()

    _progress("Reading the subscriptions")
    return foundry_account.list_subscriptions()


def _account(chosen: AccountSelection, subscriptions: list[tuple[str, str]]) -> Target:
    """Return the account from the flags, or let the user pick one."""
    if None not in (chosen.name, chosen.resource_group) and chosen.subscription:
        return foundry_account.resolve_target(chosen)

    if chosen.subscription:
        subscription = foundry_account.subscription_id(chosen.subscription)
    elif not subscriptions:
        raise FoundryError(
            "This sign-in has no enabled subscription. Sign in with another account, "
            "or name its organization: 'mintweir login --tenant TENANT_ID'."
        )
    elif len(subscriptions) == 1:
        subscription = subscriptions[0][0]
    else:
        options = [(value, f"{name}  ({value})") for value, name in subscriptions]
        subscription = _choose(
            "Which subscription holds the Foundry account?", options, options[0][0]
        )

    _progress("Reading the Foundry accounts")
    accounts = {
        str(account): account
        for account in foundry_account.list_accounts(subscription)
        if chosen.name in (None, account.name)
        and (chosen.resource_group or account.resource_group).casefold()
        == account.resource_group.casefold()
    }
    if not accounts:
        raise FoundryError(
            "No matching Foundry account in this subscription. "
            "Create one with 'mintweir deploy', then run setup again."
        )
    if len(accounts) == 1:
        return next(iter(accounts.values()))

    options = [
        (key, f"{account.name}  (resource group {account.resource_group})")
        for key, account in accounts.items()
    ]
    return accounts[_choose("Which Foundry account?", options, options[0][0])]


class _PortValidator(Validator):
    @override
    def validate(self, document: Document) -> None:
        try:
            check_port(port_value(document.text.strip()))
        except (ValueError, FoundryError) as error:
            raise ValidationError(message=str(error)) from None


def _port() -> int:
    try:
        default = settings.saved_port()
        if not settings.has_port():
            default = _free_port(default)
    except ValueError:
        default = settings.DEFAULT_PORT

    screen = input_dialog(
        title=TITLE,
        text="Which port should the proxy listen on? Only this machine can reach it.",
        default=str(default),
        validator=_PortValidator(),
        ok_text="Next",
        style=STYLE,
    )
    answer = _show(screen)
    if answer is None:
        raise Cancelled
    return port_value(answer.strip())


def _free_port(first: int) -> int:
    """Return the first free port from here on: others may have a proxy, too."""
    for port in range(first, first + 20):
        try:
            return launch_port(port)
        except ValueError:
            continue
    return first


def _firewall(options: SetupOptions, target: Target) -> bool:
    """Decide whether to admit this machine, asking only if it is not yet."""
    if options.firewall == "keep":
        return False
    if options.firewall == "update" or options.old_ip is not None:
        return True

    _progress("Checking the account's firewall")
    try:
        address = azure.egress_ip()
    except FoundryError:
        print("Could not find this machine's public address; skipping the firewall.")
        return False
    if foundry_firewall.is_allowed(target, address):
        return False

    screen = yes_no_dialog(
        title=TITLE,
        text=(
            f"The account's firewall does not admit this machine ({address}).\n"
            "Add its address? The rules of other machines stay as they are."
        ),
        style=STYLE,
    )
    return _show(screen)


def _confirm(plan: Plan) -> None:
    firewall = "add this machine's address" if plan.update_firewall else "no change"
    screen = yes_no_dialog(
        title=TITLE,
        text=(
            f"Account:         {plan.target.name}\n"
            f"Resource group:  {plan.target.resource_group}\n"
            f"Subscription:    {plan.target.subscription}\n"
            f"Port:            {plan.port}\n"
            f"Azure firewall:  {firewall}\n\n"
            "This saves the account's key on this machine. Continue?"
        ),
        yes_text="Set up",
        no_text="Cancel",
        style=STYLE,
    )
    if not _show(screen):
        raise Cancelled
