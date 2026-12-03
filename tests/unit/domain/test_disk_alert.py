import pytest

from adops.domain.disk_alert import DiskAlertAction, decide_disk_alert

ALERT = DiskAlertAction.SEND_ALERT
RECOVERY = DiskAlertAction.SEND_RECOVERY
NOTHING = DiskAlertAction.NOTHING


@pytest.mark.parametrize(
    ("alerted", "used", "expected"),
    [
        (False, 85, ALERT),
        (False, 99, ALERT),
        (True, 90, NOTHING),
        (True, 85, NOTHING),
        (True, 84, RECOVERY),
        (True, 10, RECOVERY),
        (False, 84, NOTHING),
        (False, 50, NOTHING),
    ],
)
def test_each_transition_at_the_default_threshold(alerted, used, expected):
    assert decide_disk_alert(alerted, used, 85) is expected


def test_a_disk_flapping_around_the_threshold_alerts_and_recovers_each_time():
    alerted = False
    actions = []
    for used in (85, 84, 85):
        action = decide_disk_alert(alerted, used, 85)
        actions.append(action)
        alerted = {ALERT: True, RECOVERY: False, NOTHING: alerted}[action]

    assert actions == [ALERT, RECOVERY, ALERT]
