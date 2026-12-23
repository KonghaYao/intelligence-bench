from release_orchestrator import plan_release


def test_import_and_output_structure():
    release = {
        "release_id": "rel-smoke",
        "environment": "staging",
        "region": "us",
        "change_risk": "low",
        "requires_approval": False,
        "freeze_window": False,
        "steps": [],
    }
    result = plan_release([], [], release, [])
    assert set(result) == {
        "release_id",
        "status",
        "reason",
        "approval",
        "steps",
        "rollback",
        "unscheduled",
        "total_cost_cents",
    }
    assert result["release_id"] == "rel-smoke"
