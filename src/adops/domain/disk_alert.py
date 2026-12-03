"""When the Server's disk gets one Disk Alert, then silence, then one Recovery Notice."""

from enum import Enum


class DiskAlertAction(Enum):
    SEND_ALERT = "send_alert"
    SEND_RECOVERY = "send_recovery"
    NOTHING = "nothing"


def decide_disk_alert(alerted: bool, used_percent: int, threshold: int) -> DiskAlertAction:
    if used_percent >= threshold:
        return DiskAlertAction.NOTHING if alerted else DiskAlertAction.SEND_ALERT
    return DiskAlertAction.SEND_RECOVERY if alerted else DiskAlertAction.NOTHING
