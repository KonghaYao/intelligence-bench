from etl_placement import plan


def test_import_and_output_structure():
    result = plan([], [], [])
    assert set(result) == {"assignments", "unassigned"}
    assert result["assignments"] == []
    assert result["unassigned"] == []
