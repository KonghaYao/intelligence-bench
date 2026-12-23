from tool_broker import dispatch


def test_import_and_output_structure():
    result = dispatch([], [])
    assert set(result) == {"results"}
    assert result["results"] == []
