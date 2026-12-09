"""Management command to prune expired caches and aged operational records."""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from places.models import SearchQuery
from prayer_times.models import PrayerTimeCache
from utils.models import AdminNotification, SecurityEvent, SystemMetric

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Clean up expired prayer caches and old operational/analytics records'

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Show how many records would be deleted without deleting them',
        )

    def handle(self, *args, **options):
        dry_run = options['dry_run']
        now = timezone.now()

        targets = [
            (
                'PrayerTimeCache',
                PrayerTimeCache.objects,
                'last_updated',
                getattr(settings, 'PRAYER_CACHE_RETENTION_DAYS', 2),
                Q(),
            ),
            (
                'SystemMetric',
                SystemMetric.objects,
                'timestamp',
                getattr(settings, 'SYSTEM_METRIC_RETENTION_DAYS', 90),
                Q(),
            ),
            (
                'SecurityEvent (resolved)',
                SecurityEvent.objects,
                'timestamp',
                getattr(settings, 'SECURITY_EVENT_RETENTION_DAYS', 90),
                Q(resolved=True),
            ),
            (
                'AdminNotification (read/dismissed)',
                AdminNotification.objects,
                'timestamp',
                getattr(settings, 'ADMIN_NOTIFICATION_RETENTION_DAYS', 30),
                Q(dismissed=True) | Q(read=True),
            ),
            (
                'SearchQuery',
                SearchQuery.objects,
                'created_at',
                getattr(settings, 'SEARCH_QUERY_RETENTION_DAYS', 90),
                Q(),
            ),
        ]

        total_affected = 0
        prefix = '[DRY RUN] Would delete' if dry_run else 'Deleted'

        for label, manager, date_field, retention_days, extra_filter in targets:
            retention_days = max(int(retention_days), 1)
            cutoff = now - timedelta(days=retention_days)
            queryset = manager.filter(extra_filter, **{f'{date_field}__lt': cutoff})

            if dry_run:
                count = queryset.count()
            else:
                count, _ = queryset.delete()

            total_affected += count
            msg = f'{prefix} {count} {label} record(s) older than {retention_days} day(s)'
            self.stdout.write(f'  • {msg}')
            if not dry_run and count > 0:
                logger.info(msg)

        summary = f'Cleanup complete ({prefix.lower()} {total_affected} total record(s))'
        self.stdout.write(self.style.SUCCESS(summary))
