from annotation_dispatch import dispatch


def test_import_and_output_structure():
    policy = {
        "budget_cents": 10,
        "qa_budget_cents": 5,
        "min_quality_score": 0.5,
        "fairness_max_share": 1.0,
        "qa_sample_rate": 1.0,
        "qa_required_domains": [],
        "qa_min_per_batch": 0,
    }
    result = dispatch([], [], [], policy)
    assert set(result) == {"assignments", "unassigned", "summary"}
    assert result["assignments"] == []
    assert result["unassigned"] == []
