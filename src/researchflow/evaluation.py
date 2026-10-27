def classification_metrics(
    gold: dict[str, bool], predicted: dict[str, bool]
) -> dict[str, float]:
    """Binary screening metrics over the union of gold and predicted IDs."""
    ids = set(gold) | set(predicted)
    tp = sum(1 for key in ids if gold.get(key, False) and predicted.get(key, False))
    fp = sum(1 for key in ids if not gold.get(key, False) and predicted.get(key, False))
    fn = sum(1 for key in ids if gold.get(key, False) and not predicted.get(key, False))
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "tp": float(tp),
        "fp": float(fp),
        "fn": float(fn),
        "precision": precision,
        "recall": recall,
        "f1": f1,
    }
