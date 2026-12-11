from __future__ import annotations

import argparse
import time
from datetime import timedelta
from typing import Any

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.utils import timezone as django_tz

from viewer.models import UserLongLivedToken


class Command(BaseCommand):
    help = "Manage users and long-lived API tokens."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "-un", "--user-name", required=False, action="store", type=str, help="User name to process."
        )
        parser.add_argument("-ui", "--user-id", required=False, action="store", type=int, help="User ID to process.")
        parser.add_argument(
            "-ct",
            "--create-token",
            required=False,
            action="store",
            type=str,
            help="Create a token with the given name.",
        )
        parser.add_argument(
            "-dt", "--delete-token", required=False, action="store", type=str, help="Delete a token, by its name."
        )
        parser.add_argument(
            "--token-expiry-days",
            required=False,
            action="store",
            type=int,
            default=3650,
            help="Days until the token created with --create-token expires. 0 creates a token that never expires.",
        )
        parser.add_argument(
            "--token-scopes",
            required=False,
            action="store",
            type=str,
            default=",".join(UserLongLivedToken.ALL_SCOPES),
            help="Comma separated scopes for the token created with --create-token (default: all). "
            "Available: {}.".format(", ".join(UserLongLivedToken.ALL_SCOPES)),
        )

    def handle(self, *args: Any, **options: Any) -> None:
        start = time.perf_counter()
        user: User | None = None
        if options["user_name"]:
            user = User.objects.filter(username=options["user_name"]).first()
        elif options["user_id"]:
            user = User.objects.filter(pk=options["user_id"]).first()

        if not user:
            self.stdout.write(self.style.ERROR("Invalid user."))
            return

        if options["create_token"]:
            token_name: str = options["create_token"]
            if user.long_lived_tokens.filter(name=token_name).exists():
                self.stdout.write(
                    self.style.ERROR(
                        "For user: {}, token with name: {} already exists.".format(user.username, token_name)
                    )
                )
                return

            scopes = [scope.strip() for scope in options["token_scopes"].split(",") if scope.strip()]
            invalid_scopes = [scope for scope in scopes if scope not in UserLongLivedToken.ALL_SCOPES]
            if invalid_scopes or not scopes:
                self.stdout.write(
                    self.style.ERROR(
                        "Invalid scopes: {}. Available: {}.".format(
                            ", ".join(invalid_scopes) or "none given", ", ".join(UserLongLivedToken.ALL_SCOPES)
                        )
                    )
                )
                return
            if options["token_expiry_days"] < 0:
                self.stdout.write(self.style.ERROR("--token-expiry-days cannot be negative."))
                return

            expire_date = (
                django_tz.now() + timedelta(days=options["token_expiry_days"])
                if options["token_expiry_days"]
                else None
            )
            token, secret_key = UserLongLivedToken.create_for_user(
                user, token_name, expire_date=expire_date, scopes=scopes
            )

            self.stdout.write(
                self.style.SUCCESS(
                    "Successfully created token named: {} for user: {}. Do not lose this key, it will be only shown here: {}".format(
                        token.name, user.username, secret_key
                    )
                )
            )

        elif options["delete_token"]:
            token_name = options["delete_token"]
            tokens = user.long_lived_tokens.filter(name=token_name)
            if not tokens.exists():
                self.stdout.write(
                    self.style.ERROR(
                        "For user: {}, token with name: {} doesn't exist.".format(user.username, token_name)
                    )
                )
                return
            tokens.delete()

        end = time.perf_counter()
        self.stdout.write(
            self.style.SUCCESS(
                "Time taken (seconds, minutes): {0:.2f}, {1:.2f}".format(end - start, (end - start) / 60)
            )
        )
