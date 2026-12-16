"""Demo incidents: six mirror the plant incidents in ops-bridge, one is IT-only."""

_PLANT = "Plant Operations"


def _plant(correlation_id: str, priority: str, cmdb_ci: str, short_description: str) -> dict:
    return {
        "short_description": short_description,
        "category": "manufacturing",
        "assignment_group": _PLANT,
        "cmdb_ci": cmdb_ci,
        "priority": priority,
        "correlation_id": correlation_id,
    }


DEMO_INCIDENTS: list[dict] = [
    _plant("INC-2026-0891", "1", "AV-BLOWER-400HZ",
           "AV-RACK-1 avionics bay cooling blower tripped thermal relay CB-BLW-2; ARINC 429 CRC errors spiking."),
    _plant("INC-2026-0904", "2", "HYD-PTU-SYS1",
           "System 1/System 2 PTU pressure hunting 2810-3240 PSI during System 2 electric pump check."),
    _plant("INC-2026-0912", "1", "AUTOCLAVE-Z3",
           "CFRP wing spar cure dwell overshoot to 188.4C for 11 minutes in Zone 3."),
    _plant("INC-2026-0915", "3", "TORQ-CTRL-09",
           "DC nutrunner controller calibration drift flagged during rib-to-spar fastening."),
    _plant("INC-2026-0840", "2", "AV-BLOWER-400HZ",
           "AV-RACK-2 extract filter clogged with composite trimming dust; cleaned and verified 8.1A."),
    _plant("INC-2026-0920", "2", "EDGE-SYNC-GW1",
           "Ruggedized tablet batch sync queued duplicate SAP RFC frames during Wi-Fi roaming drop."),
    {
        "short_description": "VPN concentrator dropping remote sessions",
        "category": "network",
        "assignment_group": "Network Operations",
        "priority": "3",
    },
]
