import copy
import json
import tempfile
import unittest
from pathlib import Path

from incident_router import assign_incidents
from incident_router.cli import main


def make_service(
    service="svc",
    team="core",
    allowed_tools=None,
    escalation=None,
    runbook_url="https://example.invalid/runbook",
):
    return {
        "service": service,
        "team": team,
        "tier": 1,
        "allowed_tools": list(allowed_tools if allowed_tools is not None else ["shell"]),
        "runbook_url": runbook_url,
        "escalation": list(escalation if escalation is not None else []),
    }


def make_engineer(
    engineer_id,
    teams=None,
    skills=None,
    tools=None,
    timezone_offset="+00:00",
    start="09:00",
    end="18:00",
    max_concurrent=5,
    open_incidents=0,
    hourly_cost_cents=100,
    oncall=True,
):
    return {
        "id": engineer_id,
        "teams": list(teams if teams is not None else ["core"]),
        "skills": list(skills if skills is not None else []),
        "tools": list(tools if tools is not None else ["shell"]),
        "timezone": timezone_offset,
        "shift_local": {"start": start, "end": end},
        "max_concurrent": max_concurrent,
        "open_incidents": open_incidents,
        "hourly_cost_cents": hourly_cost_cents,
        "oncall": oncall,
    }


def make_incident(
    incident_id="i1",
    service="svc",
    severity="P1",
    timestamp="2024-01-01T12:00:00Z",
    required_skills=None,
    required_tools=None,
):
    return {
        "id": incident_id,
        "service": service,
        "severity": severity,
        "timestamp": timestamp,
        "required_skills": list(required_skills if required_skills is not None else []),
        "required_tools": list(required_tools if required_tools is not None else ["shell"]),
    }


class AssignIncidentsTests(unittest.TestCase):
    def test_timezone_selection(self):
        services = [make_service(team="core", allowed_tools=["shell"])]
        engineers = [
            make_engineer(
                "east",
                teams=["core"],
                skills=["db"],
                tools=["shell"],
                timezone_offset="+08:00",
                start="09:00",
                end="18:00",
                hourly_cost_cents=300,
            ),
            make_engineer(
                "west",
                teams=["core"],
                skills=["db"],
                tools=["shell"],
                timezone_offset="-05:00",
                start="09:00",
                end="18:00",
                hourly_cost_cents=100,
            ),
        ]
        incidents = [
            make_incident(
                "i1",
                service="svc",
                timestamp="2024-01-01T02:30:00Z",
                required_skills=["db"],
                required_tools=["shell"],
            )
        ]

        result = assign_incidents(services, engineers, incidents)
        self.assertEqual(result["unassigned"], [])
        assignment = result["assignments"][0]
        self.assertEqual(assignment["primary"]["engineer_id"], "east")
        self.assertEqual(assignment["stage"], "owner_team")
        self.assertIsNone(assignment["secondary"])

    def test_p0_requires_two_from_same_stage(self):
        services = [
            make_service(
                team="core",
                allowed_tools=["shell"],
                escalation=["team:sre"],
            )
        ]
        engineers = [
            make_engineer(
                "owner1",
                teams=["core"],
                skills=["db"],
                tools=["shell"],
            ),
            make_engineer(
                "sre1",
                teams=["sre"],
                skills=["db"],
                tools=["shell"],
                hourly_cost_cents=300,
            ),
            make_engineer(
                "sre2",
                teams=["sre"],
                skills=["db"],
                tools=["shell"],
                hourly_cost_cents=200,
            ),
        ]
        incidents = [
            make_incident(
                "p0-event",
                severity="P0",
                required_skills=["db"],
                required_tools=["shell"],
            )
        ]

        result = assign_incidents(services, engineers, incidents)
        self.assertEqual(len(result["assignments"]), 1)
        assignment = result["assignments"][0]
        self.assertEqual(assignment["stage"], "team:sre")
        primary = assignment["primary"]["engineer_id"]
        secondary = assignment["secondary"]["engineer_id"]
        self.assertNotEqual(primary, secondary)
        self.assertEqual({primary, secondary}, {"sre1", "sre2"})

    def test_p0_insufficient_when_no_stage_has_two(self):
        services = [
            make_service(
                team="core",
                allowed_tools=["shell"],
                escalation=["team:sre"],
            )
        ]
        engineers = [
            make_engineer("owner1", teams=["core"], skills=["db"]),
            make_engineer("sre1", teams=["sre"], skills=["db"]),
        ]
        incidents = [
            make_incident(
                "p0-event",
                severity="P0",
                required_skills=["db"],
                required_tools=["shell"],
            )
        ]

        result = assign_incidents(services, engineers, incidents)
        self.assertEqual(result["assignments"], [])
        self.assertEqual(
            result["unassigned"],
            [{"incident_id": "p0-event", "reason": "insufficient_responders"}],
        )

    def test_tool_unknown_service_and_capacity(self):
        services = [make_service(team="core", allowed_tools=["shell"])]
        engineers = [
            make_engineer(
                "owner1",
                teams=["core"],
                tools=["shell"],
                max_concurrent=1,
            )
        ]
        incidents = [
            make_incident(
                "i1_tool",
                service="svc",
                required_tools=["shell", "forbidden"],
            ),
            make_incident(
                "i2_unknown",
                service="missing-service",
                required_tools=[],
            ),
        ]

        result = assign_incidents(services, engineers, incidents)
        self.assertEqual(result["assignments"], [])
        self.assertEqual(
            result["unassigned"],
            [
                {"incident_id": "i1_tool", "reason": "tool_not_allowed"},
                {"incident_id": "i2_unknown", "reason": "unknown_service"},
            ],
        )

        capacity_incidents = [
            make_incident("a", severity="P1"),
            make_incident("b", severity="P1"),
        ]
        capacity_result = assign_incidents(
            services,
            engineers,
            capacity_incidents,
        )
        self.assertEqual(len(capacity_result["assignments"]), 1)
        self.assertEqual(
            capacity_result["unassigned"],
            [{"incident_id": "b", "reason": "insufficient_responders"}],
        )

    def test_manager_cross_midnight_determinism_and_immutability(self):
        services = [
            make_service(
                team="core",
                allowed_tools=["root"],
                escalation=["manager:mgr"],
            )
        ]
        engineers = [
            make_engineer(
                "owner",
                teams=["core"],
                skills=[],
                tools=["root"],
                timezone_offset="+00:00",
                start="00:00",
                end="23:59",
            ),
            make_engineer(
                "mgr",
                teams=["ops"],
                skills=[],
                tools=["root"],
                timezone_offset="+00:00",
                start="22:00",
                end="06:00",
                max_concurrent=5,
            ),
        ]
        incidents = [
            make_incident(
                "night1",
                severity="P1",
                timestamp="2024-01-01T23:30:00Z",
                required_skills=["rare"],
                required_tools=["root"],
            ),
            make_incident(
                "night2",
                severity="P2",
                timestamp="2024-01-02T05:30:00Z",
                required_skills=["rare"],
                required_tools=["root"],
            ),
        ]

        snapshot = copy.deepcopy((services, engineers, incidents))
        first = assign_incidents(services, engineers, incidents)
        second = assign_incidents(services, engineers, incidents)

        self.assertEqual(first, second)
        self.assertEqual((services, engineers, incidents), snapshot)
        self.assertEqual(len(first["assignments"]), 2)
        for assignment in first["assignments"]:
            self.assertEqual(assignment["stage"], "manager:mgr")
            self.assertEqual(assignment["primary"]["engineer_id"], "mgr")
            self.assertIsNone(assignment["secondary"])

    def test_invalid_timestamp_raises_value_error(self):
        services = [make_service()]
        engineers = [make_engineer("e1")]
        incidents = [
            make_incident("bad", timestamp="2024-99-99T99:99:99Z")
        ]

        with self.assertRaises(ValueError):
            assign_incidents(services, engineers, incidents)

    def test_cli_success_and_malformed_exit_code(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            services_path = root / "services.json"
            engineers_path = root / "engineers.json"
            incidents_path = root / "incidents.json"
            output_path = root / "plan.json"

            services = [make_service(team="core", allowed_tools=["shell"])]
            engineers = [
                make_engineer(
                    "e1",
                    teams=["core"],
                    skills=["db"],
                    tools=["shell"],
                    timezone_offset="+00:00",
                    start="09:00",
                    end="18:00",
                )
            ]
            incidents = [
                make_incident(
                    "i1",
                    timestamp="2024-01-01T12:00:00Z",
                    required_skills=["db"],
                    required_tools=["shell"],
                )
            ]

            services_path.write_text(json.dumps(services), encoding="utf-8")
            engineers_path.write_text(json.dumps(engineers), encoding="utf-8")
            incidents_path.write_text(json.dumps(incidents), encoding="utf-8")

            exit_code = main(
                [
                    "plan",
                    "--services",
                    str(services_path),
                    "--engineers",
                    str(engineers_path),
                    "--incidents",
                    str(incidents_path),
                    "--out",
                    str(output_path),
                ]
            )
            self.assertEqual(exit_code, 0)
            output = json.loads(output_path.read_text(encoding="utf-8"))
            self.assertEqual(len(output["assignments"]), 1)

            bad_incidents = [
                make_incident("bad", timestamp="not-a-timestamp")
            ]
            incidents_path.write_text(json.dumps(bad_incidents), encoding="utf-8")
            exit_code = main(
                [
                    "plan",
                    "--services",
                    str(services_path),
                    "--engineers",
                    str(engineers_path),
                    "--incidents",
                    str(incidents_path),
                ]
            )
            self.assertEqual(exit_code, 2)


if __name__ == "__main__":
    unittest.main()
