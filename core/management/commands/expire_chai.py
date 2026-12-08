from django.core.management.base import BaseCommand

from core.chai import expire_due_requests


class Command(BaseCommand):
    help = "Expire Chai Invite requests and process missed meet-ups."

    def handle(self, *args, **options):
        expired = expire_due_requests()
        self.stdout.write(f"{expired} Chai Invite request(s) expired")