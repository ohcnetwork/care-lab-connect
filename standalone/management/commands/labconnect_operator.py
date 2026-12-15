"""Provision local operator credentials and explicit roles without credentials in argv."""

import getpass
import sys

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password
from django.contrib.auth.models import Group
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from standalone.operators import ROLES, role_names


class Command(BaseCommand):
    help = "Create a local Lab Connect operator, replace scoped roles, change password or disable access."

    def add_arguments(self, parser):
        parser.add_argument("username")
        parser.add_argument(
            "--roles",
            nargs="+",
            choices=ROLES,
            help="Replace this installation's grants.",
        )
        parser.add_argument(
            "--installer",
            action="store_true",
            help="Field-team account: opens the setup page and has every role. Works before setup.",
        )
        parser.add_argument(
            "--password-stdin",
            action="store_true",
            help="Read one password line from standard input.",
        )
        state = parser.add_mutually_exclusive_group()
        state.add_argument("--disabled", action="store_true")
        state.add_argument("--enabled", action="store_true")

    @transaction.atomic
    def handle(self, *_args, **options):
        model = get_user_model()
        username = model.normalize_username(options["username"])
        try:
            model._meta.get_field(model.USERNAME_FIELD).clean(username, None)
        except ValidationError as exc:
            raise CommandError("Invalid operator username.") from exc
        user = model.objects.select_for_update().filter(username=username).first()
        if user is None:
            if not (options["roles"] or options["installer"]) or options["disabled"]:
                raise CommandError(
                    "Supply --installer or at least one role when creating an operator."
                )
            user = model(username=username)
        elif not any(
            options[key]
            for key in ("roles", "installer", "disabled", "enabled", "password_stdin")
        ):
            raise CommandError(
                "Supply --roles, --installer, --password-stdin, --enabled or --disabled."
            )
        if options["password_stdin"] or user.pk is None:
            if options["password_stdin"]:
                password = sys.stdin.readline().rstrip("\r\n")
            elif sys.stdin.isatty():
                password = getpass.getpass("New operator password: ")
                if password != getpass.getpass("Confirm operator password: "):
                    raise CommandError("Passwords differ.")
            else:
                raise CommandError(
                    "Use --password-stdin for noninteractive provisioning."
                )
            if not password:
                raise CommandError("A password is required.")
            # Preserve the password hash that existing Django sessions depend on.
            if user.pk is None or not check_password(password, user.password):
                try:
                    validate_password(password, user=user)
                except ValidationError as exc:
                    raise CommandError(" ".join(exc.messages)) from exc
                user.set_password(password)
        if options["disabled"]:
            user.is_active = False
            # Rotate the stored hash so re-enabling the account cannot revive a previous session.
            user.set_unusable_password()
        if options["enabled"]:
            if not user.has_usable_password():
                raise CommandError(
                    "Re-enable the account with a fresh password via --password-stdin."
                )
            user.is_active = True
        if options["installer"]:
            user.is_staff = True
        user.save()
        if options["roles"]:
            names = role_names()
            selected = {names[role] for role in options["roles"]}
            user.groups.remove(
                *user.groups.filter(name__in=set(names.values()) - selected)
            )
            for name in sorted(selected):
                group, _ = Group.objects.get_or_create(name=name)
                user.groups.add(group)
        self.stdout.write(f"Updated local operator {user.get_username()}.")
