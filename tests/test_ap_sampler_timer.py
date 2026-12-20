"""Regression test: AP sampler timer must not pull in the service as a dependency.

Requires=network-daily-report-ap-sampler.service on a timer means activating the
timer also starts the service, so a boot-time activation samples the AP peak
hours early. Persistent=true likewise catches up missed runs at boot. Both off.
"""

from __future__ import annotations

from pathlib import Path

TIMER = Path(__file__).resolve().parents[1] / "systemd" / "network-daily-report-ap-sampler.timer"


def _unit_text() -> str:
    return TIMER.read_text()


def _section(text: str, section: str) -> dict[str, str]:
    in_section = False
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_section = stripped == f"[{section}]"
            continue
        if in_section and "=" in stripped and not stripped.startswith("#"):
            key, _, value = stripped.partition("=")
            values[key.strip()] = value.strip()
    return values


def test_timer_does_not_require_service_as_dependency() -> None:
    assert "Requires=network-daily-report-ap-sampler.service" not in _unit_text()


def test_timer_persistent_catchup_enabled() -> None:
    """Persistent=true lets the timer catch up a missed 14:00 WIB run.

    The CLI still refuses to sample before 14:00 WIB and skips when a valid
    snapshot already exists, so catch-up only writes a fresh snapshot when
    none exists for today.
    """
    section = _section(_unit_text(), "Timer")
    assert section.get("Persistent", "false").lower() == "true"


def test_timer_still_schedules_1400_wib() -> None:
    section = _section(_unit_text(), "Timer")
    assert section.get("OnCalendar") == "*-*-* 14:00:00"
    assert section.get("Timezone") == "Asia/Jakarta"
