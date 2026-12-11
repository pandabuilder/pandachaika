from django.core.management.base import BaseCommand, CommandParser

from viewer.models import ArchiveManageEntry
from viewer.services.archive_marks import ArchiveMarkService


class Command(BaseCommand):
    help = (
        "Render the archive mark comments again and store the HTML: the marks rendered by an older version of the "
        "renderer (shown meanwhile by rendering them on each view), or all of them with --all."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--all", action="store_true", help="Render every mark, not only the outdated ones.")
        parser.add_argument("--batch-size", type=int, default=500)

    def handle(self, *args: object, **options: object) -> None:
        marks = ArchiveManageEntry.objects.order_by("pk")
        if not options["all"]:
            marks = marks.exclude(render_version=ArchiveMarkService.render_version())
        count = ArchiveMarkService.rebuild(marks.iterator(chunk_size=2000), batch_size=int(str(options["batch_size"])))
        self.stdout.write("Rendered {} marks.".format(count))
