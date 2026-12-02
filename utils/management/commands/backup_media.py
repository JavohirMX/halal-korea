import hashlib
import tarfile
from datetime import datetime
from pathlib import Path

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

EXCLUDED_TOP_DIRS = {'watermark_test'}
EXCLUDED_FILENAMES = {'.DS_Store'}


class Command(BaseCommand):
    help = 'Creates compressed media directory backup and sends to Telegram if changes detected'

    def __init__(self):
        super().__init__()
        self.backup_dir = get_backup_dir()
        self.bot_token = config('TELEGRAM_BOT_TOKEN', default=None)
        self.channel_id = config('TELEGRAM_CHANNEL_ID', default=None)
        self.backup_enabled = config('BACKUP_ENABLED', default=True, cast=bool)
        self.telegram_api_base_url = getattr(
            settings, 'TELEGRAM_API_BASE_URL', 'http://telegram-bot-api:8081'
        )

    def add_arguments(self, parser):
        parser.add_argument(
            '--force',
            action='store_true',
            help='Force media backup even if no changes detected',
        )
        parser.add_argument(
            '--local-only',
            action='store_true',
            help='Create local media backup without sending to Telegram',
        )

    def handle(self, *args, **options):
        if not self.backup_enabled:
            self.stdout.write(self.style.WARNING('Media backup is disabled'))
            return

        local_only = options.get('local_only', False)
        if not local_only and (not self.bot_token or not self.channel_id):
            raise CommandError('TELEGRAM_BOT_TOKEN and TELEGRAM_CHANNEL_ID must be set')

        media_root = Path(settings.MEDIA_ROOT)
        if not media_root.exists():
            self.stdout.write(self.style.WARNING(f'Media directory does not exist: {media_root}'))
            return

        files = self._collect_media_files(media_root)
        if not files and not options['force']:
            self.stdout.write(self.style.WARNING('No media files found, backup skipped'))
            return

        manifest_hash = self._compute_manifest_hash(files)
        manifest_path = self.backup_dir / '.media_manifest.sha256'
        previous_hash = (
            manifest_path.read_text(encoding='utf-8').strip() if manifest_path.exists() else None
        )

        if not options['force'] and previous_hash == manifest_hash:
            self.stdout.write(self.style.WARNING('No media changes detected, backup skipped'))
            return

        backup_path = None
        try:
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            backup_filename = f'media_backup_{timestamp}.tar.gz'
            backup_path = self.backup_dir / backup_filename

            self.stdout.write(f'Creating media backup ({len(files)} files)...')
            self._create_archive(backup_path, files)

            if not local_only:
                file_size_mb = get_file_size_mb(backup_path)
                send_backup_to_telegram(
                    backup_path,
                    bot_token=self.bot_token,
                    channel_id=self.channel_id,
                    api_base_url=self.telegram_api_base_url,
                    title='Halal Korea Media Backup',
                    detail_lines=[
                        f'📊 Size: {file_size_mb:.2f} MB',
                        f'🖼️ Files: {len(files)}',
                        '✅ Status: Success',
                    ],
                )
                self.stdout.write(self.style.SUCCESS('Media backup sent to Telegram successfully'))

            manifest_path.write_text(manifest_hash, encoding='utf-8')
            keep = getattr(settings, 'BACKUP_RETENTION_COUNT', 3)
            for old_backup in cleanup_old_backups(
                self.backup_dir, 'media_backup_*.tar.gz', keep=keep
            ):
                self.stdout.write(f'Removed old media backup: {old_backup.name}')

            self.stdout.write(self.style.SUCCESS(f'Media backup completed: {backup_filename}'))

        except Exception as e:
            if backup_path is not None:
                backup_path.unlink(missing_ok=True)
            error_msg = f'Media backup failed: {str(e)}'
            self.stdout.write(self.style.ERROR(error_msg))
            if not local_only:
                send_backup_error_notification(
                    bot_token=self.bot_token,
                    channel_id=self.channel_id,
                    api_base_url=self.telegram_api_base_url,
                    title='Halal Korea Media Backup Error',
                    error_message=error_msg,
                )
            raise CommandError(error_msg) from e

    def _is_excluded(self, rel_path: Path) -> bool:
        if not rel_path.parts:
            return True
        if rel_path.parts[0] in EXCLUDED_TOP_DIRS:
            return True
        if rel_path.name in EXCLUDED_FILENAMES or rel_path.name.endswith('.tmp'):
            return True
        return False

    def _collect_media_files(self, media_root: Path) -> list[tuple[Path, str]]:
        collected: list[tuple[Path, str]] = []
        for path in media_root.rglob('*'):
            if not path.is_file():
                continue
            rel_path = path.relative_to(media_root)
            if self._is_excluded(rel_path):
                continue
            collected.append((path, rel_path.as_posix()))
        collected.sort(key=lambda item: item[1])
        return collected

    def _compute_manifest_hash(self, files: list[tuple[Path, str]]) -> str:
        digest = hashlib.sha256()
        for file_path, rel_posix in files:
            stat = file_path.stat()
            entry = f'{rel_posix}\0{stat.st_size}\0{stat.st_mtime_ns}\n'
            digest.update(entry.encode('utf-8'))
        return digest.hexdigest()

    def _create_archive(self, backup_path: Path, files: list[tuple[Path, str]]) -> None:
        try:
            with tarfile.open(backup_path, 'w:gz') as tar:
                for file_path, rel_posix in files:
                    tar.add(file_path, arcname=rel_posix, recursive=False)
            self.stdout.write(
                f'Media archive created: {backup_path} ({get_file_size_mb(backup_path):.2f} MB)'
            )
        except Exception as e:
            backup_path.unlink(missing_ok=True)
            raise CommandError(f'Media archive creation failed: {str(e)}') from e
