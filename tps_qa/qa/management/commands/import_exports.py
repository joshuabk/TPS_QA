from django.core.management.base import BaseCommand

from qa.services import compare, pairing
from qa.services.importer import import_folder


class Command(BaseCommand):
    help = "Import every export (.json) in a folder, pair old with new, and run the comparisons."

    def add_arguments(self, parser):
        parser.add_argument("folder")

    def handle(self, folder, **opts):
        run = import_folder(folder)
        new_pairs = pairing.create_automatic_pairs()
        compare.run_pairs(new_pairs)
        run.pairs_created = len(new_pairs)
        run.save(update_fields=["pairs_created"])
        self.stdout.write(f"{run.json_found} JSON found, {run.imported} imported, {run.already_known} already known, "
                          f"{len(new_pairs)} new pair(s) compared.")
        for p in run.problems:
            self.stdout.write(self.style.WARNING(f"  {p['file']}: {p['problem']}"))
