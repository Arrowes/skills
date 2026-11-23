"""Game sessions must not influence fitness workload or recommendations."""
from datetime import date
from unittest.mock import patch
import coach

game = {"workout_id": "synthetic-game", "activity_type": "esports", "start_at": "2020-01-06T18:00:00+08:00", "duration_minutes": 90, "calories_kcal": 300}
strength = {**game, "workout_id": "synthetic-strength", "activity_type": "strength_training", "duration_minutes": 40}
mi = {"data": {"query_workouts": {"data": {"workouts": [game, strength]}}}}
assert coach.fitness_workouts(mi) == [strength]
assert mi["data"]["query_workouts"]["data"]["workouts"] == [game, strength]
assert "40分钟" in coach.workout_brief(mi, date(2020, 1, 6))
assert "90" not in coach.weekly_workout_breakdown([game, strength])
only_game = {"data": {"query_workouts": {"data": {"workouts": [game]}}}}
with patch.object(coach, "mi_cache_overview", return_value={}):
    recommendation = coach.daily_training_recommendation(date(2020, 1, 7), only_game, {})
    assert "昨日运动约90" not in recommendation and "esports" not in recommendation
    lines = coach.weekly_summary(only_game, {}, date(2020, 1, 6), date(2020, 1, 12))
    assert any("小米记录0次/0分钟" in line for line in lines)
    assert not any("esports" in line for line in lines)
assert coach.weekly_workout_breakdown([game]) == "暂无"
print("game filter: summaries, weekly totals, recovery advice and source preservation OK")
