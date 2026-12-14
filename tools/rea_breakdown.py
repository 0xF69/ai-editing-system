"""Run the pinned upstream measurement and report writers, without a remote model."""
from pathlib import Path
import json
import sys

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / 'data/rea-full'))
from rea_video.pipeline import decompose
from rea_video.review import build_tasks

if __name__ == '__main__':
    output = Path(sys.argv[2])
    report = decompose(sys.argv[1], output, use_vlm=False, whole_vlm=False,
                       stems=False, memory=False, ocr=False, asr=False, workers=2)
    questions, _ = build_tasks(report, str(output))
    (output/'review-questions.json').write_text(json.dumps(questions, ensure_ascii=False, indent=2))
