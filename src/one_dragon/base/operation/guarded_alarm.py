"""Deliver an opt-in alarm and publish a receipt only after successful delivery."""

from __future__ import annotations

import os
import subprocess
from contextlib import suppress
from pathlib import Path


def deliver_alarm(command: str, receipt: Path) -> bool:
    """Prefer duplicate delivery after a crash to suppressing an undelivered alarm.

    The explicitly supplied executable must return zero after delivery. A CLI
    launch alone is not a receipt. No lock or claim precedes actual delivery.
    """
    if receipt.is_file():
        return True
    delivered = False
    for _ in range(2):
        try:
            subprocess.run([command], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           close_fds=True, start_new_session=True, timeout=1, check=True)
        except (OSError, subprocess.SubprocessError):
            continue
        delivered = True
        break
    if not delivered:
        with suppress(OSError):
            receipt.with_name(f'{receipt.name}.failed').write_text('delivery_failed_after_2_attempts\n')
        return False
    try:
        try:
            fd = os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return True
        os.close(fd)
        return True
    except (OSError, subprocess.SubprocessError):
        return False
