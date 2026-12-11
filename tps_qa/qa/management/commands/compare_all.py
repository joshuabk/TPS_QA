from django.core.management.base import BaseCommand

from qa.models import Pair
from qa.services import compare


class Command(BaseCommand):
    help = "Compare every pair again with the current settings."

    def handle(self, **opts):
        pairs = list(Pair.objects.all())
        compare.run_pairs(pairs)
        self.stdout.write(f"{len(pairs)} pair(s) compared.")
