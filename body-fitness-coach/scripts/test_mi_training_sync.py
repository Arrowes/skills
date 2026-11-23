"""Synthetic sync checks; no network or personal data."""
import tempfile
from pathlib import Path
from datetime import date
from unittest.mock import patch
import coach

day = date(2020, 1, 2)
w = {"workout_id": "synthetic", "activity_type": "strength_training",
     "start_at": "2020-01-02T18:00:00+08:00", "end_at": "2020-01-02T18:40:00+08:00",
     "duration_minutes": 40}
mi = {"data": {"query_workouts": {"data": {"workouts": [w]}}}}
r = coach.mi_timed_record(w, day)
assert r["movements"][0]["sets"] == [{"time": 2400, "done": True}]
assert coach.mi_training_conflict(w, [r])
assert coach.mi_training_conflict(w, [{"start": -1, "end": -1, "movements": [{"exetype": "time"}]}])
assert not coach.mi_training_conflict(w, [{**r, "start": r["start"] - 7200000, "end": r["end"] - 7200000}])
assert not coach.mi_training_conflict(w, [])
for kind in ("free_training", "strength_training"):
    assert coach.mi_workouts_for_day({"data": {"query_workouts": {"data": {"workouts": [{**w, "activity_type": kind}]}}}}, day)
with tempfile.TemporaryDirectory() as tmp, patch.object(coach, "STATE_PATH", Path(tmp) / "state.db"):
    with patch.object(coach, "meta_get", return_value="2020-01-01"), patch.object(coach, "post_json") as post:
        post.side_effect = [{"res": {"trains": [r]}}]
        assert coach.sync_mi_workouts(mi, day) == "duplicate_or_uncertain"
        assert post.call_count == 1
        post.reset_mock()
        assert coach.sync_mi_workouts(mi, day, [{"res": {"datestr": str(day), "include_full_data": True, "trains": [r]}}]) == "duplicate_or_uncertain"
        post.assert_not_called()
        post.reset_mock()
        post.side_effect = [{"res": {"trains": []}}, {"success": True}]
        assert coach.sync_mi_workouts(mi, day) == "written:1"
        assert post.call_count == 2
        assert coach.sync_mi_workouts(mi, day) == "already_synced"
        assert post.call_count == 2
        post.side_effect = [{"success": False}]
        try:
            coach.sync_mi_workouts({"data": {"query_workouts": {"data": {"workouts": [{**w, "workout_id": "other"}]}}}}, day)
        except RuntimeError:
            pass
        else:
            raise AssertionError("failed read must prevent writing")
print("mi training sync: timed records, overlap, unknown times, idempotency and failed reads OK")
