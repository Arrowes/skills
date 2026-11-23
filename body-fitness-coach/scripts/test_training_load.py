"""Synthetic training evidence test; no network or personal data."""
import json
import coach

training = {"training": [{"res": {"datestr": "2020-01-02", "trains": [{"title": "Synthetic session", "movements": [
    {"name": "Assisted movement", "exetype": "help", "sets": [
        {"weight": "25", "unit": "kg", "reps": "8", "done": True},
        {"weight": "25", "unit": "kg", "reps": "8", "done": True},
        {"weight": "20", "unit": "kg", "reps": "8", "done": False},
    ]},
] }]}}]}
rows = coach.training_load_summary(training)
sets = rows[0]["movements"][0]["sets"]
assert sets[0]["weight"] == "25" and sets[0]["set_count"] == 2
assert sets[1]["done"] is False and sets[1]["set_count"] == 1
assert rows[0]["movements"][0]["exetype"] == "help"
prompt = coach.advice_prompt({}, training, context=["昨日完成：有训练记录"])
payload = json.loads(prompt.split("\n", 1)[1])
assert payload["training_details"] == rows
assert "未勾选" in prompt and "辅助重量" in prompt
assert "只给今天用得上的建议" in prompt and "实用动作要点" in prompt
assert "禁止声称已错过固定的超量恢复最佳窗口" in prompt
assert "不写训练复盘或数据缺口清单" in prompt
assert "今日处方不得列具体动作" not in prompt
assert coach.training_load_summary({"training": [{"error": "unavailable"}]}) == []
print("training load: weights, reps, set grouping, completion flags and prompt evidence OK")
