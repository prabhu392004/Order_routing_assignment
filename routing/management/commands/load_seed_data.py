"""Management command to load drivers and trucks from CSV files."""

from django.core.management.base import BaseCommand

from routing.data_loader import load_fleet_from_csv


class Command(BaseCommand):
    help = "Load drivers.csv and trucks.csv into the database."

    def add_arguments(self, parser):
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Clear existing assignments, drivers, and trucks before loading.",
        )

    def handle(self, *args, **options):
        report = load_fleet_from_csv(reset=options["reset"])
        self.stdout.write(
            self.style.SUCCESS(
                f"Loaded {report.drivers_loaded} drivers and {report.trucks_loaded} trucks."
            )
        )
        if report.rejected_drivers or report.rejected_trucks:
            self.stdout.write(
                self.style.WARNING(
                    f"Rejected {len(report.rejected_drivers)} drivers, "
                    f"{len(report.rejected_trucks)} trucks."
                )
            )
