from __future__ import annotations

import json
from pathlib import Path

from whisper_transcribe.transcriber import _dedupe


def test_dedupe_reclaims_the_dead_lock_beside_an_existing_output(
    tmp_path: Path,
) -> None:
    target = tmp_path / "audio.srt"
    target.write_text("existing output", encoding="utf-8")
    stale_lock = tmp_path / "audio.srt.whisper.lock"
    stale_lock.write_text(
        json.dumps({"pid": 2_147_483_647, "job_id": "dead-job"}),
        encoding="utf-8",
    )

    candidate, candidate_lock = _dedupe(target, job_id="current-job")
    try:
        assert candidate == tmp_path / "audio_2.srt"
        assert not stale_lock.exists()
        assert candidate_lock.exists()
    finally:
        candidate_lock.unlink(missing_ok=True)
