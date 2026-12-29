"""Shared helpers for database and media backup management commands."""

from pathlib import Path
from typing import Sequence

import requests
from django.conf import settings
from django.core.management.base import CommandError

from utils.telegram_notifications import format_telegram_message


def get_backup_dir() -> Path:
    """Return the local backup directory, creating it if needed."""
    backup_dir = Path(settings.BASE_DIR) / 'backups'
    backup_dir.mkdir(parents=True, exist_ok=True)
    return backup_dir


def get_file_size_mb(file_path: Path) -> float:
    """Return a file's size in MiB."""
    return file_path.stat().st_size / (1024 * 1024)


def send_backup_to_telegram(
    file_path: Path,
    *,
    bot_token: str,
    channel_id: str,
    api_base_url: str,
    title: str,
    detail_lines: Sequence[str],
    timeout: int = 300,
) -> None:
    """Upload a backup archive to the configured Telegram channel."""
    url = f'{api_base_url.rstrip("/")}/bot{bot_token}/sendDocument'
    caption = format_telegram_message(
        title,
        list(detail_lines),
        severity='info',
        category='backup',
    )

    try:
        with open(file_path, 'rb') as f:
            response = requests.post(
                url,
                files={'document': f},
                data={
                    'chat_id': channel_id,
                    'caption': caption,
                    'parse_mode': 'HTML',
                },
                timeout=timeout,
            )
            response.raise_for_status()
    except requests.exceptions.RequestException as e:
        raise CommandError(f'Failed to send backup to Telegram: {str(e)}') from e


def send_backup_error_notification(
    *,
    bot_token: str | None,
    channel_id: str | None,
    api_base_url: str,
    title: str,
    error_message: str,
    detail_lines: Sequence[str] = (),
) -> None:
    """Send a critical backup error alert to Telegram without masking original errors."""
    if not bot_token or not channel_id:
        return

    url = f'{api_base_url.rstrip("/")}/bot{bot_token}/sendMessage'
    lines = [f'❌ Error: {error_message}', *detail_lines]
    message = format_telegram_message(
        title,
        lines,
        severity='critical',
        category='backup',
    )

    try:
        response = requests.post(
            url,
            data={
                'chat_id': channel_id,
                'text': message,
                'parse_mode': 'HTML',
            },
            timeout=30,
        )
        response.raise_for_status()
    except requests.exceptions.RequestException:
        # Never mask the primary backup CommandError if Telegram is unreachable.
        pass


def cleanup_old_backups(backup_dir: Path, pattern: str, keep: int = 3) -> list[Path]:
    """Delete backup files matching `pattern` beyond the `keep` most recent."""
    backups = sorted(
        backup_dir.glob(pattern),
        key=lambda x: x.stat().st_mtime,
        reverse=True,
    )
    keep_count = max(int(keep), 0)
    removed: list[Path] = []
    for old_backup in backups[keep_count:]:
        old_backup.unlink(missing_ok=True)
        removed.append(old_backup)
    return removed
