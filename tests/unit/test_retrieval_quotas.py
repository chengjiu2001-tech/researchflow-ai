from researchflow.services.runs import _split_candidate_cap


def test_candidate_cap_is_split_evenly_across_sources():
    assert _split_candidate_cap(600, 2) == [300, 300]
    assert _split_candidate_cap(300, 2) == [150, 150]


def test_candidate_cap_remainder_goes_to_earlier_sources():
    assert _split_candidate_cap(301, 2) == [151, 150]
    assert _split_candidate_cap(5, 2) == [3, 2]


def test_candidate_cap_can_leave_later_sources_with_zero_quota():
    assert _split_candidate_cap(1, 2) == [1, 0]
    assert _split_candidate_cap(0, 2) == [0, 0]


def test_no_configured_sources_gets_no_quota():
    assert _split_candidate_cap(300, 0) == []
