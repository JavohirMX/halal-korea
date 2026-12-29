"""Tests for database/media backups, housekeeping cleanup, and deploy crontab."""

import gzip
import io
import os
import re
import tarfile
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from django.conf import settings
from django.contrib.gis.geos import Point
from django.core.management import call_command, get_commands
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from places.models import HalalPlace, SearchQuery
from prayer_times.models import PrayerTimeCache
from utils.backup_utils import cleanup_old_backups
from utils.models import AdminNotification, SecurityEvent, SystemMetric


class BackupDatabaseTests(SimpleTestCase):
    """Tests for utils.management.commands.backup_database."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmp_dir.name)
        self.addCleanup(self.tmp_dir.cleanup)

    def _make_fake_popen(self, payload: bytes, returncode: int = 0, stderr_bytes: bytes = b''):
        def fake_popen(cmd, stdout=None, stderr=None, env=None):
            if stderr is not None and stderr_bytes:
                stderr.write(stderr_bytes)
                stderr.flush()
            proc = MagicMock()
            proc.stdout = io.BytesIO(payload)
            proc.wait.return_value = returncode
            proc.poll.return_value = returncode
            return proc

        return fake_popen

    def test_create_backup_streams_valid_gzip(self):
        sql_payload = (b'--\n-- PostgreSQL database dump\nCREATE TABLE t (id int);\n') * 50
        with override_settings(BASE_DIR=self.base_dir):
            from utils.management.commands.backup_database import Command

            cmd = Command()
            backup_path = cmd.backup_dir / 'backup_test.sql.gz'
            with patch(
                'utils.management.commands.backup_database.subprocess.Popen',
                side_effect=self._make_fake_popen(sql_payload, returncode=0),
            ):
                cmd._create_backup(backup_path)

            raw_bytes = backup_path.read_bytes()
            self.assertEqual(raw_bytes[:2], b'\x1f\x8b')
            self.assertFalse(raw_bytes.startswith(b'--'))
            self.assertEqual(gzip.decompress(raw_bytes), sql_payload)

    def test_create_backup_nonzero_exit_deletes_partial_and_raises_stderr(self):
        large_stderr = b'pg_dump: error: connection refused\n' * 500
        with override_settings(BASE_DIR=self.base_dir):
            from utils.management.commands.backup_database import Command

            cmd = Command()
            backup_path = cmd.backup_dir / 'backup_fail.sql.gz'
            with patch(
                'utils.management.commands.backup_database.subprocess.Popen',
                side_effect=self._make_fake_popen(b'-- partial', returncode=2, stderr_bytes=large_stderr),
            ):
                with self.assertRaises(CommandError) as ctx:
                    cmd._create_backup(backup_path)

            self.assertIn('pg_dump failed', str(ctx.exception))
            self.assertIn('connection refused', str(ctx.exception))
            self.assertFalse(backup_path.exists())

    def test_local_only_skips_telegram_and_credentials(self):
        sql_payload = b'-- SQL\nSELECT 1;\n' * 20
        with (
            override_settings(BASE_DIR=self.base_dir),
            patch(
                'utils.management.commands.backup_database.config',
                side_effect=lambda key, default=None, cast=None: (
                    True if key == 'BACKUP_ENABLED' else None
                ),
            ),
            patch(
                'utils.management.commands.backup_database.subprocess.Popen',
                side_effect=self._make_fake_popen(sql_payload, returncode=0),
            ),
            patch('utils.backup_utils.requests.post') as mock_post,
        ):
            out = io.StringIO()
            call_command('backup_database', '--local-only', '--force', stdout=out)

        mock_post.assert_not_called()
        backups = list((self.base_dir / 'backups').glob('backup_*.sql.gz'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(gzip.decompress(backups[0].read_bytes()), sql_payload)

    def test_failed_telegram_upload_deletes_backup_file(self):
        sql_payload = b'-- SQL\nSELECT 1;\n' * 20

        def fake_config(key, default=None, cast=None):
            if key == 'BACKUP_ENABLED':
                return True
            if key in ('TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHANNEL_ID'):
                return 'dummy'
            return default

        with (
            override_settings(BASE_DIR=self.base_dir),
            patch('utils.management.commands.backup_database.config', side_effect=fake_config),
            patch(
                'utils.management.commands.backup_database.subprocess.Popen',
                side_effect=self._make_fake_popen(sql_payload, returncode=0),
            ),
            patch(
                'utils.backup_utils.requests.post',
                side_effect=requests.exceptions.ConnectionError('network down'),
            ),
        ):
            with self.assertRaises(CommandError):
                call_command('backup_database', '--force', stdout=io.StringIO())

        backups = list((self.base_dir / 'backups').glob('backup_*.sql.gz'))
        self.assertEqual(backups, [])

    def test_cleanup_old_backups_keeps_three_newest(self):
        backup_dir = self.base_dir / 'backups'
        backup_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        paths = []
        for idx in range(5):
            p = backup_dir / f'backup_2026010{idx}_000000.sql.gz'
            p.write_bytes(b'data')
            os.utime(p, (now + idx, now + idx))
            paths.append(p)

        removed = cleanup_old_backups(backup_dir, 'backup_*.sql.gz', keep=3)
        self.assertEqual(len(removed), 2)
        remaining = sorted(p.name for p in backup_dir.glob('backup_*.sql.gz'))
        self.assertEqual(
            remaining,
            [
                'backup_20260102_000000.sql.gz',
                'backup_20260103_000000.sql.gz',
                'backup_20260104_000000.sql.gz',
            ],
        )


class BackupMediaTests(SimpleTestCase):
    """Tests for utils.management.commands.backup_media."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.tmp_dir.name)
        self.media_root = self.base_dir / 'media'
        (self.media_root / 'places' / 'photos').mkdir(parents=True)
        (self.media_root / 'blog').mkdir(parents=True)
        (self.media_root / 'watermark_test').mkdir(parents=True)

        (self.media_root / 'places' / 'photos' / 'shop.jpg').write_bytes(b'jpg-bytes')
        (self.media_root / 'blog' / 'cover.png').write_bytes(b'png-bytes')
        (self.media_root / 'watermark_test' / 'sample.png').write_bytes(b'ignore-me')
        (self.media_root / '.DS_Store').write_bytes(b'mac-junk')
        self.addCleanup(self.tmp_dir.cleanup)

    def test_media_backup_archives_and_excludes_test_files(self):
        with override_settings(BASE_DIR=self.base_dir, MEDIA_ROOT=self.media_root):
            call_command('backup_media', '--local-only', stdout=io.StringIO())

        archives = list((self.base_dir / 'backups').glob('media_backup_*.tar.gz'))
        self.assertEqual(len(archives), 1)
        with tarfile.open(archives[0], 'r:gz') as tar:
            names = sorted(tar.getnames())

        self.assertEqual(names, ['blog/cover.png', 'places/photos/shop.jpg'])

    def test_media_backup_manifest_skips_unchanged_and_tracks_updates(self):
        timestamps = iter([
            datetime(2026, 1, 1, 2, 30, 0),
            datetime(2026, 1, 1, 2, 30, 1),
            datetime(2026, 1, 1, 2, 30, 2),
        ])
        with (
            override_settings(BASE_DIR=self.base_dir, MEDIA_ROOT=self.media_root),
            patch('utils.management.commands.backup_media.datetime') as mock_dt,
        ):
            mock_dt.now.side_effect = lambda: next(timestamps)
            call_command('backup_media', '--local-only', stdout=io.StringIO())
            out = io.StringIO()
            call_command('backup_media', '--local-only', stdout=out)
            self.assertIn('skipped', out.getvalue().lower())

            archives_before = list((self.base_dir / 'backups').glob('media_backup_*.tar.gz'))
            self.assertEqual(len(archives_before), 1)

            (self.media_root / 'places' / 'photos' / 'new.jpg').write_bytes(b'new-photo')
            call_command('backup_media', '--local-only', stdout=io.StringIO())

            archives_after = list((self.base_dir / 'backups').glob('media_backup_*.tar.gz'))
            self.assertEqual(len(archives_after), 2)

            call_command('backup_media', '--local-only', '--force', stdout=io.StringIO())
            archives_forced = list((self.base_dir / 'backups').glob('media_backup_*.tar.gz'))
            self.assertEqual(len(archives_forced), 3)

    def test_media_backup_failed_telegram_does_not_update_manifest(self):
        def fake_config(key, default=None, cast=None):
            if key == 'BACKUP_ENABLED':
                return True
            if key in ('TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHANNEL_ID'):
                return 'dummy'
            return default

        with (
            override_settings(BASE_DIR=self.base_dir, MEDIA_ROOT=self.media_root),
            patch('utils.management.commands.backup_media.config', side_effect=fake_config),
            patch(
                'utils.backup_utils.requests.post',
                side_effect=requests.exceptions.ConnectionError('timeout'),
            ),
        ):
            with self.assertRaises(CommandError):
                call_command('backup_media', stdout=io.StringIO())

        backup_dir = self.base_dir / 'backups'
        self.assertEqual(list(backup_dir.glob('media_backup_*.tar.gz')), [])
        self.assertFalse((backup_dir / '.media_manifest.sha256').exists())


class CleanupOldDataTests(TestCase):
    """Tests for utils.management.commands.cleanup_old_data."""

    def setUp(self):
        now = timezone.now()
        old_3d = now - timedelta(days=3)
        old_40d = now - timedelta(days=40)
        old_100d = now - timedelta(days=100)

        self.expired_prayer = PrayerTimeCache.objects.create(
            city='Seoul', country='KR', date=now.date(), prayer_times={'Fajr': '05:00'}
        )
        PrayerTimeCache.objects.filter(pk=self.expired_prayer.pk).update(last_updated=old_3d)
        self.fresh_prayer = PrayerTimeCache.objects.create(
            city='Busan', country='KR', date=now.date(), prayer_times={'Fajr': '05:05'}
        )

        self.old_metric = SystemMetric.objects.create(
            timestamp=now, metric_type='request_count', metric_name='total', value=10
        )
        SystemMetric.objects.filter(pk=self.old_metric.pk).update(timestamp=old_100d)
        self.recent_metric = SystemMetric.objects.create(
            timestamp=now, metric_type='request_count', metric_name='total', value=20
        )

        self.old_resolved_sec = SecurityEvent.objects.create(
            event_type='failed_login', severity='low', ip_hash='abc', resolved=True
        )
        SecurityEvent.objects.filter(pk=self.old_resolved_sec.pk).update(timestamp=old_100d)
        self.old_unresolved_sec = SecurityEvent.objects.create(
            event_type='csrf_failure', severity='high', ip_hash='def', resolved=False
        )
        SecurityEvent.objects.filter(pk=self.old_unresolved_sec.pk).update(timestamp=old_100d)

        self.old_dismissed_notif = AdminNotification.objects.create(
            title='Old dismissed', message='msg', dismissed=True
        )
        AdminNotification.objects.filter(pk=self.old_dismissed_notif.pk).update(timestamp=old_40d)
        self.old_read_notif = AdminNotification.objects.create(
            title='Old read', message='msg', read=True
        )
        AdminNotification.objects.filter(pk=self.old_read_notif.pk).update(timestamp=old_40d)
        self.old_unread_notif = AdminNotification.objects.create(
            title='Old unread', message='msg', read=False, dismissed=False
        )
        AdminNotification.objects.filter(pk=self.old_unread_notif.pk).update(timestamp=old_40d)

        place = HalalPlace.objects.create(
            name='Test Place',
            description='Desc',
            category='restaurant',
            location=Point(126.978, 37.5665),
            address='Seoul',
            status='approved',
        )
        self.old_query = SearchQuery.objects.create(query='kebab', clicked_place=place)
        SearchQuery.objects.filter(pk=self.old_query.pk).update(created_at=old_100d)
        self.recent_query = SearchQuery.objects.create(query='biryani', clicked_place=place)

    def test_dry_run_does_not_delete_records(self):
        out = io.StringIO()
        call_command('cleanup_old_data', '--dry-run', stdout=out)

        self.assertIn('[DRY RUN]', out.getvalue())
        self.assertEqual(PrayerTimeCache.objects.count(), 2)
        self.assertEqual(SystemMetric.objects.count(), 2)
        self.assertEqual(SecurityEvent.objects.count(), 2)
        self.assertEqual(AdminNotification.objects.count(), 3)
        self.assertEqual(SearchQuery.objects.count(), 2)

    def test_cleanup_deletes_only_expired_and_safe_records(self):
        call_command('cleanup_old_data', stdout=io.StringIO())

        self.assertEqual(list(PrayerTimeCache.objects.values_list('pk', flat=True)), [self.fresh_prayer.pk])
        self.assertEqual(list(SystemMetric.objects.values_list('pk', flat=True)), [self.recent_metric.pk])
        self.assertEqual(
            list(SecurityEvent.objects.values_list('pk', flat=True)), [self.old_unresolved_sec.pk]
        )
        self.assertEqual(
            list(AdminNotification.objects.values_list('pk', flat=True)), [self.old_unread_notif.pk]
        )
        self.assertEqual(list(SearchQuery.objects.values_list('pk', flat=True)), [self.recent_query.pk])


class CrontabValidationTests(SimpleTestCase):
    """Validate deploy/crontab references real Django management commands."""

    def test_deploy_crontab_commands_are_valid(self):
        crontab_path = Path(settings.BASE_DIR) / 'deploy' / 'crontab'
        self.assertTrue(crontab_path.exists(), 'deploy/crontab must exist')

        available_commands = get_commands()
        scheduled_commands = set()
        cron_line_re = re.compile(r'^(\S+\s+){5}python\s+manage\.py\s+([a-zA-Z0-9_]+)\b')

        for raw_line in crontab_path.read_text(encoding='utf-8').splitlines():
            line = raw_line.strip()
            if not line or line.startswith('#') or line.startswith('CRON_TZ='):
                continue
            match = cron_line_re.match(line)
            self.assertIsNotNone(match, f'Invalid cron command line: {line}')
            cmd_name = match.group(2)
            self.assertIn(cmd_name, available_commands, f'Unknown Django command: {cmd_name}')
            scheduled_commands.add(cmd_name)

        expected = {
            'check_alerts',
            'aggregate_metrics',
            'check_monitoring_health',
            'send_daily_digest',
            'backup_database',
            'backup_media',
            'clearsessions',
            'cleanup_old_data',
        }
        self.assertTrue(expected.issubset(scheduled_commands))
