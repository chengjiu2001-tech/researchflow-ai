from researchflow.evaluation import classification_metrics


def test_classification_metrics_counts_false_positives_and_negatives():
    metrics = classification_metrics(
        {"a": True, "b": False, "c": True},
        {"a": True, "b": True},
    )
    assert metrics["tp"] == 1
    assert metrics["fp"] == 1
    assert metrics["fn"] == 1
    assert metrics["precision"] == 0.5
    assert metrics["recall"] == 0.5
    assert metrics["f1"] == 0.5


def test_classification_metrics_handles_empty_denominators():
    metrics = classification_metrics({}, {})
    assert metrics["precision"] == 0.0
    assert metrics["recall"] == 0.0
    assert metrics["f1"] == 0.0
