import argparse
import json
from pathlib import Path

from researchflow.evaluation import classification_metrics


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate screening against a human gold set")
    parser.add_argument(
        "gold_file",
        type=Path,
        help='JSON: {"gold": {id: bool}, "predicted": {id: bool}}',
    )
    args = parser.parse_args()
    payload = json.loads(args.gold_file.read_text(encoding="utf-8"))
    metrics = classification_metrics(payload["gold"], payload["predicted"])
    print(json.dumps(metrics, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
