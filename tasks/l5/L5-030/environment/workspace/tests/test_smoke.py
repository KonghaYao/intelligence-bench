from transcode_dispatch import plan_transcode


def test_import_and_output_structure():
    result = plan_transcode([], [], [])
    assert set(result) == {"assignments", "unassigned", "summary"}
    assert set(result["summary"]) == {
        "total_cost_cents",
        "peak_concurrency_by_node",
    }
    assert result["assignments"] == []
    assert result["unassigned"] == []
