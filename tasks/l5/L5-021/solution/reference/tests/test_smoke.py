from agent_router import route_tasks


def test_import_and_output_structure():
    result = route_tasks([], [])
    assert set(result) == {"assignments", "unassigned"}
    assert result["assignments"] == []
    assert result["unassigned"] == []
