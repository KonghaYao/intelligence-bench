from incident_router import assign_incidents


def test_import_and_output_structure():
    result = assign_incidents([], [], [])
    assert set(result) == {"assignments", "unassigned"}
    assert result["assignments"] == []
    assert result["unassigned"] == []
