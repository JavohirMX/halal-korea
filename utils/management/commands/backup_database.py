import gzip
import os
import shutil
import subprocess
import tempfile
from datetime import datetime

from decouple import config
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from utils.backup_utils import (
    cleanup_old_backups,
    get_backup_dir,
    get_file_size_mb,
    send_backup_error_notification,
    send_backup_to_telegram,
)


class Command(BaseCommand):
    help = 'Creates database backup and sends to Telegram if changes detected'

    def __init__(self):
        super().__init__()
        self.backup_dir = get_backup_dir()

        # Telegram configuration
        self.bot_token = config('TELEGRAM_BOT_TOKEN', default=None)
        self.channel_id = config('TELEGRAM_CHANNEL_ID', default=None)
        self.backup_enabled = config('BACKUP_ENABLED', default=True, cast=bool)

        # Local Telegram Bot API URL (removes 50MB limit)
        self.telegram_api_base_url = getattr(
            settings, 'TELEGRAM_API_BASE_URL', 'http://telegram-bot-api:8081'
        )

        # Database configuration
        self.db_config = settings.DATABASES['default']

    def add_arguments(self, parser):
        parser.add_argument(
            '--force',
            action='store_true',
            help='Force backup even if no changes detected',
        )
        parser.add_argument(
            '--local-only',
            action='store_true',
            help='Create local backup without sending to Telegram',
        )

    def handle(self, *args, **options):
        if not self.backup_enabled:
            self.stdout.write(self.style.WARNING('Database backup is disabled'))
            return

        local_only = options.get('local_only', False)
        if not local_only and (not self.bot_token or not self.channel_id):
            raise CommandError('TELEGRAM_BOT_TOKEN and TELEGRAM_CHANNEL_ID must be set')

        backup_path = None
        try:
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            backup_filename = f'backup_{timestamp}.sql.gz'
            backup_path = self.backup_dir / backup_filename

            self.stdout.write('Creating database backup...')
            self._create_backup(backup_path)

            changes_detected = options['force'] or self._changes_detected(backup_path)

            if changes_detected:
                self.stdout.write(self.style.SUCCESS('Changes detected or forced backup'))

                if not local_only:
                    self._send_to_telegram(backup_path)

                self._cleanup_old_backups()
                self.stdout.write(self.style.SUCCESS(f'Backup completed: {backup_filename}'))
            else:
                backup_path.unlink(missing_ok=True)
                self.stdout.write(self.style.WARNING('No changes detected, backup skipped'))

        except Exception as e:
            if backup_path is not None:
                backup_path.unlink(missing_ok=True)
            error_msg = f'Backup failed: {str(e)}'
            self.stdout.write(self.style.ERROR(error_msg))
            if not local_only:
                self._send_error_notification(error_msg)
            raise CommandError(error_msg) from e

    def _create_backup(self, backup_path):
        """Create PostgreSQL database backup by streaming pg_dump into gzip."""
        pg_dump_cmd = [
            'pg_dump',
            '--verbose',
            '--clean',
            '--no-acl',
            '--no-owner',
            f"--host={self.db_config['HOST']}",
            f"--port={self.db_config['PORT']}",
            f"--username={self.db_config['USER']}",
            f"--dbname={self.db_config['NAME']}",
        ]

        env = os.environ.copy()
        env['PGPASSWORD'] = str(self.db_config.get('PASSWORD') or '')

        process = None
        try:
            with tempfile.TemporaryFile() as stderr_file:
                process = subprocess.Popen(
                    pg_dump_cmd,
                    stdout=subprocess.PIPE,
                    stderr=stderr_file,
                    env=env,
                )
                try:
                    with gzip.open(backup_path, 'wb') as gz_out:
                        shutil.copyfileobj(process.stdout, gz_out)
                finally:
                    if process.stdout is not None:
                        process.stdout.close()

                returncode = process.wait()
                if returncode != 0:
                    stderr_file.seek(0)
                    stderr_text = stderr_file.read().decode('utf-8', errors='replace').strip()
                    backup_path.unlink(missing_ok=True)
                    raise CommandError(f'pg_dump failed: {stderr_text}')

            self.stdout.write(
                f'Backup created: {backup_path} ({self._get_file_size_mb(backup_path):.2f} MB)'
            )

        except CommandError:
            backup_path.unlink(missing_ok=True)
            raise
        except Exception as e:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
            backup_path.unlink(missing_ok=True)
            raise CommandError(f'Backup creation failed: {str(e)}') from e

    def _changes_detected(self, new_backup_path):
        """Check if database has changed by comparing compressed file sizes."""
        existing_backups = sorted(
            [f for f in self.backup_dir.glob('backup_*.sql.gz') if f != new_backup_path],
            key=lambda x: x.stat().st_mtime,
            reverse=True,
        )

        if not existing_backups:
            return True

        latest_backup = existing_backups[0]
        new_size = new_backup_path.stat().st_size
        old_size = latest_backup.stat().st_size

        size_diff = abs(new_size - old_size)
        threshold = 1024  # 1KB

        self.stdout.write(
            f'Size comparison: {self._get_file_size_mb(new_backup_path):.2f} MB vs '
            f'{self._get_file_size_mb(latest_backup):.2f} MB'
        )

        return size_diff > threshold

    def _send_to_telegram(self, backup_path):
        """Send backup file to Telegram channel via local Bot API server."""
        file_size_mb = self._get_file_size_mb(backup_path)
        send_backup_to_telegram(
            backup_path,
            bot_token=self.bot_token,
            channel_id=self.channel_id,
            api_base_url=self.telegram_api_base_url,
            title='Halal Korea Database Backup',
            detail_lines=[
                f'📊 Size: {file_size_mb:.2f} MB',
                f"🏷️ Database: {self.db_config['NAME']}",
                '✅ Status: Success',
            ],
        )
        self.stdout.write(self.style.SUCCESS('Backup sent to Telegram successfully'))

    def _send_error_notification(self, error_message):
        """Send error notification to Telegram."""
        send_backup_error_notification(
            bot_token=self.bot_token,
            channel_id=self.channel_id,
            api_base_url=self.telegram_api_base_url,
            title='Halal Korea Backup Error',
            error_message=error_message,
            detail_lines=[f"🏷️ Database: {self.db_config['NAME']}"],
        )

    def _cleanup_old_backups(self):
        """Keep only the most recent backups."""
        keep = getattr(settings, 'BACKUP_RETENTION_COUNT', 3)
        for old_backup in cleanup_old_backups(self.backup_dir, 'backup_*.sql.gz', keep=keep):
            self.stdout.write(f'Removed old backup: {old_backup.name}')

    def _get_file_size_mb(self, file_path):
        """Get file size in MB."""
        return get_file_size_mb(file_path)
