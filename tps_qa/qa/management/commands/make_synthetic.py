from django.core.management.base import BaseCommand

from qa.services.synthetic import generate


class Command(BaseCommand):
    help = "Write synthetic exports (no patient data) in the script's format, for trying the app out."

    def add_arguments(self, parser):
        parser.add_argument("folder")
        parser.add_argument("--spacing", type=float, default=10.0, help="dose grid spacing in mm (default 10)")

    def handle(self, folder, spacing, **opts):
        generate(folder, spacing=spacing)
        self.stdout.write(f"Synthetic exports written to {folder}")
