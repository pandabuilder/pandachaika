import time

from django.core.management.base import BaseCommand
from django.conf import settings

from core.base.providers import ProviderSpec
from viewer.models import Provider

crawler_settings = settings.CRAWLER_SETTINGS


class Command(BaseCommand):
    help = "Provider register management."

    def add_arguments(self, parser):
        parser.add_argument(
            "-sr",
            "--scan-register",
            required=False,
            action="store_true",
            default=False,
            help=("Scan and register all new providers to the database. " "Already registered ones will be skipped."),
        )
        parser.add_argument(
            "-sc",
            "--scan",
            required=False,
            action="store_true",
            default=False,
            help=("Scan and show providers found on disk."),
        )
        parser.add_argument(
            "-r",
            "--register",
            required=False,
            action="store",
            nargs="+",
            type=str,
            help=(
                "Register all new providers that match the list to the database. "
                "Already registered ones will be skipped."
            ),
        )
        parser.add_argument(
            "-d",
            "--delete",
            required=False,
            action="store",
            nargs="+",
            type=str,
            help="Delete providers that match the list from the database.",
        )
        parser.add_argument(
            "-s",
            "--show",
            required=False,
            action="store_true",
            default=False,
            help="Display current registered providers in the database.",
        )

    def handle(self, *args, **options):
        start = time.perf_counter()
        if options["scan_register"]:
            for spec in crawler_settings.provider_context.get_specs():
                self.register_provider_from_spec(spec)
        if options["scan"]:
            for spec in crawler_settings.provider_context.get_specs():
                self.stdout.write(
                    "Provider: {}, name: {}, home page: {}, description: {}, information: {}".format(
                        spec.slug,
                        spec.name,
                        spec.home_page,
                        spec.description,
                        spec.information,
                    )
                )
        if options["register"]:
            for provider_to_register in options["register"]:
                found_spec = crawler_settings.provider_context.get_spec(provider_to_register)
                if found_spec is not None:
                    self.register_provider_from_spec(found_spec)
        if options["delete"]:
            providers = Provider.objects.filter(name__in=options["delete"])
            self.stdout.write("Deleting {} providers.".format(providers.count()))
            providers.delete()
        if options["show"]:
            for provider in Provider.objects.all():
                self.stdout.write(
                    "Provider: {}, slug: {}, home page: {}, description: {}, information: {}".format(
                        provider.name,
                        provider.slug,
                        provider.home_page,
                        provider.description,
                        provider.information,
                    )
                )

        end = time.perf_counter()

        self.stdout.write(
            self.style.SUCCESS(
                "Time taken (seconds, minutes): {0:.2f}, {1:.2f}".format(end - start, (end - start) / 60)
            )
        )

    def register_provider_from_spec(self, spec: ProviderSpec) -> None:
        provider_instance = Provider.objects.filter(slug=spec.slug).first()
        if not provider_instance:
            self.stdout.write("Registering new provider: {}".format(spec.slug))
            Provider.objects.create(
                slug=spec.slug,
                name=spec.display_name,
                home_page=spec.home_page,
                description=spec.description,
                information=spec.information,
            )
