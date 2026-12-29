"""
Management command to import HalalPlace records (including business_hours) from JSON or CSV.

Usage:
    python manage.py import_places local_data/jilhal_bros.json --dry-run
    python manage.py import_places local_data/jilhal_bros.json
"""

from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from places.import_utils import PlaceImporter


class Command(BaseCommand):
    help = "Import HalalPlace records (and optional business_hours) from a JSON or CSV file."

    def add_arguments(self, parser):
        parser.add_argument(
            "file_path",
            type=str,
            help="Path to the JSON, GeoJSON, or CSV file to import.",
        )
        parser.add_argument(
            "--format",
            choices=["auto", "json", "csv"],
            default="auto",
            help="Input file format (default: auto-detect from extension).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Validate and preview changes without writing to the database.",
        )
        parser.add_argument(
            "--no-update",
            action="store_true",
            help="Skip existing places instead of updating them.",
        )
        parser.add_argument(
            "--user",
            type=str,
            default=None,
            help="Optional username to record as submitted_by on created/updated places.",
        )

    def handle(self, *args, **options):
        path = Path(options["file_path"])
        if not path.is_file():
            raise CommandError(f"File not found: {path}")

        file_format = options["format"]
        if file_format == "auto":
            suffix = path.suffix.lower()
            if suffix in (".json", ".geojson"):
                file_format = "json"
            elif suffix == ".csv":
                file_format = "csv"
            else:
                raise CommandError(
                    f"Cannot auto-detect format from extension '{path.suffix}'. Pass --format json or --format csv."
                )

        user = None
        if options["user"]:
            User = get_user_model()
            try:
                user = User.objects.get(username=options["user"])
            except User.DoesNotExist as exc:
                raise CommandError(f"User not found: {options['user']}") from exc

        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise CommandError(f"File must be UTF-8 encoded: {path}") from exc

        importer = PlaceImporter(
            user=user,
            dry_run=options["dry_run"],
            update_existing=not options["no_update"],
        )

        if file_format == "json":
            result = importer.import_json(content)
        else:
            result = importer.import_csv(content)

        mode_label = "[DRY RUN] " if options["dry_run"] else ""
        self.stdout.write(
            f"{mode_label}Total: {result.total_rows} | "
            f"Created: {result.created_count} | "
            f"Updated: {result.updated_count} | "
            f"Skipped: {result.skipped_count} | "
            f"Errors: {result.error_count}"
        )

        for detail in result.row_details:
            self.stdout.write(
                f"  Row {detail['row']} ({detail['name']}): "
                f"{detail['action']} [{detail['status']}] - {detail['details']}"
            )

        if result.error_count > 0:
            for err in result.errors:
                self.stderr.write(
                    self.style.ERROR(
                        f"  Error row {err['row']} ({err['field']}): {err['message']}"
                    )
                )
            raise CommandError(f"Import finished with {result.error_count} error(s).")

        self.stdout.write(self.style.SUCCESS(f"{mode_label}Import completed successfully."))
