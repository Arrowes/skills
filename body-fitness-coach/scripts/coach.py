#!/usr/bin/env python3
"""Minimal local fitness coach: sync, summarize, report, and guarded writes."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing, contextmanager
import getpass
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
SKILL_ROOT = ROOT.parent
DEFAULT_DATA_DIR = SKILL_ROOT / ".private"
KEYRING_SERVICE = "body-coach"
TOKEN_RE = re.compile(r"xj(?:llm|tpl|food|body)_[A-Za-z0-9_-]+")
SEARCH_KEY_RE = re.compile(r"Bearer\s+([a-f0-9]{32,})")
XUNJI_TARGET_LOOKBACK_DAYS = 90
MODEL_ANALYSIS_TIMEOUT_SECONDS = 180
MODEL_ANALYSIS_ATTEMPTS = 2
DAILY_REPORT_NOT_BEFORE = (9, 30)


def _default_data_dir() -> Path:
    configured = os.environ.get("BODY_FITNESS_DATA_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return DEFAULT_DATA_DIR.resolve()


DATA_DIR = _default_data_dir()
STATE_PATH = DATA_DIR / "private.db"
KNOWLEDGE_DIR = DATA_DIR / "knowledge"
KNOWLEDGE_PATH = KNOWLEDGE_DIR / "BODY_KNOWLEDGE.md"
KNOWLEDGE_SOURCES_DIR = KNOWLEDGE_DIR / "sources"


def run_process(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    if os.name == "nt":
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    return subprocess.run(*args, **kwargs)


def set_data_dir(path: Path) -> None:
    global DATA_DIR, STATE_PATH, KNOWLEDGE_DIR, KNOWLEDGE_PATH, KNOWLEDGE_SOURCES_DIR
    DATA_DIR = path.expanduser().resolve()
    STATE_PATH = DATA_DIR / "private.db"
    KNOWLEDGE_DIR = DATA_DIR / "knowledge"
    KNOWLEDGE_PATH = KNOWLEDGE_DIR / "BODY_KNOWLEDGE.md"
    KNOWLEDGE_SOURCES_DIR = KNOWLEDGE_DIR / "sources"


def load_config() -> dict[str, Any]:
    bundled_mi = Path(sys.executable).with_name("mi-fitness-mcp.exe" if os.name == "nt" else "mi-fitness-mcp")
    defaults = {
        "chat_id": "",
        "lark_cli": str(Path.home() / "AppData/Roaming/npm/lark-cli.cmd"),
        "codex_cli": str(Path.home() / "AppData/Roaming/npm/codex.cmd"),
        "mi_cli": str(bundled_mi) if bundled_mi.exists() else "mi-fitness-mcp",
        "timezone": "Asia/Shanghai",
        "model_analysis": True,
    }
    with db() as conn:
        row = conn.execute("select value from meta where key='config'").fetchone()
    if row:
        defaults.update(json.loads(row[0]))
    configured_mi = Path(str(defaults["mi_cli"]))
    if not configured_mi.exists() and configured_mi.name.lower() in {"mi-fitness-mcp", "mi-fitness-mcp.exe"} and bundled_mi.exists():
        defaults["mi_cli"] = str(bundled_mi)
    return defaults


def save_config(config: dict[str, Any]) -> None:
    with db() as conn:
        conn.execute(
            "insert into meta(key,value) values('config',?) on conflict(key) do update set value=excluded.value",
            (json.dumps(config, ensure_ascii=False, sort_keys=True),),
        )


def missing_dates(last_sent: date | None, today: date) -> list[date]:
    if not last_sent:
        return []
    current = last_sent + timedelta(days=1)
    result = []
    while current < today:
        result.append(current)
        current += timedelta(days=1)
    return result


def weekly_period(today: date) -> tuple[date, date]:
    end = today - timedelta(days=(today.weekday() + 1) % 7)
    return end - timedelta(days=6), end


def pending_week_ends(last_sent: date | None, latest: date) -> list[date]:
    if last_sent is None:
        return [latest]
    current = last_sent + timedelta(days=7)
    result = []
    while current <= latest:
        result.append(current)
        current += timedelta(days=7)
    return result


def diet_auto_allowed(food: dict[str, Any]) -> bool:
    if food.get("analyze_only"):
        return False
    return bool(
        food.get("meal_type")
        and food.get("name")
        and food.get("amount") is not None
        and food.get("unit")
    )


def normalize_food_units(foods: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for food in foods:
        amount, unit, ntr = food.get("amount"), str(food.get("unit", "")).lower(), food.get("ntr", {})
        if not isinstance(amount, (int, float)) or unit in ("g", "克"):
            continue
        match = next((item for item in ntr.get("foodUnit", []) if str(item.get("unit", "")).lower() == unit and isinstance(item.get("gram"), (int, float))), None)
        if match:
            food["amount"], food["unit"] = amount * match["gram"], "g"
    return foods


def normalize_food_meal_types(foods: list[dict[str, Any]]) -> list[dict[str, Any]]:
    aliases = {
        "breakfast": {"breakfast", "morning", "早餐"},
        "lunch": {"lunch", "noon", "midday", "午餐"},
        "dinner": {"dinner", "night", "evening", "晚餐"},
        "morning-added": {"morning-added", "上午加餐"},
        "noon-added": {"noon-added", "下午加餐"},
        "night-added": {"night-added", "晚间加餐", "夜宵"},
    }
    for food in foods:
        value = str(food.get("meal_type", "")).strip().lower()
        canonical = next((name for name, values in aliases.items() if value in values), None)
        if canonical is None:
            raise ValueError(f"unsupported meal_type: {food.get('meal_type', '')}")
        food["meal_type"] = canonical
    return foods


def request_id(kind: str, source_id: str, payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{source_id}\n{raw}".encode()).hexdigest()[:24]
    return f"bc-{kind[:8]}-{digest}"[:50]


def command_prefix(command: str) -> list[str]:
    path = Path(command)
    entries = {
        "lark-cli": path.parent / "node_modules/@larksuite/cli/scripts/run.js",
        "codex": path.parent / "node_modules/@openai/codex/bin/codex.js",
    }
    entry = entries.get(path.stem.lower())
    if os.name == "nt" and path.suffix.lower() == ".cmd" and entry and entry.exists():
        node = path.parent / "node.exe"
        return [str(node) if node.exists() else "node", str(entry)]
    return [command]


def ensure_lark_channel_env(profile: str = "codex") -> None:
    home = Path(os.environ.get("LARK_CHANNEL_HOME", Path.home() / ".lark-channel"))
    os.environ.setdefault("LARK_CHANNEL", "1")
    os.environ.setdefault("LARK_CHANNEL_HOME", str(home))
    os.environ.setdefault("LARK_CHANNEL_PROFILE", profile)
    profile_root = home / "profiles" / os.environ["LARK_CHANNEL_PROFILE"]
    os.environ.setdefault("LARK_CHANNEL_CONFIG", str(profile_root / "lark-cli-source" / "config.json"))
    os.environ.setdefault("LARKSUITE_CLI_CONFIG_DIR", str(profile_root / "lark-cli"))


def request_json(url: str, method: str = "GET", timeout: int = 20) -> dict[str, Any]:
    request = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def login_xiaomi(base_url: str, timeout_seconds: int = 300) -> int:
    from mi_fitness_mcp.auth import save_mi_fitness_token
    from mi_fitness_mcp.security import load_api_key_secret

    try:
        session = request_json(f"{base_url.rstrip('/')}/api/auth/qr/start?region=cn", "POST")
    except OSError as exc:
        raise RuntimeError("Xiaomi login API is unavailable; start the local mi-fitness API first") from exc
    webbrowser.open(session["login_url"])
    print("xiaomi_login_opened_in_local_browser", flush=True)
    token = urllib.parse.quote(session["qr_token"], safe="")
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        time.sleep(3)
        result = request_json(f"{base_url.rstrip('/')}/api/auth/qr/poll?token={token}", timeout=90)
        status = result.get("status")
        if status == "confirmed":
            pass_token = load_api_key_secret(result["api_key"])
            if not pass_token:
                raise RuntimeError("Xiaomi did not return a reusable passToken")
            save_mi_fitness_token(str(result["user_id"]), pass_token)
            print("xiaomi_credentials_saved")
            return 0
        if status not in {"waiting", "pending", "scanned"}:
            raise RuntimeError(f"Xiaomi login status: {status}")
    raise TimeoutError("Xiaomi login timed out")


def find_messages(value: Any, wanted: set[str]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            item_id = item.get("message_id") or item.get("messageId") or item.get("id")
            if item_id in wanted:
                found[item_id] = item
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return found


def unique_tokens(value: Any) -> list[str]:
    text = json.dumps(value, ensure_ascii=False)
    return list(dict.fromkeys(TOKEN_RE.findall(text) + SEARCH_KEY_RE.findall(text)))


def import_xunji_keys(chat_id: str, mappings: dict[str, str], start: str, inspect: bool = False) -> int:
    if not chat_id or not mappings:
        raise ValueError("chat ID and message mappings are required")
    ensure_lark_channel_env()
    config = load_config()
    command = command_prefix(config["lark_cli"]) + [
        "im", "+chat-messages-list", "--as", "bot", "--chat-id", chat_id,
        "--start", start, "--order", "asc", "--page-all", "--page-limit", "40",
        "--no-reactions", "--json",
    ]
    result = run_process(command, check=True, capture_output=True, text=True, encoding="utf-8")
    messages = find_messages(json.loads(result.stdout), set(mappings.values()))
    extracted: dict[str, str] = {}
    for name, message_id in mappings.items():
        tokens = unique_tokens(messages.get(message_id, {}))
        if name == "diet":
            prefixed = [token for token in tokens if token.startswith("xj")]
            search = [token for token in tokens if re.fullmatch(r"[a-f0-9]{32,}", token)]
            if len(prefixed) != 1 or len(search) != 1:
                raise RuntimeError("diet mapping must contain one diet key and one search key")
            extracted["xunji_diet_key"], extracted["xunji_food_search_key"] = prefixed[0], search[0]
        elif len(tokens) == 1:
            extracted[name] = tokens[0]
        else:
            raise RuntimeError(f"{name}: expected one key, found {len(tokens)}")
    if not inspect:
        for name, token_value in extracted.items():
            secret_set(name, token_value)
    action = "found" if inspect else "stored"
    print(json.dumps({"action": action, "count": len(extracted), "keys": sorted(extracted)}, ensure_ascii=False))
    return 0


def report_card(
    title: str,
    lines: list[str],
    template: str = "blue",
    daily_progress: list[dict[str, Any]] | None = None,
    subtitle: str | None = None,
    resend_date: date | None = None,
) -> dict[str, Any]:
    parsed = {line.split("：", 1)[0]: line.split("：", 1)[1] for line in lines if "：" in line}
    elements: list[dict[str, Any]] = []
    if daily_progress:
        chart = {
            "tag": "chart",
            "chart_spec": {
                "type": "bar",
                "direction": "horizontal",
                "data": {"values": daily_progress},
                "xField": "progress",
                "yField": "metric",
                "seriesField": "metric",
                "color": ["#FA114F", "#92E82A", "#00D9F5"],
                "barWidth": 12,
                "bar": {"style": {"cornerRadius": 6}},
                "label": {"visible": True, "position": "inside-left", "formatter": "{detail}", "style": {"fontSize": 9}},
                "axes": [{"orient": "bottom", "min": 0, "max": 100, "visible": False}, {"orient": "left", "label": {"visible": True}}],
            },
            "height": "88px",
            "preview": False,
        }
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [{"tag": "column", "width": "weighted", "weight": 1, "elements": [chart]}],
                "margin": "0px 0px 4px 0px",
            }
        )
    recovery = [] if daily_progress else [(label, parsed[label]) for label in ("睡眠", "静息心率") if label in parsed]
    if recovery:
        columns = [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "background_style": "grey-50",
                "padding": "8px",
                "vertical_spacing": "2px",
                "elements": [
                    {"tag": "markdown", "content": f"**{value}**", "text_align": "center"},
                    {"tag": "markdown", "content": f"<font color='grey'>{label}</font>", "text_align": "center", "text_size": "notation"},
                ],
            }
            for label, value in recovery
        ]
        elements.append({"tag": "column_set", "flex_mode": "none", "horizontal_spacing": "8px", "columns": columns, "margin": "0px 0px 8px 0px"})
    body_detail, body_analysis = parsed.get("身体变化"), parsed.get("身体分析")
    if body_detail:
        content = f"**身体变化**\n{body_detail}"
        if body_analysis:
            content += f"\n<font color='grey'>{body_analysis}</font>"
        elements.append({"tag": "column_set", "flex_mode": "none", "columns": [{"tag": "column", "width": "weighted", "weight": 1, "background_style": "green-50", "padding": "8px", "elements": [{"tag": "markdown", "content": content}]}], "margin": "0px 0px 4px 0px"})
    plan = parsed.get("今日安排") or parsed.get("今日训练")
    training = parsed.get("训练") or parsed.get("昨日运动")
    yesterday = parsed.get("昨日完成")
    if plan or training or yesterday:
        content = "**训练**"
        if yesterday:
            content += f"\n<font color='grey'>昨日：{yesterday}</font>"
        if training:
            content += f"\n{training}"
        if plan:
            content += f"\n今日：{plan}"
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [{"tag": "column", "width": "weighted", "weight": 1, "background_style": "blue-50", "padding": "8px", "elements": [{"tag": "markdown", "content": content}]}],
                "margin": "0px 0px 4px 0px",
            }
        )
    weekly_overview = [(label, parsed[label]) for label in ("活动", "恢复", "营养") if label in parsed]
    if weekly_overview:
        content = "**本周概览**\n" + "\n".join(f"{label}：{value}" for label, value in weekly_overview)
        elements.append({"tag": "column_set", "flex_mode": "none", "columns": [{"tag": "column", "width": "weighted", "weight": 1, "background_style": "grey-50", "padding": "8px", "elements": [{"tag": "markdown", "content": content}]}], "margin": "0px 0px 4px 0px"})
    diet = [(label, parsed[label]) for label in ("饮食热量", "蛋白质", "碳水", "脂肪") if label in parsed]
    if diet:
        columns = [
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "background_style": "grey-50",
                "padding": "8px",
                "vertical_spacing": "2px",
                "elements": [
                    {"tag": "markdown", "content": f"**{value}**", "text_align": "center"},
                    {"tag": "markdown", "content": f"<font color='grey'>{label}</font>", "text_align": "center", "text_size": "notation"},
                ],
            }
            for label, value in diet
        ]
        elements.append({"tag": "column_set", "flex_mode": "none", "horizontal_spacing": "4px", "columns": columns, "margin": "0px 0px 4px 0px"})
    next_week, template_decision = parsed.get("下周训练"), parsed.get("模板判断") or parsed.get("模板建议")
    if next_week or template_decision:
        content = "**下周执行方案**"
        if next_week:
            content += f"\n{next_week}"
        if template_decision:
            content += f"\n<font color='grey'>模板：{template_decision}</font>"
        elements.append({"tag": "column_set", "flex_mode": "none", "columns": [{"tag": "column", "width": "weighted", "weight": 1, "background_style": "green-50", "padding": "8px", "elements": [{"tag": "markdown", "content": content}]}], "margin": "0px 0px 4px 0px"})
    shown_labels = {"周期", "活动", "恢复", "营养", "活动热量", "步数", "距离", "睡眠", "静息心率", "心率区间", "身体变化", "身体分析", "训练", "昨日运动", "昨日完成", "今日训练", "今日安排", "饮食热量", "蛋白质", "碳水", "脂肪", "下周训练", "模板判断", "模板建议", "教练建议", "教练分析"}
    remaining = [line for line in lines if line.split("：", 1)[0] not in shown_labels]
    advice = parsed.get("教练建议") or parsed.get("教练分析")
    if advice:
        status = "" if not remaining else "\n" + "\n".join(f"<font color='red'>{line}</font>" for line in remaining)
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [{"tag": "column", "width": "weighted", "weight": 1, "background_style": "blue-50", "padding": "8px", "elements": [{"tag": "markdown", "content": f"**教练建议**\n{advice}{status}"}]}],
            }
        )
    elif remaining:
        elements.append(
            {
                "tag": "markdown",
                "content": "\n".join(f"<font color='grey'>{line}</font>" for line in remaining),
                "text_size": "notation",
            }
        )
    if not elements:
        elements.append({"tag": "markdown", "content": "\n".join(f"- {line}" for line in lines)})
    if resend_date:
        elements.append(
            {
                "tag": "button",
                "type": "primary_filled",
                "width": "fill",
                "text": {"tag": "plain_text", "content": "同步后重发日报"},
                "behaviors": [
                    {"type": "callback", "value": {"cmd": f"bodycoach.resend.{resend_date:%Y%m%d}"}}
                ],
            }
        )
    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": title},
        "template": template,
        "icon": {"tag": "standard_icon", "token": "calendar_colorful"},
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle}
    return {
        "schema": "2.0",
        "config": {"width_mode": "default", "summary": {"content": title}},
        "header": header,
        "body": {"direction": "vertical", "padding": "8px 12px 8px 12px", "vertical_spacing": "4px", "elements": elements},
    }


def stable_training_templates() -> dict[str, list[str]]:
    return {
        "胸": ["器械推胸3×8–12", "杠铃卧推3×8–10", "上斜推胸3×10–12", "辅助双杠3×8–12", "飞鸟3×12–15", "过头臂屈伸3×10–12"],
        "肩": ["器械推肩3×8–12", "直立划船3×10–12", "反向飞鸟3×12–15", "面拉3×12–15"],
        "背加臂": ["辅助引体3×6–10", "宽距下拉3×10–12", "坐姿划船3×10–12", "弯举3×10–12"],
        "腿": ["倒蹬3×10–12", "腿屈伸3×10–12", "坐姿腿弯举3×10–12", "髋内收3×12–15", "提踵3×12–15"],
    }


SPLIT_ORDER = ("腿", "肩", "胸", "背加臂")


def strength_template_plan(split: str) -> dict[str, Any]:
    templates = stable_training_templates()
    selected = split if split in templates else SPLIT_ORDER[0]
    warmups = {
        "胸": ["肩环绕10次/方向", "弹力带外旋12–15次", "弹力带拉开12–15次", "轻松俯卧撑8–10次×1–2组"],
        "肩": ["肩环绕10次/方向", "墙面滑动10次", "弹力带拉开12–15次", "弹力带外旋12–15次"],
        "背加臂": ["肩胛下沉与后缩10次", "弹力带划船12–15次", "弹力带直臂下压12–15次", "弹力带弯举和臂屈伸各10次"],
        "腿": ["髋膝踝活动各10次", "自重深蹲10次", "臀桥12次", "徒手髋铰链10次"],
    }
    return {
        "name": "背" if selected == "背加臂" else selected,
        "warmup": warmups[selected],
        "items": templates[selected],
        "intensity": "RPE 6–7",
        "cardio": "跑步机或爬楼机30–90分钟",
    }


def initial_week_plan() -> dict[str, dict[str, Any]]:
    return {
        "周四": {"name": "胸背课（全身特训参考）", "items": ["如参加则按课程训练"]},
        "周六": {"name": "游泳（有氧参考）", "items": ["如训练可选轻中强度游泳"]},
        "周日": {"name": "BODY PUMP（全身特训参考）", "items": ["如参加则按课程训练"]},
    }


def _movement_names(train: dict[str, Any]) -> list[str]:
    moves = next((train[key] for key in ("moves", "movements", "actions") if isinstance(train.get(key), list)), [])
    return [str(move[key]).strip() for move in moves if isinstance(move, dict) for key in ("name", "movementName", "title") if move.get(key)]


def _is_fixed_activity(train: dict[str, Any]) -> bool:
    title = next((str(train[key]) for key in ("name", "trainName", "title") if train.get(key)), "")
    normalized = title.upper().replace(" ", "")
    return any(marker in normalized for marker in ("BODYPUMP", "游泳", "胸背课", "胸背训练课"))


def classify_training_split(train: dict[str, Any]) -> str | None:
    if _is_fixed_activity(train):
        return None
    names = _movement_names(train)
    scores: dict[str, int] = {}
    for split, items in stable_training_templates().items():
        bases = [re.split(r"\d+×", item, maxsplit=1)[0] for item in items]
        scores[split] = sum(1 for name in names for base in bases if base in name or name in base)
    best = max(scores, key=scores.get)
    if scores[best] > 0:
        return best
    title = next((str(train[key]) for key in ("name", "trainName", "title") if train.get(key)), "")
    if "腿" in title:
        return "腿"
    if "肩" in title:
        return "肩"
    if "胸" in title and "背" not in title:
        return "胸"
    if "背" in title or "臂" in title:
        return "背加臂"
    return None


def training_plan_brief(plan: dict[str, Any], include_warmup: bool = True) -> str:
    parts = [str(plan.get("name", "训练"))]
    if include_warmup and plan.get("warmup"):
        parts.append("热身：" + "、".join(str(item) for item in plan["warmup"]))
    parts.extend(str(item) for item in plan.get("items", [])[:3])
    if plan.get("cardio"):
        parts.append("练后有氧：" + str(plan["cardio"]))
    return "；".join(parts)


def weekly_template_context() -> str:
    return "现有模板库：" + "、".join(stable_training_templates()) + "；仅供动作选择，不设滚动顺序"


def split_weekly_advice(value: str) -> tuple[str, str]:
    marker = re.search(r"模板(?:判断|建议)：", value)
    if marker:
        analysis = value[:marker.start()].strip(" ；")
        decision = value[marker.end():].strip(" ；")
        if decision:
            if decision.startswith("保持当前模板"):
                decision = decision.replace("保持当前模板", "保持现有模板库", 1)
            return analysis, decision
    fallback = "保持现有模板库；本周缺少连续负荷、完成次数和RPE证据，先按下周建议训练并完整记录后再判断"
    return value, fallback


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(STATE_PATH)
    try:
        conn.execute("create table if not exists meta (key text primary key, value text not null)")
        conn.execute("create table if not exists writes (request_id text primary key, status text not null, response text)")
        conn.execute(
            """create table if not exists knowledge_entries (
                id text primary key, record_date text not null, category text not null,
                title text not null, tags_json text not null, body_json text not null,
                source_hashes_json text not null, created_at text not null
            )"""
        )
        conn.execute(
            """create table if not exists knowledge_metrics (
                entry_id text not null, name text not null, value real, value_text text,
                unit text not null, reference_range text, abnormal text, page integer,
                primary key(entry_id, name, unit),
                foreign key(entry_id) references knowledge_entries(id)
            )"""
        )
        conn.execute(
            """create table if not exists knowledge_sources (
                sha256 text primary key, stored_name text not null, original_name text not null,
                size_bytes integer not null, added_at text not null
            )"""
        )
        conn.execute("create index if not exists knowledge_entries_category_date on knowledge_entries(category, record_date desc)")
        conn.execute("create index if not exists knowledge_metrics_name on knowledge_metrics(name, unit)")
        conn.commit()
        with conn:
            yield conn
    finally:
        conn.close()


def migrate_legacy(legacy_root: Path) -> dict[str, int]:
    counts = {"config": 0, "meta": 0, "writes": 0}
    config_path = legacy_root / "config.json"
    legacy_config: dict[str, Any] | None = None
    if config_path.is_file():
        loaded = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("legacy config must be a JSON object")
        legacy_config = loaded

    legacy_db = legacy_root / "data" / "state.db"
    with db() as destination:
        if legacy_db.is_file():
            with closing(sqlite3.connect(legacy_db)) as source:
                tables = {row[0] for row in source.execute("select name from sqlite_master where type='table'")}
                if "meta" in tables:
                    for key, value in source.execute("select key,value from meta"):
                        if destination.execute("insert or ignore into meta(key,value) values(?,?)", (key, value)).rowcount:
                            counts["meta"] += 1
                if "writes" in tables:
                    for row in source.execute("select request_id,status,response from writes"):
                        if destination.execute("insert or ignore into writes(request_id,status,response) values(?,?,?)", row).rowcount:
                            counts["writes"] += 1
        if legacy_config is not None:
            row = destination.execute("select value from meta where key='config'").fetchone()
            current = json.loads(row[0]) if row else {}
            merged = {**legacy_config, **current}
            encoded = json.dumps(merged, ensure_ascii=False, sort_keys=True)
            if not row or row[0] != encoded:
                destination.execute(
                    "insert into meta(key,value) values('config',?) on conflict(key) do update set value=excluded.value",
                    (encoded,),
                )
                counts["config"] = 1
    return counts


def meta_get(key: str) -> str | None:
    with db() as conn:
        row = conn.execute("select value from meta where key=?", (key,)).fetchone()
    return row[0] if row else None


def meta_set(key: str, value: str) -> None:
    with db() as conn:
        conn.execute("insert into meta(key,value) values(?,?) on conflict(key) do update set value=excluded.value", (key, value))


def _json_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text_list(value: Any) -> list[str]:
    return [str(item).strip() for item in _json_list(value) if str(item).strip()]


def _safe_source_name(name: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "-", Path(name).name).strip("-.")
    return cleaned[:100] or "source"


def _hash_named_source(name: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{32,}", Path(name).stem, re.IGNORECASE))


def _knowledge_source_name(original_name: str, title: str, record_date: str, digest: str) -> str:
    original = Path(original_name)
    readable_stem = title if _hash_named_source(original_name) else original.stem
    return f"{record_date}-{_safe_source_name(readable_stem)}-{digest[:10]}{original.suffix.lower()}"


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _store_knowledge_source(path: Path, record_date: str, title: str) -> dict[str, Any]:
    source = path.expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"knowledge source not found: {source}")
    digest = _file_sha256(source)
    desired_name = _knowledge_source_name(source.name, title, record_date, digest)
    with db() as conn:
        existing = conn.execute(
            "select stored_name,original_name,size_bytes from knowledge_sources where sha256=?", (digest,)
        ).fetchone()
    if existing:
        if re.search(r"(?i)(?:^|[-_])[0-9a-f]{32,}(?:[-_.]|$)", existing[0]):
            old_path, new_path = KNOWLEDGE_SOURCES_DIR / existing[0], KNOWLEDGE_SOURCES_DIR / desired_name
            if old_path.is_file() and old_path != new_path and not new_path.exists():
                old_path.rename(new_path)
            if new_path.is_file():
                with db() as conn:
                    conn.execute("update knowledge_sources set stored_name=? where sha256=?", (desired_name, digest))
                existing = (desired_name, existing[1], existing[2])
        return {"sha256": digest, "stored_name": existing[0], "original_name": existing[1], "size_bytes": existing[2]}
    KNOWLEDGE_SOURCES_DIR.mkdir(parents=True, exist_ok=True)
    stored_name = desired_name
    destination = KNOWLEDGE_SOURCES_DIR / stored_name
    if source != destination.resolve():
        shutil.copy2(source, destination)
    with db() as conn:
        conn.execute(
            "insert or ignore into knowledge_sources(sha256,stored_name,original_name,size_bytes,added_at) values(?,?,?,?,?)",
            (digest, stored_name, source.name, source.stat().st_size, datetime.now().astimezone().isoformat(timespec="seconds")),
        )
    return {"sha256": digest, "stored_name": stored_name, "original_name": source.name, "size_bytes": source.stat().st_size}


def _metric_value(metric: dict[str, Any]) -> tuple[float | None, str]:
    raw = metric.get("value")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw), str(raw)
    text = str(raw or "").strip()
    try:
        return float(text), text
    except ValueError:
        return None, text


def _automatic_metric_comparisons(conn: sqlite3.Connection, metrics: list[dict[str, Any]]) -> list[str]:
    comparisons: list[str] = []
    for metric in metrics:
        name, unit = str(metric.get("name", "")).strip(), str(metric.get("unit", "")).strip()
        value, _ = _metric_value(metric)
        if not name or value is None:
            continue
        prior = conn.execute(
            """select m.value,e.record_date from knowledge_metrics m
               join knowledge_entries e on e.id=m.entry_id
               where lower(m.name)=lower(?) and m.unit=? and m.value is not null
               order by e.record_date desc,e.created_at desc limit 1""",
            (name, unit),
        ).fetchone()
        if prior:
            delta = value - float(prior[0])
            sign = "+" if delta > 0 else ""
            suffix = f" {unit}" if unit else ""
            comparisons.append(f"{name}：{prior[0]:g} → {value:g}{suffix}（{sign}{delta:g}，上次 {prior[1]}）")
    return comparisons


def _markdown_cell(value: Any) -> str:
    return _markdown_text(value).replace("|", "\\|").replace("\n", " ")


def _markdown_text(value: Any) -> str:
    text = str("—" if value is None or value == "" else value).replace("\\", "\\\\").replace("\n", " ")
    for character in ("`", "*", "_", "[", "]", "$", "~", "<"):
        text = text.replace(character, "\\" + character)
    return text


def _markdown_link(label: str, value: str) -> str:
    url = value.strip()
    return f"[{_markdown_text(label)}]({url})" if re.fullmatch(r"https?://[^\s]+", url) else _markdown_text(value)


def render_knowledge_document() -> Path:
    KNOWLEDGE_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        rows = conn.execute(
            "select id,record_date,category,title,tags_json,body_json,source_hashes_json,created_at "
            "from knowledge_entries order by record_date desc,created_at desc"
        ).fetchall()
        categories = conn.execute(
            "select category,count(*),max(record_date) from knowledge_entries group by category order by max(record_date) desc"
        ).fetchall()
        source_lookup = {
            row[0]: {"stored_name": row[1], "original_name": row[2]}
            for row in conn.execute("select sha256,stored_name,original_name from knowledge_sources")
        }
        metric_rows = conn.execute(
            "select entry_id,name,value,value_text,unit,reference_range,abnormal,page from knowledge_metrics"
        ).fetchall()
    metrics_by_entry: dict[str, list[tuple[Any, ...]]] = {}
    for metric in metric_rows:
        metrics_by_entry.setdefault(metric[0], []).append(metric[1:])
    current: dict[str, str] = {}
    for row in reversed(rows):
        body = json.loads(row[5])
        if isinstance(body.get("current"), dict):
            for key, value in body["current"].items():
                if value in (None, ""):
                    current.pop(str(key), None)
                else:
                    current[str(key)] = str(value)
    manual_document = meta_get("training_manual_lark_doc")
    lines = [
        "# 个人身体知识库",
        "",
        "> 本文档由 Body Fitness Coach 维护。本地版本是主记录；飞书文档是便于查看的单向镜像。原始报告和图片仅保存在本机。",
        "",
    ]
    if manual_document:
        lines.extend(["## 常用入口", "", f"- **个人力量训练手册**：{_markdown_link('打开飞书文档', manual_document)}", ""])
    lines.extend(["## 当前概况", ""])
    if current:
        lines.extend(f"- **{_markdown_text(key)}**：{_markdown_text(value)}" for key, value in current.items())
    else:
        lines.append("- 暂无已确认的当前状态；历史记录仍保留在下方。")
    lines.extend(["", "## 分类索引", ""])
    if categories:
        lines.extend(f"- **{_markdown_text(category)}**：{count} 条，最近更新 {latest}" for category, count, latest in categories)
    else:
        lines.append("- 暂无记录；分类会根据实际资料动态创建。")
    lines.extend(["", "## 历史记录", ""])
    if not rows:
        lines.append("暂无记录。")
    for entry_id, record_date, category, title, tags_json, body_json, source_hashes_json, _ in rows:
        tags, body, source_hashes = json.loads(tags_json), json.loads(body_json), json.loads(source_hashes_json)
        lines.extend([f"### {record_date}｜{_markdown_text(category)}｜{_markdown_text(title)}", ""])
        if tags:
            lines.extend(["**标签**：" + "、".join(_markdown_text(item) for item in tags), ""])
        sections = (
            ("本次事实", "facts"),
            ("与历史对比", "comparison"),
            ("分析", "analysis"),
            ("不确定项与待复核", "uncertainty"),
        )
        for heading, key in sections:
            values = _text_list(body.get(key))
            if values:
                lines.extend([f"#### {heading}", "", *[f"- {_markdown_text(value)}" for value in values], ""])
        metrics = metrics_by_entry.get(entry_id, [])
        if metrics:
            lines.extend(["#### 结构化指标", "", "| 指标 | 结果 | 单位 | 参考范围 | 标记 | 页码 |", "| --- | ---: | --- | --- | --- | ---: |"])
            for name, value, value_text, unit, reference_range, abnormal, page in metrics:
                shown = f"{value:g}" if value is not None else value_text
                lines.append("| " + " | ".join(_markdown_cell(item) for item in (name, shown, unit, reference_range, abnormal, page)) + " |")
            lines.append("")
        if source_hashes:
            labels = [
                source_lookup[item]["stored_name"] if _hash_named_source(source_lookup[item]["original_name"]) else source_lookup[item]["original_name"]
                for item in source_hashes if item in source_lookup
            ]
            coverage = body.get("pages_processed")
            page_count = body.get("page_count")
            detail = "、".join(labels) or "本地原件"
            if page_count:
                detail += f"；共 {page_count} 页"
            if coverage:
                detail += "；已处理页：" + ",".join(str(item) for item in coverage)
            lines.extend([f"**本地来源**：{_markdown_text(detail)}", ""])
        lines.extend([f"<!-- entry:{entry_id} -->", "", "---", ""])
    KNOWLEDGE_PATH.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return KNOWLEDGE_PATH


def knowledge_search(query: str = "", category: str = "", limit: int = 10) -> list[dict[str, Any]]:
    clauses, parameters = [], []
    if category:
        clauses.append("category=?")
        parameters.append(category)
    if query:
        clauses.append("(title like ? or category like ? or tags_json like ? or body_json like ? or id in (select entry_id from knowledge_metrics where name like ? or value_text like ?))")
        pattern = f"%{query}%"
        parameters.extend([pattern] * 6)
    where = " where " + " and ".join(clauses) if clauses else ""
    with db() as conn:
        rows = conn.execute(
            "select id,record_date,category,title,tags_json,body_json from knowledge_entries" + where +
            " order by record_date desc,created_at desc limit ?",
            (*parameters, max(1, min(limit, 100))),
        ).fetchall()
        result = []
        for row in rows:
            metrics = [
                {"name": item[0], "value": item[1] if item[1] is not None else item[2], "unit": item[3], "reference_range": item[4], "abnormal": item[5], "page": item[6]}
                for item in conn.execute(
                    "select name,value,value_text,unit,reference_range,abnormal,page from knowledge_metrics where entry_id=? order by name", (row[0],)
                )
            ]
            result.append({"id": row[0], "record_date": row[1], "category": row[2], "title": row[3], "tags": json.loads(row[4]), **json.loads(row[5]), "metrics": metrics})
    return result


def _find_document_reference(value: Any) -> str | None:
    if isinstance(value, dict):
        for key in ("url", "document_url", "document_id", "document_token", "token"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        for candidate in value.values():
            found = _find_document_reference(candidate)
            if found:
                return found
    if isinstance(value, list):
        for candidate in value:
            found = _find_document_reference(candidate)
            if found:
                return found
    return None


def sync_knowledge_document(create: bool = False, force: bool = False) -> dict[str, Any]:
    render_knowledge_document()
    config = load_config()
    ensure_lark_channel_env()
    document = meta_get("knowledge_lark_doc")
    digest = _file_sha256(KNOWLEDGE_PATH)
    if document and not force and meta_get("knowledge_lark_hash") == digest:
        return {"status": "unchanged", "document": document}
    base = command_prefix(config["lark_cli"]) + ["docs"]
    if not document and not create:
        meta_set("knowledge_sync_status", "pending:not_configured")
        return {"status": "pending", "reason": "not_configured"}
    try:
        if not document:
            command = base + [
                "+create", "--as", "user", "--title", "个人身体知识库", "--content", "@./" + KNOWLEDGE_PATH.name,
                "--doc-format", "markdown", "--parent-position", "my_library",
            ]
            completed = run_process(command, cwd=KNOWLEDGE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
            if completed.returncode != 0:
                raise RuntimeError(completed.stderr.strip() or completed.stdout.strip() or "document creation failed")
            response = json.loads(completed.stdout)
            if response.get("ok") is False:
                raise RuntimeError("document creation was rejected")
            document = _find_document_reference(response)
            if not document:
                raise RuntimeError("document created but its token was not returned")
            meta_set("knowledge_lark_doc", document)
        else:
            command = base + [
                "+update", "--as", "user", "--doc", document, "--command", "overwrite", "--content", "@./" + KNOWLEDGE_PATH.name,
                "--doc-format", "markdown", "--revision-id", "-1",
            ]
            completed = run_process(command, cwd=KNOWLEDGE_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
            if completed.returncode != 0:
                raise RuntimeError(completed.stderr.strip() or completed.stdout.strip() or "document update failed")
            response = json.loads(completed.stdout)
            result = response.get("data", {}).get("result")
            if response.get("ok") is False or result not in (None, "success"):
                raise RuntimeError(f"document update result: {result or 'failed'}")
        meta_set("knowledge_lark_hash", digest)
        meta_set("knowledge_sync_status", "ok")
        return {"status": "ok", "document": document}
    except Exception as exc:
        reason = re.sub(r"\s+", " ", str(exc)).strip()[:240] or type(exc).__name__
        meta_set("knowledge_sync_status", "pending:" + reason)
        return {"status": "pending", "reason": reason}


def add_knowledge(path: Path, source_id: str, extra_sources: list[Path], no_sync: bool = False) -> int:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("knowledge JSON must be an object")
    record_date = str(payload.get("record_date") or date.today().isoformat())
    date.fromisoformat(record_date)
    title, category = str(payload.get("title", "")).strip(), str(payload.get("category", "")).strip()
    if not title or not category:
        raise ValueError("knowledge title and category are required")
    tags = list(dict.fromkeys(_text_list(payload.get("tags"))))
    metrics = [item for item in _json_list(payload.get("metrics")) if isinstance(item, dict) and str(item.get("name", "")).strip()]
    body = {
        "facts": _text_list(payload.get("facts")),
        "comparison": _text_list(payload.get("comparison")),
        "analysis": _text_list(payload.get("analysis")),
        "uncertainty": _text_list(payload.get("uncertainty")),
        "current": payload.get("current") if isinstance(payload.get("current"), dict) else {},
        "page_count": payload.get("page_count"),
        "pages_processed": _json_list(payload.get("pages_processed")),
    }
    if not any((body["facts"], body["analysis"], metrics)):
        raise ValueError("knowledge entry needs facts, analysis, or metrics")
    raw_sources = [Path(item) for item in _text_list(payload.get("source_files"))] + extra_sources
    source_records = [_store_knowledge_source(item, record_date, title) for item in raw_sources]
    source_hashes = list(dict.fromkeys(item["sha256"] for item in source_records))
    stable_payload = {**payload, "source_files": source_hashes}
    entry_id = request_id("knowledge", source_id, stable_payload)
    with db() as conn:
        if conn.execute("select 1 from knowledge_entries where id=?", (entry_id,)).fetchone():
            render_knowledge_document()
            print(json.dumps({"status": "duplicate", "id": entry_id, "path": str(KNOWLEDGE_PATH)}, ensure_ascii=False))
            return 0
        automatic = _automatic_metric_comparisons(conn, metrics)
        body["comparison"] = list(dict.fromkeys(body["comparison"] + automatic))
        created_at = datetime.now().astimezone().isoformat(timespec="seconds")
        conn.execute(
            "insert into knowledge_entries(id,record_date,category,title,tags_json,body_json,source_hashes_json,created_at) values(?,?,?,?,?,?,?,?)",
            (entry_id, record_date, category, title, json.dumps(tags, ensure_ascii=False), json.dumps(body, ensure_ascii=False), json.dumps(source_hashes), created_at),
        )
        for metric in metrics:
            value, value_text = _metric_value(metric)
            conn.execute(
                "insert into knowledge_metrics(entry_id,name,value,value_text,unit,reference_range,abnormal,page) values(?,?,?,?,?,?,?,?)",
                (entry_id, str(metric["name"]).strip(), value, value_text, str(metric.get("unit", "")).strip(), str(metric.get("reference_range", "")).strip(), str(metric.get("abnormal", "")).strip(), metric.get("page")),
            )
    render_knowledge_document()
    sync = {"status": "skipped"} if no_sync else sync_knowledge_document()
    print(json.dumps({"status": "added", "id": entry_id, "path": str(KNOWLEDGE_PATH), "sources": len(source_hashes), "sync": sync}, ensure_ascii=False))
    return 0


def knowledge_status() -> dict[str, Any]:
    render_knowledge_document()
    with db() as conn:
        count = conn.execute("select count(*) from knowledge_entries").fetchone()[0]
        categories = [dict(category=row[0], count=row[1]) for row in conn.execute("select category,count(*) from knowledge_entries group by category order by category")]
    return {
        "path": str(KNOWLEDGE_PATH),
        "entries": count,
        "categories": categories,
        "lark_document": meta_get("knowledge_lark_doc") or "",
        "training_manual_lark_document": meta_get("training_manual_lark_doc") or "",
        "sync_status": meta_get("knowledge_sync_status") or "not_configured",
    }


def secret_get(name: str) -> str | None:
    try:
        import keyring

        return keyring.get_password(KEYRING_SERVICE, name)
    except Exception:
        return None


def secret_set(name: str, value: str) -> None:
    import keyring

    keyring.set_password(KEYRING_SERVICE, name, value)


def post_json(url: str, payload: dict[str, Any], secret_name: str, timeout: int = 30) -> dict[str, Any]:
    key = secret_get(secret_name)
    if not key:
        raise RuntimeError(f"missing secret: {secret_name}")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
            "User-Agent": "body-coach/1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            if response.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        safe = exc.read(300).decode("utf-8", "replace")
        raise RuntimeError(f"HTTP {exc.code}: {safe}") from None


def _tool_json(result: Any) -> dict[str, Any]:
    for item in getattr(result, "content", []):
        text = getattr(item, "text", None)
        if text:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"text": text}
    return {}


async def _mi_query(config: dict[str, Any], start: date, end: date) -> dict[str, Any]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=config["mi_cli"], args=["serve"])
    result: dict[str, Any] = {}
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            args = {"start_date": start.isoformat(), "end_date": end.isoformat()}
            for name in ("get_daily_summary", "query_sleep", "query_heart_rate", "query_workouts"):
                try:
                    result[name] = _tool_json(await session.call_tool(name, args))
                except Exception as exc:
                    result[name] = {"error": type(exc).__name__}
    return result


def mi_snapshot(config: dict[str, Any], days: int = 7, end: date | None = None) -> dict[str, Any]:
    if not shutil.which(config["mi_cli"]):
        return {"status": "missing", "error": "mi-fitness-mcp 未安装"}
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    end = end or date.today()
    start = end - timedelta(days=days)
    sync = run_process([config["mi_cli"], "sync", "--start-date", start.isoformat(), "--end-date", end.isoformat()], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180, env=env)
    try:
        data = asyncio.run(_mi_query(config, start, end))
        return {"status": "ok" if sync.returncode == 0 else "partial", "data": data}
    except Exception as exc:
        return {"status": "error", "error": type(exc).__name__}


def xunji_food_query_payload(day: date) -> dict[str, Any]:
    # Xunji currently stores a configured target on older dated food rows while
    # newer API-created rows may expose zero limits. Keep a bounded target window.
    return {
        "start_date": (day - timedelta(days=XUNJI_TARGET_LOOKBACK_DAYS)).isoformat(),
        "end_date": day.isoformat(),
        "include_detail": True,
    }


def xunji_snapshot(day: date, weekly: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {}
    calls = [
        (
            "diet",
            "https://eatings.xunjiapp.cn/open/food/query_gzip",
            xunji_food_query_payload(day),
            "xunji_diet_key",
        ),
        (
            "body",
            "https://api.xunjiapp.cn/open/body/query_gzip",
            {"start_date": (day - timedelta(days=30)).isoformat(), "end_date": day.isoformat(), "include_latest": True, "include_records": True, "limit": 100, "offset": 0},
            "xunji_body_key",
        ),
    ]
    for name, url, payload, key in calls:
        try:
            result[name] = post_json(url, payload, key)
        except Exception as exc:
            result[name] = {"error": str(exc)}
    training = []
    for offset in range(14 if weekly else 7):
        target = day - timedelta(days=offset)
        try:
            training.append(
                post_json(
                    "https://trains.xunjiapp.cn/api_trains_for_llm_v2",
                    {"schema_version": "train_open_api_v2", "datestr": target.isoformat(), "include_full_data": True},
                    "xunji_train_key",
                )
            )
        except Exception as exc:
            training.append({"date": target.isoformat(), "error": str(exc)})
    result["training"] = training
    return result


def _walk_value(data: Any, names: set[str]) -> Any:
    if isinstance(data, dict):
        for key, value in data.items():
            if key.lower() in names and not isinstance(value, (dict, list)):
                return value
        for value in data.values():
            found = _walk_value(value, names)
            if found is not None:
                return found
    elif isinstance(data, list):
        for value in data:
            found = _walk_value(value, names)
            if found is not None:
                return found
    return None


def compact_data(data: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "..."
    if isinstance(data, dict):
        return {k: compact_data(v, depth + 1) for k, v in list(data.items())[:20] if "token" not in k.lower() and "key" not in k.lower()}
    if isinstance(data, list):
        return [compact_data(v, depth + 1) for v in data[:8]]
    if isinstance(data, str):
        return data[:300]
    return data


def sleep_asleep_minutes(sleep: dict[str, Any]) -> float | None:
    """Return actual sleep time without trusting contradictory Xiaomi stages."""
    stages = sleep.get("stages")
    if isinstance(stages, str):
        try:
            stages = json.loads(stages)
        except json.JSONDecodeError:
            stages = None
    if isinstance(stages, list):
        awake_seen = False
        asleep = 0.0
        stage_awake = 0.0
        for stage in stages:
            if not isinstance(stage, dict) or not isinstance(stage.get("minutes"), (int, float)):
                continue
            if str(stage.get("stage", "")).lower() == "awake":
                awake_seen = True
                stage_awake += float(stage["minutes"])
            else:
                asleep += float(stage["minutes"])
        if awake_seen and asleep > 0:
            duration = sleep.get("duration_minutes")
            summary_asleep = sleep.get("time_asleep_minutes")
            summary_awake = sleep.get("time_awake_minutes")
            if all(isinstance(value, (int, float)) for value in (duration, summary_asleep, summary_awake)):
                summary_matches_duration = abs(float(summary_asleep) + float(summary_awake) - float(duration)) <= 5
                if summary_matches_duration and abs(stage_awake - float(summary_awake)) > 5:
                    return float(summary_asleep)
            return asleep
    duration, awake = sleep.get("duration_minutes"), sleep.get("time_awake_minutes")
    if isinstance(duration, (int, float)) and isinstance(awake, (int, float)) and awake > 0:
        return max(float(duration) - float(awake), 0)
    value = sleep.get("time_asleep_minutes") or duration
    return float(value) if isinstance(value, (int, float)) else None


def _sleep_session(conn: sqlite3.Connection, day: date | None) -> sqlite3.Row | None:
    fields = "start_at,end_at,duration_minutes,time_asleep_minutes,time_awake_minutes,sleep_score,is_nap,stages"
    if day is None:
        return conn.execute(
            f"select {fields} from sleep_sessions where coalesce(is_nap,0)=0 order by end_at desc limit 1"
        ).fetchone()
    # A target day's overnight recovery must end the following morning. A
    # same-day fallback would reuse the previous night's session on the next report.
    return conn.execute(
        f"select {fields} from sleep_sessions "
        "where substr(end_at,1,10)=? and coalesce(is_nap,0)=0 "
        "order by case when stages like '%\"awake\"%' then 0 else 1 end, "
        "coalesce(time_asleep_minutes,duration_minutes) desc,end_at desc limit 1",
        ((day + timedelta(days=1)).isoformat(),),
    ).fetchone()


def mi_cache_overview(day: date | None = None) -> dict[str, Any]:
    try:
        local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
        database_path = local_app_data / "mi-fitness-mcp/mi-fitness-mcp/mi_fitness.db"
        with sqlite3.connect(database_path) as conn:
            conn.row_factory = sqlite3.Row
            if day is None:
                activity = conn.execute("select date,steps,distance_m,active_kcal,active_minutes from daily_activity order by date desc limit 1").fetchone()
                sleep = _sleep_session(conn, None)
                heart = conn.execute(
                    "select substr(timestamp,1,10) date,min(bpm) min_bpm,max(bpm) max_bpm,"
                    "max(case when lower(sample_type) like '%rest%' then bpm end) resting_bpm,max(timestamp) last_sample "
                    "from heart_rate_samples group by substr(timestamp,1,10) order by date desc limit 1"
                ).fetchone()
            else:
                day_text = day.isoformat()
                activity = conn.execute(
                    "select date,steps,distance_m,active_kcal,active_minutes from daily_activity where date=? limit 1",
                    (day_text,),
                ).fetchone()
                sleep = _sleep_session(conn, day)
                heart = conn.execute(
                    "select substr(timestamp,1,10) date,min(bpm) min_bpm,max(bpm) max_bpm,"
                    "max(case when lower(sample_type) like '%rest%' then bpm end) resting_bpm,max(timestamp) last_sample "
                    "from heart_rate_samples where substr(timestamp,1,10)=? group by substr(timestamp,1,10)",
                    (day_text,),
                ).fetchone()
            body = conn.execute(
                "select timestamp,weight_kg,bmi,body_fat_pct,basal_metabolism_kcal "
                "from body_measurements order by timestamp desc limit 1"
            ).fetchone()
        overview = {
            "activity": dict(activity) if activity else {},
            "sleep": dict(sleep) if sleep else {},
            "heart": dict(heart) if heart else {},
            "body": dict(body) if body else {},
        }
        if day and mi_day_incomplete(overview, day):
            overview["incomplete_last_sample"] = overview["heart"].get("last_sample")
            overview["activity"] = {}
            overview["heart"] = {}
        return overview
    except Exception:
        return {"activity": {}, "sleep": {}, "heart": {}, "body": {}}


def mi_body_history(limit: int = 2) -> list[dict[str, Any]]:
    try:
        local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
        database_path = local_app_data / "mi-fitness-mcp/mi-fitness-mcp/mi_fitness.db"
        with sqlite3.connect(database_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "select timestamp,weight_kg,bmi,body_fat_pct,muscle_mass_kg,basal_metabolism_kcal "
                "from body_measurements order by timestamp desc limit ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]
    except Exception:
        return []


def body_change_summary(records: list[dict[str, Any]], last_reported: str | None) -> dict[str, str] | None:
    if not records or records[0].get("timestamp") == last_reported:
        return None

    def normalized(record: dict[str, Any]) -> dict[str, Any]:
        values = dict(record)
        weight, muscle = values.get("weight_kg"), values.get("muscle_mass_kg")
        if isinstance(weight, (int, float)) and isinstance(muscle, (int, float)) and muscle > weight:
            values["muscle_rate_pct"] = muscle
            values["muscle_mass_kg"] = weight * muscle / 100
        elif isinstance(weight, (int, float)) and weight and isinstance(muscle, (int, float)):
            values["muscle_rate_pct"] = muscle / weight * 100
        return values

    latest = normalized(records[0])
    previous = normalized(records[1]) if len(records) > 1 else None
    timestamp = str(latest.get("timestamp", ""))
    measured = _record_date(timestamp)
    detail = [measured.isoformat() if measured else timestamp[:10]]
    fields = (("体重", "weight_kg", "kg"), ("BMI", "bmi", ""), ("体脂", "body_fat_pct", "%"))
    detail.extend(f"{label}{latest[key]:.1f}{unit}" for label, key, unit in fields if isinstance(latest.get(key), (int, float)))
    if isinstance(latest.get("muscle_mass_kg"), (int, float)):
        muscle = f"肌肉{latest['muscle_mass_kg']:.1f}kg"
        if isinstance(latest.get("muscle_rate_pct"), (int, float)):
            muscle += f" / 肌肉率{latest['muscle_rate_pct']:.1f}%"
        detail.append(muscle)
    if isinstance(latest.get("basal_metabolism_kcal"), (int, float)):
        detail.append(f"基础代谢{latest['basal_metabolism_kcal']:.0f}kcal")
    if not previous:
        analysis = "首次记录，暂无历史对比"
    else:
        deltas = []
        for label, key, unit in (("体重", "weight_kg", "kg"), ("BMI", "bmi", ""), ("体脂", "body_fat_pct", "个百分点"), ("肌肉", "muscle_mass_kg", "kg")):
            if isinstance(latest.get(key), (int, float)) and isinstance(previous.get(key), (int, float)):
                deltas.append(f"{label}{latest[key] - previous[key]:+.1f}{unit}")
        analysis = "较上次：" + "、".join(deltas) + "；单次波动仅供参考"
    return {"timestamp": timestamp, "detail": " · ".join(detail), "analysis": analysis}


def body_aware_advice(advice: str, body_change: dict[str, str] | None) -> str:
    if not body_change:
        return advice
    return f"身体评价：{body_change['analysis']}；{advice}"


def _record_date(value: Any) -> date | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone().date() if parsed.tzinfo else parsed.date()
    except (TypeError, ValueError):
        return None


def _clock(value: Any) -> str:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo:
            parsed = parsed.astimezone()
        return parsed.strftime("%H:%M")
    except (TypeError, ValueError):
        return ""


def mi_day_incomplete(overview: dict[str, Any], day: date) -> bool:
    last_sample = overview.get("incomplete_last_sample") or overview.get("heart", {}).get("last_sample")
    try:
        parsed = datetime.fromisoformat(str(last_sample).replace("Z", "+00:00"))
        if parsed.tzinfo:
            parsed = parsed.astimezone()
        return parsed.date() == day and parsed.hour < 18
    except (TypeError, ValueError):
        return False


MI_CARDIO = {
    "running": ("跑步", "running", "跑步"),
    "outdoor_running": ("跑步", "running", "跑步"),
    "swimming": ("游泳", "swimming", "游泳"),
    "pool_swimming": ("游泳", "swimming", "游泳"),
    "open_water_swimming": ("游泳", "swimming", "游泳"),
    "walking": ("快走", "walking", "快走"),
    "outdoor_walking": ("快走", "walking", "快走"),
    "hiking": ("快走", "walking", "徒步"),
    "outdoor_hiking": ("快走", "walking", "徒步"),
    "cycling": ("动感单车（有氧）", "cycling", "骑行"),
    "outdoor_cycling": ("动感单车（有氧）", "cycling", "骑行"),
    "outdoor_riding": ("动感单车（有氧）", "cycling", "户外骑行"),
    "elliptical": ("椭圆机", "general", "椭圆机"),
    "rowing": ("划船机", "general", "划船机"),
    "jump_rope": ("跳绳", "jumpRope", "跳绳"),
}


def fitness_workouts(mi: dict[str, Any]) -> list[dict[str, Any]]:
    workouts = mi.get("data", {}).get("query_workouts", {}).get("data", {}).get("workouts", [])
    return [w for w in workouts if isinstance(w, dict) and str(w.get("activity_type", "")).lower() not in {"esports", "esport"}]


def mi_workouts_for_day(mi: dict[str, Any], day: date) -> list[dict[str, Any]]:
    workouts = fitness_workouts(mi)
    return [
        workout for workout in workouts
        if isinstance(workout, dict)
        and workout.get("workout_id")
        and workout.get("activity_type") in (*MI_CARDIO, "strength_training", "free_training")
        and _record_date(workout.get("start_at")) == day
    ]


def workout_brief(mi: dict[str, Any], day: date, free_label: str = "自由活动") -> str:
    parts = []
    workouts = fitness_workouts(mi)
    for workout in workouts:
        if not isinstance(workout, dict) or _record_date(workout.get("start_at")) != day:
            continue
        activity_type = workout.get("activity_type")
        if activity_type not in MI_CARDIO and activity_type not in ("free_training", "strength_training"):
            continue
        label = MI_CARDIO[activity_type][2] if activity_type in MI_CARDIO else ("力量训练" if activity_type == "strength_training" else free_label)
        details = []
        if isinstance(workout.get("duration_minutes"), (int, float)):
            details.append(f"{workout['duration_minutes']:.0f}分钟")
        if isinstance(workout.get("distance_m"), (int, float)):
            details.append(f"{workout['distance_m'] / 1000:.1f}km")
        if isinstance(workout.get("calories_kcal"), (int, float)):
            details.append(f"{workout['calories_kcal']:.0f}kcal")
        average, maximum = workout.get("avg_heart_rate_bpm"), workout.get("max_heart_rate_bpm")
        if isinstance(average, (int, float)):
            details.append(f"心率{average:.0f}/{maximum:.0f}" if isinstance(maximum, (int, float)) else f"均心{average:.0f}")
        parts.append(label + " " + (" · ".join(details) if details else "数据不完整"))
    return "；".join(parts) if parts else "暂无"


def daily_training_recommendation(today: date, mi: dict[str, Any], xunji: dict[str, Any]) -> str:
    """Recommend a project from recent load and recovery, never an action list."""
    yesterday = today - timedelta(days=1)
    cache = mi_cache_overview(yesterday)
    sleep = sleep_asleep_minutes(cache.get("sleep", {}))
    resting = cache.get("heart", {}).get("resting_bpm")
    prior_resting = [
        value
        for offset in range(2, 7)
        if isinstance(value := mi_cache_overview(today - timedelta(days=offset)).get("heart", {}).get("resting_bpm"), (int, float))
    ]
    elevated_resting = isinstance(resting, (int, float)) and prior_resting and resting > sum(prior_resting) / len(prior_resting) + 8
    if (isinstance(sleep, (int, float)) and sleep < 360) or elevated_resting:
        reason = "睡眠不足" if isinstance(sleep, (int, float)) and sleep < 360 else "静息心率较近期基线偏高"
        return f"建议休息或轻松步行/拉伸，保持低强度；{reason}，今天优先恢复"

    workouts = fitness_workouts(mi)
    recent_workouts = [
        workout for workout in workouts
        if isinstance(workout, dict)
        and (record_day := _record_date(workout.get("start_at")))
        and today - timedelta(days=7) <= record_day < today
    ]
    yesterday_minutes = sum(
        float(workout.get("duration_minutes", 0) or 0)
        for workout in recent_workouts
        if _record_date(workout.get("start_at")) == yesterday and isinstance(workout.get("duration_minutes"), (int, float))
    )
    if yesterday_minutes >= 60:
        return f"建议恢复性活动或休息，保持低强度；昨日运动约{yesterday_minutes:.0f}分钟，先观察疲劳和酸痛"

    latest_split: dict[str, date] = {}
    for entry in xunji.get("training", []) if isinstance(xunji.get("training"), list) else []:
        if not isinstance(entry, dict):
            continue
        res = entry.get("res") if isinstance(entry.get("res"), dict) else {}
        entry_day = _record_date(res.get("datestr") or res.get("date") or entry.get("datestr") or entry.get("date"))
        if not entry_day or not today - timedelta(days=7) <= entry_day < today:
            continue
        for train in _day_trains(entry):
            if split := classify_training_split(train):
                latest_split[split] = max(entry_day, latest_split.get(split, entry_day))

    fixed = initial_week_plan().get("周" + "一二三四五六日"[today.weekday()])
    recent_labels = [
        MI_CARDIO.get(str(workout.get("activity_type")), ("", "", str(workout.get("activity_type") or "运动")))[2]
        for workout in recent_workouts
    ]
    recent_context = "、".join(dict.fromkeys(recent_labels[-3:])) or "无高负荷运动"
    if fixed:
        name = str(fixed["name"]).split("（", 1)[0]
        return f"建议{name}或休息，强度中等；结合近7天的{recent_context}和当前恢复情况决定是否参加"

    selected = min(SPLIT_ORDER, key=lambda split: latest_split.get(split, date.min))
    label = "背部加手臂" if selected == "背加臂" else selected
    return f"建议{label}力量训练，强度中等；近7天该方向记录较少，近期运动以{recent_context}为主"


def next_week_training_plan(mi: dict[str, Any], xunji: dict[str, Any], next_day: date) -> str:
    first = daily_training_recommendation(next_day, mi, xunji).split("；", 1)[0].removeprefix("建议")
    return (
        f"目标2–3次：首个可训练日优先{first}；另安排1次近期覆盖较少的力量方向；"
        "周四胸背课可选，周末游泳与BODY PUMP按恢复情况任选1项，至少保留1个完整休息日。"
        "动作从模板库选择，不自动推进顺序"
    )


def weekly_workout_breakdown(workouts: list[dict[str, Any]]) -> str:
    grouped: dict[str, dict[str, float]] = {}
    for workout in workouts:
        if str(workout.get("activity_type", "")).lower() in {"esports", "esport"}:
            continue
        activity_type = str(workout.get("activity_type") or "未分类运动")
        label = MI_CARDIO.get(activity_type, ("", "", "自由训练" if activity_type == "free_training" else activity_type))[2]
        values = grouped.setdefault(label, {"count": 0, "minutes": 0, "distance": 0, "calories": 0})
        values["count"] += 1
        for key, target in (("duration_minutes", "minutes"), ("distance_m", "distance"), ("calories_kcal", "calories")):
            if isinstance(workout.get(key), (int, float)):
                values[target] += float(workout[key])
    parts = []
    for label, values in grouped.items():
        details = [f"{values['count']:.0f}次", f"{values['minutes']:.0f}分钟"]
        if values["distance"]:
            details.append(f"{values['distance'] / 1000:.1f}km")
        if values["calories"]:
            details.append(f"{values['calories']:.0f}kcal")
        parts.append(label + " " + "/".join(details))
    return "、".join(parts) if parts else "暂无"


def weekly_xunji_projects(training_days: list[dict[str, Any]]) -> str:
    projects: dict[str, int] = {}
    for entry in training_days:
        for train in _day_trains(entry):
            title = next((str(train[key]).strip() for key in ("name", "trainName", "title") if train.get(key)), "")
            if not title and (split := classify_training_split(train)):
                title = ("背部加手臂" if split == "背加臂" else split) + "力量"
            title = title or "未命名训练"
            projects[title] = projects.get(title, 0) + 1
    return "、".join(f"{name}{count}次" for name, count in projects.items()) if projects else "暂无"


def _epoch_ms(value: str) -> int:
    return round(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)


def _pace(seconds: Any) -> str | None:
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return None
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def xunji_cardio_record(workout: dict[str, Any], day: date) -> dict[str, Any]:
    name, preset, label = MI_CARDIO[workout["activity_type"]]
    metrics: dict[str, str] = {"workoutTime": str(round(workout["duration_minutes"] * 60))}
    optional = {
        "distance": f"{workout['distance_m'] / 1000:.2f}" if isinstance(workout.get("distance_m"), (int, float)) else None,
        "calories": f"{workout['calories_kcal']:.0f}" if isinstance(workout.get("calories_kcal"), (int, float)) else None,
        "avgHeartRate": f"{workout['avg_heart_rate_bpm']:.0f}" if isinstance(workout.get("avg_heart_rate_bpm"), (int, float)) else None,
        "maxHeartRate": f"{workout['max_heart_rate_bpm']:.0f}" if isinstance(workout.get("max_heart_rate_bpm"), (int, float)) else None,
        "pace": _pace(workout.get("avg_pace_sec_per_km")),
    }
    metrics.update({key: value for key, value in optional.items() if value is not None})
    return {
        "datestr": day.isoformat(),
        "title": f"小米运动 {label}",
        "start": _epoch_ms(workout["start_at"]),
        "end": _epoch_ms(workout["end_at"]),
        "movements": [{"name": name, "cardio": True, "recordPreset": preset, "metrics": metrics}],
    }


def mi_timed_record(workout: dict[str, Any], day: date) -> dict[str, Any]:
    label = "力量训练" if workout["activity_type"] == "strength_training" else "自由训练"
    return {
        "datestr": day.isoformat(), "title": f"小米运动 {label}",
        "start": _epoch_ms(workout["start_at"]), "end": _epoch_ms(workout["end_at"]),
        "note": "来自小米运动健康；仅记录实测时段和时长，未提供动作、重量或组数。",
        "movements": [{"name": label, "exetype": "time",
                       "sets": [{"time": round(workout["duration_minutes"] * 60), "done": True}]}],
    }


def mi_training_conflict(workout: dict[str, Any], trains: list[dict[str, Any]]) -> bool:
    """Unknown times on a non-cardio session require manual review."""
    start, end = _epoch_ms(workout["start_at"]), _epoch_ms(workout["end_at"])
    for train in trains:
        a, b = train.get("start"), train.get("end")
        if isinstance(a, (int, float)) and isinstance(b, (int, float)) and 0 < a < b:
            if start < b + 10 * 60000 and end > a - 10 * 60000:
                return True
        else:
            moves = train.get("movements", [])
            if not moves or not all(isinstance(m, dict) and m.get("cardio") is True for m in moves):
                return True
    return False


def sync_mi_workouts(mi: dict[str, Any], day: date, training_snapshot: list | None = None) -> str:
    since = meta_get("mi_workout_sync_since")
    if not since or day < date.fromisoformat(since):
        return "not_enabled_for_day"
    workouts = [
        workout for workout in mi_workouts_for_day(mi, day)
        if _record_date(workout.get("end_at")) is not None
        and isinstance(workout.get("duration_minutes"), (int, float))
        and workout["duration_minutes"] > 0
    ]
    if not workouts:
        return "none"
    if len(workouts) > 4:
        return "too_many"
    # Preserve old cardio receipts; new receipts identify individual source workouts.
    cardio = [w for w in workouts if w["activity_type"] in MI_CARDIO]
    old_rid = request_id("cardio", day.isoformat(), [w["workout_id"] for w in cardio])
    with db() as conn:
        old_synced = conn.execute("select 1 from writes where request_id=? and status='ok'", (old_rid,)).fetchone()
        pending = []
        for workout in workouts:
            wid = request_id("mi-workout", day.isoformat(), workout["workout_id"])
            if (old_synced and workout["activity_type"] in MI_CARDIO) or conn.execute(
                "select 1 from writes where request_id=? and status='ok'", (wid,)
            ).fetchone():
                continue
            pending.append((wid, workout))
    if not pending:
        return "already_synced"
    trains = []
    if any(w["activity_type"] not in MI_CARDIO for _, w in pending):
        existing = next((entry for entry in training_snapshot or []
                         if isinstance(entry, dict) and entry.get("success") is not False
                         and isinstance(entry.get("res"), dict)
                         and entry["res"].get("datestr") == day.isoformat()
                         and isinstance(entry["res"].get("trains"), list)
                         and entry["res"].get("include_full_data") is True), None)
        if existing is None:
            existing = post_json(
                "https://trains.xunjiapp.cn/api_trains_for_llm_v2",
                {"schema_version": "train_open_api_v2", "datestr": day.isoformat(), "include_full_data": True},
                "xunji_train_key",
            )
        if existing.get("success") is False or not isinstance(existing.get("res"), dict) or not isinstance(existing["res"].get("trains"), list):
            raise RuntimeError("无法核实训记当天记录，暂缓同步：" + json.dumps(compact_data(existing), ensure_ascii=False)[:1500])
        trains = _day_trains(existing)
    accepted, records = [], []
    for wid, workout in pending:
        timed = workout["activity_type"] not in MI_CARDIO
        if timed and mi_training_conflict(workout, trains):
            continue
        record = mi_timed_record(workout, day) if timed else xunji_cardio_record(workout, day)
        accepted.append(wid)
        records.append(record)
        trains.append(record)
    if not records:
        return "duplicate_or_uncertain"
    rid = request_id("mi-batch", day.isoformat(), accepted)
    # This endpoint ignores dry_run=True: never call it for previews.
    result = post_json(
        "https://trains.xunjiapp.cn/api_upsert_trains_for_llm_v2",
        {"schema_version": "train_open_api_v2", "client_request_id": rid, "dry_run": False, "include_full_data": False, "res": records},
        "xunji_train_key",
    )
    if result.get("success") is False:
        raise RuntimeError(f"训记运动写入失败：{result.get('res', 'unknown')}")
    with db() as conn:
        conn.execute("insert or replace into writes(request_id,status,response) values(?,?,?)", (rid, "ok", json.dumps(compact_data(result), ensure_ascii=False)))
        for wid in accepted:
            conn.execute("insert or replace into writes(request_id,status,response) values(?,?,?)", (wid, "ok", json.dumps({"batch": rid})))
    return f"written:{len(records)}"


def daily_progress(overview: dict[str, Any], day: date | None = None) -> list[dict[str, Any]]:
    day = day or date.today()
    incomplete = mi_day_incomplete(overview, day)
    activity = overview.get("activity", {}) if not incomplete and _record_date(overview.get("activity", {}).get("date")) == day else {}
    sleep_date = _record_date(overview.get("sleep", {}).get("end_at"))
    sleep = overview.get("sleep", {}) if sleep_date == day + timedelta(days=1) else {}
    heart = overview.get("heart", {}) if not incomplete and _record_date(overview.get("heart", {}).get("date")) == day else {}
    steps = activity.get("steps")
    asleep = sleep_asleep_minutes(sleep)
    sleep_start, sleep_end = _clock(sleep.get("start_at")), _clock(sleep.get("end_at"))
    sleep_detail = "睡眠今日暂无"
    if isinstance(asleep, (int, float)):
        interval = f"{sleep_start}–{sleep_end} · " if sleep_start and sleep_end else ""
        sleep_detail = f"{interval}{asleep / 60:.1f}/8.0小时"
    minimum, maximum, resting = heart.get("min_bpm"), heart.get("max_bpm"), heart.get("resting_bpm")
    heart_detail = "心率今日暂无"
    if isinstance(minimum, (int, float)) and isinstance(maximum, (int, float)):
        heart_detail = f"{minimum:.0f}–{maximum:.0f} bpm · 静息{resting:.0f}" if isinstance(resting, (int, float)) else f"{minimum:.0f}–{maximum:.0f} bpm · 静息暂无"
    return [
        {"metric": "步数", "progress": 0 if not isinstance(steps, (int, float)) else round(min(max(steps / 8000 * 100, 0), 100), 1), "detail": "步数今日暂无" if not isinstance(steps, (int, float)) else f"{steps:.0f}/8000 步"},
        {"metric": "睡眠", "progress": 0 if not isinstance(asleep, (int, float)) else round(min(max(asleep / 480 * 100, 0), 100), 1), "detail": sleep_detail},
        {"metric": "心率", "progress": 0 if not isinstance(maximum, (int, float)) else round(min(max(maximum / 200 * 100, 0), 100), 1), "detail": heart_detail},
    ]


def nutrition_targets(overview: dict[str, Any], body_override: dict[str, Any] | None = None) -> dict[str, int]:
    body = body_override or overview.get("body", {})
    weight = body.get("weight_kg")
    basal = body.get("basal_metabolism_kcal")
    if not isinstance(weight, (int, float)) or not 30 <= weight <= 300 or not isinstance(basal, (int, float)) or not 800 <= basal <= 4000:
        return {}
    calories = round(basal * 1.45 / 50) * 50
    protein = round(weight * 1.8 / 5) * 5
    fat = round(calories * 0.27 / 9 / 5) * 5
    carbs = round((calories - protein * 4 - fat * 9) / 4 / 5) * 5
    return {"calories": calories, "protein": protein, "carbs": carbs, "fat": fat}


def xunji_nutrition_targets(diet: dict[str, Any], allow_cached: bool = True) -> dict[str, int]:
    days = diet.get("res", {}).get("days", []) if isinstance(diet, dict) else []
    for item in reversed(days if isinstance(days, list) else []):
        limits = item.get("foods", {}).get("limits", {}) if isinstance(item, dict) else {}
        try:
            protein, carbs, fat = (round(float(limits[key])) for key in ("protein", "carb", "fat"))
        except (KeyError, TypeError, ValueError):
            continue
        if protein > 0 and carbs > 0 and fat > 0:
            return {"calories": protein * 4 + carbs * 4 + fat * 9, "protein": protein, "carbs": carbs, "fat": fat}
    if allow_cached:
        try:
            cached = json.loads(meta_get("xunji_nutrition_targets") or "{}")
            values = {key: round(float(cached[key])) for key in ("calories", "protein", "carbs", "fat")}
            if all(value > 0 for value in values.values()):
                return values
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            pass
    return {}


def cache_xunji_nutrition_targets(diet: dict[str, Any]) -> dict[str, int]:
    targets = xunji_nutrition_targets(diet, allow_cached=False)
    if targets:
        meta_set("xunji_nutrition_targets", json.dumps(targets, ensure_ascii=False, sort_keys=True))
    return targets


def xunji_diet_day(diet: dict[str, Any], day: date) -> dict[str, Any]:
    days = diet.get("res", {}).get("days", []) if isinstance(diet, dict) else []
    return next((item for item in days if isinstance(item, dict) and (item.get("date") or item.get("datestr")) == day.isoformat()), {})


def missing_meals(diet: dict[str, Any], day: date) -> list[str]:
    records = xunji_diet_day(diet, day).get("foods", {}).get("records", [])
    seen = {str(item.get("meal_type", "")).strip().lower() for item in records if isinstance(item, dict)}
    aliases = {
        "早餐": {"morning", "breakfast", "早餐"},
        "午餐": {"noon", "midday", "lunch", "午餐"},
        "晚餐": {"evening", "night", "dinner", "晚餐"},
    }
    return [label for label, values in aliases.items() if not seen.intersection(values)]


def _food_totals(foods: list[dict[str, Any]]) -> dict[str, float]:
    totals = {"calories": 0.0, "protein": 0.0, "carbs": 0.0, "fat": 0.0}
    keys = {"calories": "cal", "protein": "protein", "carbs": "carb", "fat": "fat"}
    for food in foods:
        amount, unit, ntr = food.get("amount"), str(food.get("unit", "")).lower(), food.get("ntr", {})
        grams = float(amount) if isinstance(amount, (int, float)) and unit in ("g", "克", "ml", "毫升") else None
        if grams is None and isinstance(amount, (int, float)):
            match = next((item for item in ntr.get("foodUnit", []) if str(item.get("unit", "")).lower() == unit and isinstance(item.get("gram"), (int, float))), None)
            grams = float(amount) * float(match["gram"]) if match else None
        if grams is None:
            continue
        for target_key, ntr_key in keys.items():
            if isinstance(ntr.get(ntr_key), (int, float)):
                totals[target_key] += float(ntr[ntr_key]) * grams / 100
    return {key: round(value, 1) for key, value in totals.items()}


def meal_feedback(diet: dict[str, Any], day: date, foods: list[dict[str, Any]]) -> dict[str, Any]:
    today = xunji_diet_day(diet, day)
    raw = today.get("totals", {})
    server_totals = {
        "calories": float(raw.get("totalCal", 0) or 0),
        "protein": float(raw.get("totalProtein", 0) or 0),
        "carbs": float(raw.get("totalCarb", 0) or 0),
        "fat": float(raw.get("totalFat", 0) or 0),
    }
    records = today.get("foods", {}).get("records", [])
    recalculated = _food_totals(records) if isinstance(records, list) else {}
    consumed = recalculated if any(recalculated.values()) else server_totals
    targets = xunji_nutrition_targets(diet)
    remaining = {key: round(max(float(targets[key]) - value, 0), 1) for key, value in consumed.items()} if targets else {}
    recent = []
    for item in diet.get("res", {}).get("days", []):
        totals = item.get("totals", {}) if isinstance(item, dict) else {}
        item_day = _record_date(item.get("date") or item.get("datestr")) if isinstance(item, dict) else None
        if item_day and day - timedelta(days=7) <= item_day < day and isinstance(totals.get("totalCal"), (int, float)):
            recent.append(totals)
    recent_note = "近期记录不足"
    if recent and targets:
        avg_cal = sum(float(item.get("totalCal", 0) or 0) for item in recent) / len(recent)
        avg_protein = sum(float(item.get("totalProtein", 0) or 0) for item in recent) / len(recent)
        if avg_protein < targets["protein"] * 0.8:
            recent_note = "近7日蛋白质偏低"
        elif avg_cal > targets["calories"] * 1.1:
            recent_note = "近7日总热量偏高"
        elif avg_cal < targets["calories"] * 0.7:
            recent_note = "近7日总热量偏低"
        else:
            recent_note = "近7日摄入较稳定"
    suggestions = []
    if remaining.get("protein", 0) >= 30:
        suggestions.append("补30–40g优质蛋白")
    suggestions.append("搭配适量主食" if remaining.get("carbs", 0) >= 50 else "主食少量")
    if remaining.get("fat", 0) <= 15:
        suggestions.append("少油少酱")
    suggestions.append("加一份蔬菜")
    meal = _food_totals(foods)
    if not targets:
        evaluation = "本餐已记录；本次未能从训记读取饮食目标，暂不判断是否超标"
    elif meal["fat"] >= targets["fat"] * 0.4:
        evaluation = "本餐脂肪偏高；下一餐优先低脂蛋白、少油少酱"
    elif meal["calories"] >= 300 and meal["protein"] < 20:
        evaluation = "本餐蛋白质偏少；下一餐增加一份优质蛋白"
    else:
        evaluation = "本餐摄入基本合理；继续按今日剩余额度安排"
    return {
        "meal": meal,
        "consumed": {key: round(value, 1) for key, value in consumed.items()},
        "targets": targets,
        "remaining": remaining,
        "recent": recent_note,
        "evaluation": evaluation,
        "next_meal": "；".join(suggestions),
    }


def _has_error(data: Any) -> bool:
    if isinstance(data, dict):
        return "error" in data or any(_has_error(value) for value in data.values())
    if isinstance(data, list):
        return any(_has_error(value) for value in data)
    return False


def _day_trains(day: Any) -> list[dict[str, Any]]:
    if not isinstance(day, dict) or not isinstance(day.get("res"), dict) or not isinstance(day["res"].get("trains"), list):
        return []
    return [train for train in day["res"]["trains"] if isinstance(train, dict)]


def training_brief(xunji: dict[str, Any], day_index: int = 0) -> str:
    days = xunji.get("training", [])
    selected = days[day_index:day_index + 1] if isinstance(days, list) else []
    trains = [train for day in selected for train in _day_trains(day)]
    if not trains:
        return "今日暂无训练记录"
    train = trains[0]
    name = next((str(train[key]) for key in ("name", "trainName", "title") if train.get(key)), "训练")
    moves = next((train[key] for key in ("moves", "movements", "actions") if isinstance(train.get(key), list)), [])
    move_names = [str(move[key]) for move in moves for key in ("name", "movementName", "title") if isinstance(move, dict) and move.get(key)][:4]
    set_count = sum(len(move.get("sets", [])) for move in moves if isinstance(move, dict) and isinstance(move.get("sets"), list))
    detail = "、".join(move_names)
    return " · ".join(part for part in (name, detail, f"{set_count} 组" if set_count else "") if part)


def yesterday_completion(xunji: dict[str, Any]) -> str:
    days = xunji.get("training", [])
    if not isinstance(days, list) or len(days) < 2:
        return "无记录"
    trains = _day_trains(days[1])
    if not trains:
        return "无训练记录"
    moves = [move for train in trains for move in next((train[key] for key in ("moves", "movements", "actions") if isinstance(train.get(key), list)), []) if isinstance(move, dict)]
    names = [str(move[key]) for move in moves for key in ("name", "movementName", "title") if move.get(key)][:4]
    projects = "、".join(names) or next((str(train[key]) for train in trains for key in ("name", "trainName", "title") if train.get(key)), "训练")
    sets = [item for move in moves for item in move.get("sets", []) if isinstance(move.get("sets"), list) and isinstance(item, dict)]
    if not sets:
        return f"{projects} · 已记录 {len(trains)} 项训练"
    markers = ("done", "completed", "isDone", "is_completed")
    marked = [next(bool(item[key]) for key in markers if key in item) for item in sets if any(key in item for key in markers)]
    if not marked:
        return f"{projects} · 已记录 {len(sets)} 组"
    completed = sum(marked)
    return f"{projects} · {completed}/{len(sets)} 组（{round(completed / len(sets) * 100)}%）"


def local_summary(mi: dict[str, Any], xunji: dict[str, Any], today: date) -> list[str]:
    summary_day = today - timedelta(days=1)
    cache = mi_cache_overview(summary_day)
    incomplete = mi_day_incomplete(cache, summary_day)
    activity = cache["activity"] if not incomplete and _record_date(cache["activity"].get("date")) == summary_day else {}
    sleep_date = _record_date(cache["sleep"].get("end_at"))
    sleep_data = cache["sleep"] if sleep_date == today else {}
    heart = cache["heart"] if not incomplete and _record_date(cache["heart"].get("date")) == summary_day else {}
    steps = activity.get("steps")
    active_kcal = activity.get("active_kcal")
    distance = activity.get("distance_m")
    sleep = sleep_asleep_minutes(sleep_data)
    resting = heart.get("resting_bpm")
    diet = xunji.get("diet", {})
    totals = xunji_diet_day(diet, summary_day).get("totals", {})
    calories = totals.get("totalCal")
    protein = totals.get("totalProtein")
    carbs = totals.get("totalCarb")
    fat = totals.get("totalFat")
    targets = xunji_nutrition_targets(diet)

    def nutrition_line(label: str, value: Any, target: str, unit: str) -> str:
        actual = f"{value:.0f}" if isinstance(value, (int, float)) else "暂无"
        goal = f" / {targets[target]}" if targets else ""
        return f"{label}：{actual}{goal} {unit}"
    summary_plan = initial_week_plan().get("周" + "一二三四五六日"[summary_day.weekday()])
    completion = yesterday_completion(xunji)
    # ponytail: day-level association; use time overlap if Xunji exposes reliable session times.
    free_label = "力量训练手环数据" if completion not in ("无记录", "无训练记录") else summary_plan["name"] if summary_plan else "自由活动"
    today_training = training_brief(xunji)
    if today_training == "今日暂无训练记录":
        today_training = daily_training_recommendation(today, mi, xunji)
    lines = [
        f"活动热量：{active_kcal:.0f} kcal" if isinstance(active_kcal, (int, float)) else "活动热量：暂无",
        f"步数：{steps if steps is not None else '暂无'} 步" if steps is not None else "步数：暂无",
        f"距离：{distance / 1000:.1f} km" if isinstance(distance, (int, float)) else "距离：暂无",
        f"睡眠：{sleep / 60:.1f} 小时" if isinstance(sleep, (int, float)) else "睡眠：暂无",
        f"静息心率：{resting} bpm" if resting is not None else "静息心率：今日暂无",
        f"昨日运动：{workout_brief(mi, summary_day, free_label)}",
        f"昨日完成：{completion}",
        f"今日训练：{today_training}",
        nutrition_line("饮食热量", calories, "calories", "kcal"),
        nutrition_line("蛋白质", protein, "protein", "g"),
        nutrition_line("碳水", carbs, "carbs", "g"),
        nutrition_line("脂肪", fat, "fat", "g"),
    ]
    if mi.get("status") != "ok":
        lines.append(f"小米数据：{mi.get('status', 'unknown')}")
    elif incomplete:
        lines.append(f"小米数据：昨日活动与心率不完整（最后记录 {_clock(cache.get('incomplete_last_sample')) or '未知'}）")
    if not sleep_data:
        lines.append("睡眠数据缺失：同步后回复“重发日报”")
    if _has_error(xunji):
        lines.append("训记数据：部分读取异常")
    return lines


def weekly_summary(mi: dict[str, Any], xunji: dict[str, Any], start: date, end: date) -> list[str]:
    overviews = [mi_cache_overview(start + timedelta(days=offset)) for offset in range(7)]
    previous_overviews = [mi_cache_overview(start - timedelta(days=7) + timedelta(days=offset)) for offset in range(7)]

    def numbers(source: list[dict[str, Any]], section: str, field: str) -> list[float]:
        return [float(value) for overview in source if isinstance(value := overview.get(section, {}).get(field), (int, float))]

    def trend(current: list[float], previous: list[float], unit: str = "", digits: int = 0) -> str:
        if len(current) < 4 or len(previous) < 4:
            return ""
        delta = sum(current) / len(current) - sum(previous) / len(previous)
        threshold = 0.05 if digits else 0.5
        if abs(delta) < threshold:
            return "，较上周持平"
        direction = "增加" if delta > 0 else "减少"
        return f"，较上周{direction}{abs(delta):.{digits}f}{unit}"

    steps = numbers(overviews, "activity", "steps")
    active_kcal = numbers(overviews, "activity", "active_kcal")
    distance = numbers(overviews, "activity", "distance_m")
    previous_steps = numbers(previous_overviews, "activity", "steps")
    sleep = [
        float(value)
        for overview in overviews
        if isinstance(value := sleep_asleep_minutes(overview.get("sleep", {})), (int, float))
    ]
    previous_sleep = [
        float(value)
        for overview in previous_overviews
        if isinstance(value := sleep_asleep_minutes(overview.get("sleep", {})), (int, float))
    ]
    resting = numbers(overviews, "heart", "resting_bpm")
    previous_resting = numbers(previous_overviews, "heart", "resting_bpm")
    workouts = [
        workout
        for workout in fitness_workouts(mi)
        if isinstance(workout, dict) and (record_day := _record_date(workout.get("start_at"))) and start <= record_day <= end
    ]
    previous_workouts = [
        workout
        for workout in fitness_workouts(mi)
        if isinstance(workout, dict) and (record_day := _record_date(workout.get("start_at"))) and start - timedelta(days=7) <= record_day < start
    ]
    workout_minutes = sum(float(workout.get("duration_minutes", 0) or 0) for workout in workouts if isinstance(workout.get("duration_minutes"), (int, float)))
    training_days = xunji.get("training", []) if isinstance(xunji.get("training"), list) else []
    xunji_sessions = sum(len(_day_trains(day)) for day in training_days[:7])
    previous_xunji_sessions = sum(len(_day_trains(day)) for day in training_days[7:14])
    diet = xunji.get("diet", {})
    diet_days = [xunji_diet_day(diet, start + timedelta(days=offset)) for offset in range(7)]
    previous_diet_days = [xunji_diet_day(diet, start - timedelta(days=7) + timedelta(days=offset)) for offset in range(7)]
    diet_totals = [
        totals
        for day in diet_days
        if isinstance(totals := day.get("totals"), dict)
        and any(isinstance(totals.get(field), (int, float)) for field in ("totalCal", "totalProtein", "totalCarb", "totalFat"))
    ]
    previous_diet_totals = [
        totals
        for day in previous_diet_days
        if isinstance(totals := day.get("totals"), dict)
        and any(isinstance(totals.get(field), (int, float)) for field in ("totalCal", "totalProtein", "totalCarb", "totalFat"))
    ]

    def diet_average(source: list[dict[str, Any]], field: str) -> float | None:
        values = [float(total[field]) for total in source if isinstance(total.get(field), (int, float))]
        return sum(values) / len(values) if values else None

    lines = []
    if steps or active_kcal or distance:
        parts = [f"活动记录{max(len(steps), len(active_kcal), len(distance))}天"]
        if steps:
            parts.append(f"日均步数{sum(steps) / len(steps):.0f}{trend(steps, previous_steps, '步')}")
        if active_kcal:
            parts.append(f"活动热量合计{sum(active_kcal):.0f}kcal")
        if distance:
            parts.append(f"距离合计{sum(distance) / 1000:.1f}km")
        lines.append("活动：" + "，".join(parts))
    recovery = []
    if sleep:
        recovery.append(f"{len(sleep)}天平均睡眠{sum(sleep) / len(sleep) / 60:.1f}小时{trend([value / 60 for value in sleep], [value / 60 for value in previous_sleep], '小时', 1)}")
    if resting:
        recovery.append(f"{len(resting)}天平均静息心率{sum(resting) / len(resting):.0f}bpm{trend(resting, previous_resting, 'bpm')}")
    if recovery:
        lines.append("恢复：" + "；".join(recovery))
    workout_comparison = ""
    if mi.get("status") == "ok":
        delta = len(workouts) - len(previous_workouts)
        workout_comparison = "，小米较上周次数持平" if delta == 0 else f"，小米较上周{'增加' if delta > 0 else '减少'}{abs(delta)}次"
    if len(training_days) >= 14 and not _has_error(training_days):
        delta = xunji_sessions - previous_xunji_sessions
        workout_comparison += "，训记较上周项数持平" if delta == 0 else f"，训记较上周{'增加' if delta > 0 else '减少'}{abs(delta)}项"
    lines.append(f"训练：小米记录{len(workouts)}次/{workout_minutes:.0f}分钟，训记记录{xunji_sessions}项{workout_comparison}")
    lines.append(f"运动项目：小米 {weekly_workout_breakdown(workouts)}；训记 {weekly_xunji_projects(training_days[:7])}")
    calories, protein, carbs, fat = (diet_average(diet_totals, field) for field in ("totalCal", "totalProtein", "totalCarb", "totalFat"))
    previous_nutrition = {
        field: diet_average(previous_diet_totals, field)
        for field in ("totalCal", "totalProtein", "totalCarb", "totalFat")
    }
    nutrition = []
    for label, field, value, unit in (("热量", "totalCal", calories, "kcal"), ("蛋白质", "totalProtein", protein, "g"), ("碳水", "totalCarb", carbs, "g"), ("脂肪", "totalFat", fat, "g")):
        if value is not None:
            previous = previous_nutrition[field]
            comparison = trend([value] * len(diet_totals), [previous] * len(previous_diet_totals), unit) if previous is not None else ""
            nutrition.append(f"日均{label}{value:.0f}{unit}{comparison}")
    lines.append("营养：" + (f"记录{len(diet_totals)}天，" + "，".join(nutrition) if nutrition else "暂无有效记录"))
    if mi.get("status") != "ok":
        lines.append(f"数据状态：小米{mi.get('status', 'unknown')}")
    if _has_error(xunji):
        lines.append("数据状态：训记部分读取异常")
    return lines


def yesterday_trained(context: list[str] | None) -> bool:
    missing = {"暂无", "无记录", "无训练记录"}
    return any(
        line.split("：", 1)[1].strip() not in missing
        for line in context or []
        if line.startswith(("昨日运动：", "昨日完成：")) and "：" in line
    )


def training_load_summary(xunji: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep logged loads and completion evidence; omit IDs and catalog metadata."""
    result = []
    for day in xunji.get("training", []):
        for train in _day_trains(day):
            entry = {"date": train.get("datestr") or day.get("res", {}).get("datestr"), "title": train.get("title") or train.get("name"), "movements": []}
            if isinstance(train.get("start"), (int, float)) and isinstance(train.get("end"), (int, float)) and train["end"] >= train["start"]:
                entry["duration_minutes"] = round((train["end"] - train["start"]) / 60000, 1)
            for move in train.get("movements", train.get("moves", [])):
                if not isinstance(move, dict):
                    continue
                grouped = {}
                for item in move.get("sets", []):
                    if not isinstance(item, dict):
                        continue
                    row = {key: item[key] for key in ("weight", "unit", "reps", "leftWeight", "selfWeight", "rpe", "setType") if key in item and item[key] not in (None, "")}
                    row["done"] = next((item[k] for k in ("done", "completed", "isDone", "is_completed") if k in item), None)
                    identity = json.dumps(row, sort_keys=True, ensure_ascii=False)
                    grouped.setdefault(identity, {**row, "set_count": 0})["set_count"] += 1
                entry["movements"].append({"name": move.get("name") or move.get("movementName"), "exetype": move.get("exetype", ""), "difficulty": move.get("difficulty", ""), "sets": list(grouped.values()), "truncated": bool(move.get("truncated"))})
            entry["truncated"] = bool(train.get("truncated") or day.get("res", {}).get("truncated"))
            result.append(entry)
    return result


def advice_prompt(mi: dict[str, Any], xunji: dict[str, Any], weekly: bool = False, context: list[str] | None = None) -> str:
    payload = {"report_date": date.today().isoformat(), "summary": context or [], "training_details": training_load_summary(xunji), "weekly": weekly, "yesterday_trained": yesterday_trained(context) if not weekly else False}
    if weekly:
        format_rule = (
            "结合本周事实和可用环比，用恢复、训练、营养三个标签各写1至2句，最后必须再写模板判断，总计不超过360个汉字；"
            "不用Markdown标题或列表。解释最重要变化、风险或缺口及依据，不要把原始数据换个说法重复。"
            "下周训练安排已由程序给出，不得用泛泛的‘按计划推进’替代分析。"
            "最后严格二选一：证据不足时写‘模板判断：保持现有模板库；理由…’；"
            "只有连续训练证据明确支持时，才写‘模板建议：把“原动作或组次”改为“新动作或组次”；理由…；待确认’，"
            "不得表述为已修改，也不得省略具体差异。"
        )
    else:
        format_rule = (
            "只给今天用得上的建议，2至3句、最多220个汉字，不写训练复盘或数据缺口清单，不设分项标题。"
            "第一优先是今日可执行行动：按summary的今日项目给出开始训练或恢复的具体下一步，语气积极、不羞辱或制造焦虑。"
            "结合training_details的日期、训练部位、实际负荷和完成标记，必要时温和提醒近期覆盖不足的部位；"
            "只能依据可见记录计算间隔，近7天没记录就说近7天未见记录，不得编造上次训练日期。"
            "禁止声称已错过固定的超量恢复最佳窗口、超过几天就白练或必须赶紧补练；恢复速度因人和训练量而异。"
            "第二优先是一个匹配今日项目的实用动作要点或常见错误纠正，可以点名一个动作，例如稳定姿势、控制回程、呼吸或避免代偿；"
            "这只是技术提示，不改动训练模板，不开完整动作清单或组次处方。今日休息时改给主动恢复技巧，不催练昨日同一部位。"
            "还有篇幅且确有需要时，再选一条与当前饮食缺口或恢复相关的饮食/健康小知识，并转成具体做法；不要每天把各类知识全部塞进来或泛泛说多喝水。"
            "综合睡眠、恢复、训练和营养后再选最有价值的建议；不机械复述昨日时长、心率、勾选率或营养数字。"
            "不因缺少某个基线而整段讨论无法判断；只有确实改变当前行动时才简短说明不确定性。"
            "summary中的今日训练方向保持不变；未勾选不等于没做，不催补未勾选组。"
        )
    return (
        "请以专业健身教练和营养师的综合视角，根据下面聚合数据给出中文建议，不做医疗诊断。"
        + format_rule +
        "数据缺失时不得臆测；出现持续疼痛、肿胀、麻木、无力或胸部不适时建议寻求专业帮助。"
        "summary 是已校验的日报事实，不得与其中的今日训练安排冲突。"
        "training_details 是训记的逐动作负荷记录，相同组已按set_count合并；有重量和次数时不得笼统称缺少这些数据。"
        "done=false仅说明未勾选完成，不等于确认没练；应明确区分记录值与确认完成值。exetype=help表示辅助重量，不能把辅助重量增加解释成自身负荷增加。"
        "重量是用户原始记录，单侧、双侧、哑铃和器械计重口径未确认时不要自行翻倍或跨器械比较总吨位。"
        "不要输出身心健康或情绪压力项目。\n" + json.dumps(payload, ensure_ascii=False)
    )


DAILY_FALLBACK_ADVICE = "按卡片中的今日项目开始，先做轻量热身，再根据动作稳定性决定强度；记录实际完成的组次，方便下次比较。若安排休息，轻松步行即可，不必补赶训练量。"
DAILY_TRAINING_FALLBACK_ADVICE = "按卡片中的今日方向安排活动，不用补赶昨日未勾选的组。把蛋白质分散到三餐，优先用正餐补足当天目标；若今天训练，先用轻重量检查动作是否稳定。"
WEEKLY_FALLBACK_ADVICE = "恢复：按本周睡眠与静息心率继续观察，异常不只看单日。训练：执行卡片中的2–3次项目安排并记录负荷和RPE。营养：至少记录6天，再按目标检查蛋白质与总热量。模板判断：保持现有模板库；缺少连续负荷与完成度证据。"


def command_available(value: str | None) -> bool:
    return bool(value and (shutil.which(value) or Path(value).is_file()))


def safe_error_detail(value: str) -> str:
    value = TOKEN_RE.sub("[redacted]", value)
    value = re.sub(r"Bearer\s+\S+", "Bearer [redacted]", value, flags=re.IGNORECASE)
    return " ".join(value.split())[:500]


def model_diagnostic(config: dict[str, Any]) -> dict[str, Any]:
    executable = command_available(config.get("codex_cli"))
    if not config.get("model_analysis"):
        return {"available": False, "enabled": False, "executable": executable, "reason": "disabled"}
    if not executable:
        return {"available": False, "enabled": True, "executable": False, "reason": "missing_cli"}
    raw = meta_get("last_model_error")
    if raw:
        try:
            saved = json.loads(raw)
            if isinstance(saved, dict) and saved.get("reason"):
                return {"available": False, "enabled": True, "executable": True, **saved}
        except json.JSONDecodeError:
            pass
    return {"available": True, "enabled": True, "executable": True, "reason": "ready"}


def record_model_error(reason: str, *, exit_code: int | None = None, output_present: bool = False, detail: str = "") -> None:
    payload: dict[str, Any] = {"reason": reason, "output_present": output_present}
    if exit_code is not None:
        payload["exit_code"] = exit_code
    if detail:
        payload["detail"] = safe_error_detail(detail)
    meta_set("last_model_error", json.dumps(payload, ensure_ascii=False))


def trim_advice(value: str, limit: int) -> str:
    value = re.sub(r"(?m)^#{1,6}\s*", "", value)
    value = " ".join(line.strip(" -*") for line in value.splitlines() if line.strip(" -*"))
    if len(value) <= limit:
        return value
    clipped = value[:limit]
    cut = max(clipped.rfind(mark) for mark in "。！？；")
    return clipped[:cut + 1] if cut >= limit // 2 else clipped.rstrip()


def model_advice(config: dict[str, Any], mi: dict[str, Any], xunji: dict[str, Any], weekly: bool = False, context: list[str] | None = None) -> str:
    trained = yesterday_trained(context) if not weekly else False
    fallback = WEEKLY_FALLBACK_ADVICE if weekly else DAILY_TRAINING_FALLBACK_ADVICE if trained else DAILY_FALLBACK_ADVICE
    if not config.get("model_analysis") or not command_available(config.get("codex_cli")):
        return fallback
    prompt = advice_prompt(mi, xunji, weekly, context)
    with tempfile.TemporaryDirectory() as temp:
        output = Path(temp) / "answer.txt"
        command = command_prefix(config["codex_cli"]) + [
            "exec", "--ephemeral", "--sandbox", "read-only",
            "--skip-git-repo-check", "--ignore-rules", "-C", str(ROOT), "-o", str(output), "-",
        ]
        last_reason = "process_failed"
        last_exit_code: int | None = None
        last_output_present = False
        last_detail = ""
        for _ in range(MODEL_ANALYSIS_ATTEMPTS):
            output.unlink(missing_ok=True)
            try:
                completed = run_process(
                    command, input=prompt, text=True, encoding="utf-8", errors="replace",
                    capture_output=True, timeout=MODEL_ANALYSIS_TIMEOUT_SECONDS,
                )
                if completed.returncode == 0 and output.exists():
                    answer = output.read_text(encoding="utf-8").strip()
                    if answer:
                        meta_set("last_model_error", "")
                        return trim_advice(answer, 360 if weekly else 220)
                last_reason = "process_failed"
                last_exit_code = completed.returncode
                last_output_present = output.exists()
                last_detail = completed.stderr
            except subprocess.TimeoutExpired:
                last_reason = "timeout"
                last_exit_code = None
                last_output_present = output.exists()
                last_detail = ""
            except Exception as exc:
                last_reason = "exception"
                last_exit_code = None
                last_output_present = output.exists()
                last_detail = type(exc).__name__
        record_model_error(
            last_reason,
            exit_code=last_exit_code,
            output_present=last_output_present,
            detail=f"attempts={MODEL_ANALYSIS_ATTEMPTS} {last_detail}".strip(),
        )
    return "模型分析暂不可用（运行 doctor 查看原因）；" + fallback


def send_report(config: dict[str, Any], title: str, lines: list[str], identity: str, progress: list[dict[str, Any]] | None = None, subtitle: str | None = None, resend_date: date | None = None, card_override: dict[str, Any] | None = None) -> bool:
    ensure_lark_channel_env()
    card = json.dumps(card_override if card_override is not None else report_card(title, lines, daily_progress=progress, subtitle=subtitle, resend_date=resend_date), ensure_ascii=False, separators=(",", ":"))
    base = command_prefix(config["lark_cli"]) + ["im", "+messages-send", "--as", "bot", "--chat-id", config["chat_id"], "--idempotency-key", identity]
    sent = run_process(base + ["--msg-type", "interactive", "--content", card], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if sent.returncode == 0:
        return True
    (DATA_DIR / "last-report-send-error.json").write_text(json.dumps({
        "time": datetime.now().astimezone().isoformat(), "exit_code": sent.returncode,
        "stdout": sent.stdout, "stderr": sent.stderr,
    }, ensure_ascii=False), encoding="utf-8")
    if card_override is not None:
        return False  # A text fallback is not a working meal form.
    text = title + "\n" + "\n".join(f"- {line}" for line in lines)
    fallback = run_process(base + ["--text", text], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    return fallback.returncode == 0


def preview_report(title: str, lines: list[str], progress: list[dict[str, Any]] | None = None) -> None:
    print(json.dumps({"dry_run": True, "title": title, "lines": lines, "progress": progress or []}, ensure_ascii=False, indent=2))


def daily_needs_resend(lines: list[str]) -> bool:
    return any(line.startswith(("睡眠数据缺失：", "小米数据：")) for line in lines)


def daily_report_allowed(now: datetime, force: bool = False) -> bool:
    return force or (now.hour, now.minute) >= DAILY_REPORT_NOT_BEFORE


def run_daily(force: bool = False, dry_run: bool = False) -> int:
    config = load_config()
    if not dry_run and not daily_report_allowed(datetime.now().astimezone(), force):
        return 0
    today = date.today()
    last_raw = meta_get("last_daily")
    last = date.fromisoformat(last_raw) if last_raw else None
    if last == today and not force:
        return 0
    missed = missing_dates(last, today)
    mi = mi_snapshot(config, 6)
    xunji = xunji_snapshot(today)
    sync_status = "dry_run" if dry_run else "none"
    if not dry_run:
        cache_xunji_nutrition_targets(xunji.get("diet", {}))
        try:
            sync_status = sync_mi_workouts(mi, today - timedelta(days=1), xunji.get("training", []))
        except Exception as exc:
            sync_status = f"error:{type(exc).__name__}"
            (DATA_DIR / "last-mi-sync-error.json").write_text(json.dumps({
                "time": datetime.now().astimezone().isoformat(), "day": str(today - timedelta(days=1)),
                "type": type(exc).__name__, "detail": str(exc),
            }, ensure_ascii=False), encoding="utf-8")
    if missed and not dry_run:
        send_report(config, "补发日报", [f"电脑关闭期间缺少 {len(missed)} 天日报", f"日期：{missed[0]} 至 {missed[-1]}", "数据已在本次启动后重新同步"], request_id("catchup", today.isoformat(), [str(d) for d in missed]))
    lines = local_summary(mi, xunji, today)
    body_change = body_change_summary(mi_body_history(), meta_get("last_body_measurement"))
    if body_change:
        lines.extend(["身体变化：" + body_change["detail"], "身体分析：" + body_change["analysis"]])
    if sync_status.startswith("error") or sync_status == "too_many":
        lines.append("小米运动写入训记：失败，已保留原始记录")
    advice = model_advice(config, mi, xunji, context=lines)
    lines.append("教练建议：" + advice)
    progress = daily_progress(mi_cache_overview(today - timedelta(days=1)), today - timedelta(days=1))
    resend_date = today if daily_needs_resend(lines) else None
    title = f"健身日报 · {today.month}月{today.day}日"
    if dry_run:
        preview_report(title, lines, progress)
        return 0
    if not send_report(config, title, lines, request_id("daily", today.isoformat(), lines), progress, resend_date=resend_date):
        return 2
    meta_set("last_daily", today.isoformat())
    if body_change:
        meta_set("last_body_measurement", body_change["timestamp"])
    return 0


def card_action(entry: dict[str, Any], chat_id: str, not_before: datetime) -> tuple[str, str] | None:
    if entry.get("phase") != "cardAction" or entry.get("event") != "cmd" or entry.get("scope") != chat_id:
        return None
    match = re.fullmatch(r"bodycoach\.resend\.(\d{8})", str(entry.get("cmd", "")))
    if not match:
        return None
    try:
        timestamp = datetime.fromisoformat(str(entry.get("ts", "")).replace("Z", "+00:00"))
        if timestamp.tzinfo:
            timestamp = timestamp.astimezone()
        if timestamp < not_before or datetime.strptime(match.group(1), "%Y%m%d").date() != date.today():
            return None
    except (TypeError, ValueError):
        return None
    return match.group(1), f"{entry.get('ts')}|{entry.get('msgId')}|{entry.get('cmd')}"


def run_card_actions(watch: bool = False) -> int:
    ensure_lark_channel_env()
    config = load_config()
    log_dir = Path(os.environ["LARK_CHANNEL_HOME"]) / "profiles" / os.environ["LARK_CHANNEL_PROFILE"] / "logs"
    started = datetime.now().astimezone()
    while True:
        latest: tuple[datetime, str] | None = None
        for path in log_dir.glob("bridge-*.jsonl"):
            if path.stat().st_mtime < time.time() - 86400:
                continue
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    entry = json.loads(line)
                    action = card_action(entry, config["chat_id"], started)
                    if action:
                        timestamp = datetime.fromisoformat(str(entry["ts"]).replace("Z", "+00:00"))
                        latest = max(latest or (timestamp, action[1]), (timestamp, action[1]))
                except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                    continue
        if latest and meta_get("last_card_action") != latest[1] and run_daily(force=True) == 0:
            meta_set("last_card_action", latest[1])
        if not watch:
            return 0
        time.sleep(3)


def run_weekly(dry_run: bool = False) -> int:
    config = load_config()
    today = date.today()
    _, latest_end = weekly_period(today)
    last_raw = meta_get("last_weekly")
    last = date.fromisoformat(last_raw) if last_raw else None
    for period_end in pending_week_ends(last, latest_end):
        period_start = period_end - timedelta(days=6)
        mi = mi_snapshot(config, 13, period_end)
        xunji = xunji_snapshot(period_end, weekly=True)
        if not dry_run:
            cache_xunji_nutrition_targets(xunji.get("diet", {}))
        title = f"健身周报 · {period_start.month}月{period_start.day}日—{period_end.month}月{period_end.day}日"
        facts = weekly_summary(mi, xunji, period_start, period_end)
        next_plan = next_week_training_plan(mi, xunji, period_end + timedelta(days=1))
        context = [*facts, "下周训练：" + next_plan, weekly_template_context()]
        analysis, template_decision = split_weekly_advice(model_advice(config, mi, xunji, weekly=True, context=context))
        lines = [
            f"周期：{period_start.isoformat()} 至 {period_end.isoformat()}",
            *facts,
            "下周训练：" + next_plan,
            "模板判断：" + template_decision,
            "教练分析：" + analysis,
        ]
        if dry_run:
            preview_report(title, lines)
            continue
        subtitle = f"{period_start.isoformat()} — {period_end.isoformat()}"
        if not send_report(config, title, lines, request_id("weekly", period_end.isoformat(), lines), subtitle=subtitle):
            return 2
        meta_set("last_weekly", period_end.isoformat())
    return 0


def run_meal_reminder(dry_run: bool = False, force: bool = False) -> int:
    config = load_config()
    today = date.today()
    try:
        diet = post_json(
            "https://eatings.xunjiapp.cn/open/food/query_gzip",
            {"start_date": (today - timedelta(days=30)).isoformat(), "end_date": today.isoformat(), "include_detail": True},
            "xunji_diet_key",
        )
    except Exception:
        return 2
    missing = missing_meals(diet, today)
    if not missing and not force:
        return 0
    lines = [f"未记录：{'、'.join(missing)}", "如已用餐，请把食物和大致份量发给我；未用餐可忽略。"]
    form_card = None
    if config.get("meal_owner_id"):
        from meal_forms import build_form
        form_card, _ = build_form(config, diet, today, persist=not dry_run)
    if dry_run:
        preview_report("三餐记录提醒", lines)
        if form_card:
            print(json.dumps(form_card, ensure_ascii=False, indent=2))
        return 0
    return 0 if send_report(config, "三餐记录提醒", lines, request_id("meal", today.isoformat(), form_card or missing), subtitle=today.isoformat(), card_override=form_card) else 2


def write_food(path: Path, source_id: str) -> int:
    payload = json.loads(path.read_text(encoding="utf-8"))
    try:
        foods = normalize_food_meal_types(normalize_food_units(payload.get("foods", [])))
    except ValueError as exc:
        print(f"餐次无效：{exc}；未写入。")
        return 3
    if not foods or not all(diet_auto_allowed(food) and food.get("ntr") for food in foods):
        print("需要明确餐次、食物、数量、单位和营养估算；未写入。")
        return 3
    rid = request_id("diet", source_id, foods)
    with db() as conn:
        if conn.execute("select 1 from writes where request_id=? and status='ok'", (rid,)).fetchone():
            print("已处理，未重复写入。")
            return 0
    result = post_json("https://eatings.xunjiapp.cn/open/food/upsert_gzip", {"client_request_id": rid, "dry_run": False, "foods": foods}, "xunji_diet_key")
    with db() as conn:
        conn.execute("insert or replace into writes(request_id,status,response) values(?,?,?)", (rid, "ok", json.dumps(compact_data(result), ensure_ascii=False)))
    day = date.fromisoformat(foods[0].get("date", date.today().isoformat()))
    try:
        diet = post_json("https://eatings.xunjiapp.cn/open/food/query_gzip", xunji_food_query_payload(day), "xunji_diet_key")
    except Exception:
        written_day = result.get("res", {}).get("day", {})
        diet = {"res": {"days": [written_day] if written_day else []}}
    cache_xunji_nutrition_targets(diet)
    print(json.dumps({"request_id": rid, "written": len(foods), "feedback": meal_feedback(diet, day, foods)}, ensure_ascii=False))
    return 0


def doctor() -> int:
    config = load_config()
    commands = {name: bool(shutil.which(value) or Path(value).exists()) for name, value in (("mi", config["mi_cli"]), ("lark", config["lark_cli"]), ("codex", config["codex_cli"]))}
    if commands["mi"]:
        try:
            commands["mi"] = run_process([config["mi_cli"], "--help"], capture_output=True, timeout=15).returncode == 0
        except (OSError, subprocess.SubprocessError):
            commands["mi"] = False
    secrets = {name: bool(secret_get(name)) for name in ("xunji_train_key", "xunji_diet_key", "xunji_food_search_key", "xunji_body_key", "xunji_template_key")}
    try:
        from mi_fitness_mcp.auth import load_mi_fitness_token

        user_id, pass_token = load_mi_fitness_token()
        mi_authenticated = bool(user_id and pass_token)
    except Exception:
        mi_authenticated = False
    with db() as conn:
        history = {
            "meta": conn.execute("select count(*) from meta").fetchone()[0],
            "writes": conn.execute("select count(*) from writes").fetchone()[0],
            "knowledge": conn.execute("select count(*) from knowledge_entries").fetchone()[0],
        }
    print(json.dumps({"commands": commands, "mi_authenticated": mi_authenticated, "secrets": secrets, "chat_id": bool(config.get("chat_id")), "model": model_diagnostic(config), "state": str(STATE_PATH), "knowledge": knowledge_status(), "history": history}, ensure_ascii=False, indent=2))
    return 0 if all(commands.values()) and all(secrets.values()) and mi_authenticated else 1


def plan_preview() -> str:
    preview = {
        "mode": "template_library",
        "templates": {split: strength_template_plan(split) for split in stable_training_templates()},
        "fixed_activities": initial_week_plan(),
        "rule": "模板仅供参考；日报依据近7天训练、活动和恢复推荐项目，不自动推进顺序",
    }
    text = json.dumps(preview, ensure_ascii=False, indent=2)
    print(text)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def self_check(data_dir: Path) -> int:
    """Run the one portable runtime check shipped with the coach."""
    set_data_dir(data_dir)
    with patch.object(subprocess, "run") as process_run:
        run_process(["self-check"])
        expected = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        assert process_run.call_args.kwargs.get("creationflags", 0) == expected
    print("self-check: subprocess-window ok")
    with db() as conn:
        assert conn.execute("select 1").fetchone() == (1,)
    assert STATE_PATH == data_dir.resolve() / "private.db"
    with patch.dict(os.environ, {"BODY_FITNESS_DATA_DIR": ""}):
        assert _default_data_dir() == DEFAULT_DATA_DIR.resolve()
    print("self-check: private-db-path ok")
    original = DATA_DIR
    with tempfile.TemporaryDirectory(prefix="body coach migration ") as temp:
        root = Path(temp)
        legacy = root / "legacy"
        (legacy / "data").mkdir(parents=True)
        (legacy / "config.json").write_text(
            json.dumps({"chat_id": "chat-test", "body_profile": {"test_only": True}, "timezone": "Asia/Shanghai"}),
            encoding="utf-8",
        )
        with closing(sqlite3.connect(legacy / "data" / "state.db")) as conn:
            conn.execute("create table meta (key text primary key, value text not null)")
            conn.execute("create table writes (request_id text primary key, status text not null, response text)")
            conn.execute("insert into meta values ('keep', 'legacy')")
            conn.execute("insert into writes values ('one', 'ok', '{}')")
            conn.commit()
        set_data_dir(root / "destination")
        meta_set("keep", "newer")
        first = migrate_legacy(legacy)
        second = migrate_legacy(legacy)
        with db() as conn:
            assert conn.execute("select count(*) from writes").fetchone() == (1,)
        assert meta_get("keep") == "newer"
        assert load_config()["chat_id"] == "chat-test"
        assert first["writes"] == 1 and second["writes"] == 0
    set_data_dir(original)
    print("self-check: legacy-migration ok")
    with tempfile.TemporaryDirectory(prefix="body knowledge ") as temp:
        root = Path(temp)
        set_data_dir(root / "private")
        source = root / (("a" * 64) + ".pdf")
        source.write_bytes(b"%PDF-1.4\n% self-check only\n")
        first_payload = root / "first.json"
        first_payload.write_text(
            json.dumps(
                {
                    "record_date": "2026-01-01", "title": "首次化验", "category": "检验检查", "tags": ["血脂"],
                    "facts": ["来源事实"], "analysis": ["仅用于自检"], "uncertainty": ["非真实报告"],
                    "current": {"最近检查": "2026-01-01"}, "page_count": 1, "pages_processed": [1],
                    "metrics": [{"name": "LDL-C", "value": 3.1, "unit": "mmol/L", "reference_range": "<3.4", "page": 1}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        second_payload = root / "second.json"
        second_payload.write_text(
            json.dumps(
                {
                    "record_date": "2026-02-01", "title": "复查", "category": "检验检查", "tags": ["血脂"],
                    "facts": ["复查来源事实"], "metrics": [{"name": "LDL-C", "value": 3.4, "unit": "mmol/L", "page": 1}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        assert add_knowledge(first_payload, "self-check-1", [source], no_sync=True) == 0
        assert add_knowledge(second_payload, "self-check-2", [source], no_sync=True) == 0
        found = knowledge_search("LDL-C")
        assert len(found) == 2 and any("3.1 → 3.4" in item for item in found[0]["comparison"])
        with db() as conn:
            assert conn.execute("select count(*) from knowledge_sources").fetchone()[0] == 1
            stored_name = conn.execute("select stored_name from knowledge_sources").fetchone()[0]
        assert "首次化验" in stored_name and ("a" * 32) not in stored_name
        meta_set("training_manual_lark_doc", "https://example.feishu.cn/docx/manual")
        document = render_knowledge_document().read_text(encoding="utf-8")
        assert "[打开飞书文档](https://example.feishu.cn/docx/manual)" in document
        assert "## 当前概况" in document and "## 分类索引" in document and "3.1 → 3.4" in document
    set_data_dir(original)
    print("self-check: private-knowledge ok")
    fake_search = "0123456789abcdef" * 2
    fake_llm = "xjllm_" + "test-token"
    tokens = unique_tokens({"text": f"Bearer {fake_search} {fake_llm}"})
    assert tokens == [fake_llm, fake_search]
    previous = os.environ.get("LARK_CHANNEL_PROFILE")
    os.environ["LARK_CHANNEL_PROFILE"] = "keep-me"
    ensure_lark_channel_env("ignored")
    assert os.environ["LARK_CHANNEL_PROFILE"] == "keep-me"
    if previous is None:
        del os.environ["LARK_CHANNEL_PROFILE"]
    else:
        os.environ["LARK_CHANNEL_PROFILE"] = previous
    print("self-check: onboarding-and-bridge-env ok")
    assert weekly_period(date(2026, 10, 11)) == (date(2026, 10, 5), date(2026, 10, 11))
    assert weekly_period(date(2026, 10, 12)) == (date(2026, 10, 5), date(2026, 10, 11))
    assert pending_week_ends(None, date(2026, 10, 11)) == [date(2026, 10, 11)]
    assert pending_week_ends(date(2026, 9, 27), date(2026, 10, 11)) == [date(2026, 10, 4), date(2026, 10, 11)]
    meals = normalize_food_meal_types([{"meal_type": "早餐"}, {"meal_type": "午餐"}, {"meal_type": "晚餐"}])
    assert [item["meal_type"] for item in meals] == ["breakfast", "lunch", "dinner"]
    try:
        normalize_food_meal_types([{"meal_type": "早午餐"}])
        raise AssertionError("unknown meal type must be rejected")
    except ValueError:
        pass
    staged_sleep = {
        "duration_minutes": 498,
        "time_asleep_minutes": 373,
        "time_awake_minutes": 125,
        "stages": json.dumps([{"stage": "light", "minutes": 373}, {"stage": "awake", "minutes": 125}]),
    }
    assert sleep_asleep_minutes(staged_sleep) == 373
    conflicting_sleep = {
        "duration_minutes": 466,
        "time_asleep_minutes": 465,
        "time_awake_minutes": 1,
        "stages": json.dumps([{"stage": "light", "minutes": 369}, {"stage": "awake", "minutes": 98}]),
    }
    assert sleep_asleep_minutes(conflicting_sleep) == 465
    assert sleep_asleep_minutes({"duration_minutes": 464, "time_asleep_minutes": 464, "stages": '[{"stage":"light","minutes":464}]'}) == 464
    with sqlite3.connect(":memory:") as sleep_conn:
        sleep_conn.row_factory = sqlite3.Row
        sleep_conn.execute(
            "create table sleep_sessions (start_at text,end_at text,duration_minutes integer,time_asleep_minutes integer,time_awake_minutes integer,sleep_score integer,is_nap integer,stages text)"
        )
        sleep_conn.execute(
            "insert into sleep_sessions values (?,?,?,?,?,?,?,?)",
            ("2026-10-16T00:58:00+08:00", "2026-10-17T09:05:00+08:00", 487, 487, 0, None, 0, "[]"),
        )
        assert _sleep_session(sleep_conn, date(2026, 10, 17)) is None
        sleep_conn.execute(
            "insert into sleep_sessions values (?,?,?,?,?,?,?,?)",
            ("2026-10-18T00:30:00+08:00", "2026-10-18T08:30:00+08:00", 480, 480, 0, None, 0, "[]"),
        )
        assert _sleep_session(sleep_conn, date(2026, 10, 17))["end_at"].startswith("2026-10-18")
    partial_day = {
        "activity": {"date": "2026-10-17", "steps": 54},
        "sleep": {"end_at": "2026-10-17T09:05:00+08:00", "time_asleep_minutes": 487},
        "heart": {"date": "2026-10-17", "min_bpm": 56, "max_bpm": 88, "resting_bpm": 64, "last_sample": "2026-10-17T09:40:00+08:00"},
    }
    assert mi_day_incomplete(partial_day, date(2026, 10, 17))
    assert not mi_day_incomplete({"heart": {"last_sample": "2026-10-17T23:40:00+08:00"}}, date(2026, 10, 17))
    partial_progress = daily_progress(partial_day, date(2026, 10, 17))
    assert all(item["progress"] == 0 for item in partial_progress)
    assert "subtitle" not in report_card("健身日报 · 10月11日", [])["header"]
    resend_card = report_card("健身日报", ["睡眠数据缺失"], resend_date=date(2026, 10, 18))
    assert resend_card["body"]["elements"][-1]["behaviors"][0]["value"]["cmd"] == "bodycoach.resend.20261018"
    assert daily_needs_resend(["小米数据：昨日活动与心率不完整"])
    assert daily_needs_resend(["睡眠数据缺失：同步后重发"])
    assert not daily_needs_resend(["睡眠：7小时", "静息心率：62 bpm"])
    assert not daily_report_allowed(datetime(2026, 10, 22, 1, 30))
    assert daily_report_allowed(datetime(2026, 10, 22, 9, 30))
    assert daily_report_allowed(datetime(2026, 10, 22, 1, 30), force=True)
    now = datetime.now().astimezone()
    action_entry = {"phase": "cardAction", "event": "cmd", "scope": "chat-test", "cmd": f"bodycoach.resend.{date.today():%Y%m%d}", "ts": now.isoformat(), "msgId": "m1"}
    assert card_action(action_entry, "chat-test", now - timedelta(seconds=1))[0] == f"{date.today():%Y%m%d}"
    assert card_action(action_entry, "other-chat", now - timedelta(seconds=1)) is None
    daily_prompt = advice_prompt({"raw": "mi"}, {"raw": "xunji"}, context=["已校验汇总"])
    trained_prompt = advice_prompt({"raw": "mi"}, {"raw": "xunji"}, context=["昨日运动：户外骑行 60分钟", "昨日完成：无训练记录"])
    weekly_prompt = advice_prompt({"raw": "mi"}, {"raw": "xunji"}, weekly=True, context=["趋势汇总"])
    assert '"mi"' not in daily_prompt and '"xunji"' not in daily_prompt
    assert '"mi"' not in weekly_prompt and '"xunji"' not in weekly_prompt
    assert not yesterday_trained(["昨日运动：暂无", "昨日完成：无训练记录"])
    assert yesterday_trained(["昨日运动：户外骑行 60分钟", "昨日完成：无训练记录"])
    assert '"yesterday_trained": true' in trained_prompt
    fake_week = {
        "activity": {"steps": 8000, "active_kcal": 400, "distance_m": 6000},
        "sleep": {"time_asleep_minutes": 450},
        "heart": {"resting_bpm": 60},
        "body": {},
    }
    fake_mi = {"status": "ok", "data": {"query_workouts": {"data": {"workouts": [{"workout_id": "ride-1", "activity_type": "outdoor_riding", "start_at": "2026-10-06T18:00:00+08:00", "duration_minutes": 60, "distance_m": 15000, "calories_kcal": 420}]}}}}
    fake_diet = {"res": {"days": [{"date": "2026-10-05", "totals": {"totalCal": 2000, "totalProtein": 150, "totalCarb": 220, "totalFat": 60}}]}}
    with patch(__name__ + ".mi_cache_overview", return_value=fake_week):
        week = weekly_summary(fake_mi, {"training": [], "diet": fake_diet}, date(2026, 10, 5), date(2026, 10, 11))
    assert "活动：活动记录7天，日均步数8000，较上周持平，活动热量合计2800kcal，距离合计42.0km" in week
    assert "训练：小米记录1次/60分钟，训记记录0项，小米较上周增加1次" in week
    assert "运动项目：小米 户外骑行 1次/60分钟/15.0km/420kcal；训记 暂无" in week
    assert "营养：记录1天，日均热量2000kcal，日均蛋白质150g，日均碳水220g，日均脂肪60g" in week
    with patch(__name__ + ".mi_cache_overview", return_value=fake_week):
        recommendation = daily_training_recommendation(date(2026, 10, 14), fake_mi, {"training": []})
        plan = next_week_training_plan(fake_mi, {"training": []}, date(2026, 10, 12))
    assert "力量训练" in recommendation and "×" not in recommendation and "组" not in recommendation
    assert "周末游泳与BODY PUMP" in plan and "动作从模板库选择" in plan and "轮到" not in plan
    assert "户外骑行 60分钟" in workout_brief(fake_mi, date(2026, 10, 6))
    strength_mi = {"data": {"query_workouts": {"data": {"workouts": [{"activity_type": "strength_training", "start_at": "2020-01-02T18:00:00+08:00", "duration_minutes": 40, "calories_kcal": 250, "avg_heart_rate_bpm": 110, "max_heart_rate_bpm": 145}]}}}}
    assert workout_brief(strength_mi, date(2020, 1, 2)) == "力量训练 40分钟 · 250kcal · 心率110/145"
    assert mi_workouts_for_day(fake_mi, date(2026, 10, 6))[0]["activity_type"] == "outdoor_riding"
    analysis, decision = split_weekly_advice("恢复：稳定。模板判断：保持当前模板；证据不足。")
    assert analysis == "恢复：稳定。" and decision.startswith("保持现有模板库")
    weekly_card = report_card("健身周报", ["下周训练：" + plan, "模板判断：" + decision, "教练分析：恢复：稳定。"])
    assert any("下周执行方案" in json.dumps(element, ensure_ascii=False) for element in weekly_card["body"]["elements"])
    print("self-check: report-period-and-prompt ok")
    assert model_diagnostic({"model_analysis": False, "codex_cli": "missing"})["reason"] == "disabled"
    assert model_diagnostic({"model_analysis": True, "codex_cli": "missing"})["reason"] == "missing_cli"
    original_model_error = meta_get("last_model_error")
    try:
        meta_set("last_model_error", json.dumps({"reason": "process_failed", "exit_code": 7, "detail": "safe"}))
        diagnostic = model_diagnostic({"model_analysis": True, "codex_cli": sys.executable})
        assert diagnostic["reason"] == "process_failed" and diagnostic["exit_code"] == 7
    finally:
        with db() as conn:
            if original_model_error is None:
                conn.execute("delete from meta where key='last_model_error'")
            else:
                conn.execute("insert or replace into meta(key,value) values('last_model_error',?)", (original_model_error,))
    print("self-check: model-diagnostic ok")
    model_attempts = [0]

    def retrying_model(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        model_attempts[0] += 1
        if model_attempts[0] == 1:
            raise subprocess.TimeoutExpired(command, MODEL_ANALYSIS_TIMEOUT_SECONDS)
        model_output = Path(command[command.index("-o") + 1])
        model_output.write_text("第二次成功", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    with patch(__name__ + ".run_process", side_effect=retrying_model), patch(__name__ + ".meta_set") as saved_meta:
        advice = model_advice(
            {"model_analysis": True, "codex_cli": sys.executable}, {}, {},
            context=["昨日运动：力量训练 60分钟"],
        )
    assert advice == "第二次成功" and model_attempts[0] == MODEL_ANALYSIS_ATTEMPTS
    saved_meta.assert_called_once_with("last_model_error", "")
    print("self-check: model-retry ok")
    fake_cache = {"activity": {}, "sleep": {}, "heart": {}, "body": {}}
    assert xunji_food_query_payload(date(2026, 10, 19))["start_date"] == "2026-07-21"
    diet_with_prior_target = {
        "res": {
            "days": [
                {"date": "2026-10-09", "foods": {"limits": {"protein": 162, "carb": 216, "fat": 72}}},
                {
                    "date": "2026-10-19",
                    "totals": {"totalCal": 1437.315, "totalProtein": 71.424, "totalCarb": 154.866, "totalFat": 59.287},
                    "foods": {"limits": {"protein": 0, "carb": 0, "fat": 0}},
                },
            ]
        }
    }
    with patch(__name__ + ".mi_cache_overview", return_value=fake_cache):
        nutrition = local_summary({"status": "ok"}, {"training": [], "diet": diet_with_prior_target}, date(2026, 10, 20))
    assert "饮食热量：1437 / 2160 kcal" in nutrition
    assert "蛋白质：71 / 162 g" in nutrition
    with patch(__name__ + ".meta_get", return_value=json.dumps({"calories": 2160, "protein": 162, "carbs": 216, "fat": 72})):
        assert xunji_nutrition_targets({})["protein"] == 162
    with patch(__name__ + ".meta_set") as target_cache:
        assert cache_xunji_nutrition_targets(diet_with_prior_target)["calories"] == 2160
        target_cache.assert_called_once()
    print("self-check: nutrition-target-fallback ok")
    fake_xunji = {"training": [], "diet": {}, "body": {}}
    fake_config = {"model_analysis": False, "codex_cli": "missing", "chat_id": "chat-test", "lark_cli": "lark-cli"}
    with (
        patch(__name__ + ".load_config", return_value=fake_config),
        patch(__name__ + ".mi_snapshot", return_value={}) as mi_mock,
        patch(__name__ + ".xunji_snapshot", return_value=fake_xunji),
        patch(__name__ + ".mi_cache_overview", return_value=fake_cache),
        patch(__name__ + ".mi_body_history", return_value=[]),
        patch(__name__ + ".post_json", return_value={"res": {"days": []}}),
        patch(__name__ + ".meta_get", return_value=None),
        patch(__name__ + ".send_report", side_effect=AssertionError("dry-run sent a message")),
        patch(__name__ + ".sync_mi_workouts", side_effect=AssertionError("dry-run wrote a workout")),
        patch(__name__ + ".meta_set", side_effect=AssertionError("dry-run changed state")),
    ):
        assert run_daily(force=True, dry_run=True) == 0
        assert run_weekly(dry_run=True) == 0
        assert run_meal_reminder(dry_run=True) == 0
        assert mi_mock.call_args_list[0].args[1] == 6
        assert mi_mock.call_args_list[1].args[1] == 13
    print("self-check: report-dry-run ok")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Local personal fitness coach")
    parser.add_argument("--data-dir", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor")
    daily = sub.add_parser("daily")
    daily.add_argument("--force", action="store_true")
    daily.add_argument("--dry-run", action="store_true")
    weekly = sub.add_parser("weekly")
    weekly.add_argument("--dry-run", action="store_true")
    meal = sub.add_parser("meal-reminder")
    meal.add_argument("--dry-run", action="store_true")
    meal.add_argument("--force", action="store_true", help="Send a card for additional food even when all three meals are recorded")
    actions = sub.add_parser("card-actions")
    actions.add_argument("--watch", action="store_true")
    food = sub.add_parser("food")
    food.add_argument("--json-file", type=Path, required=True)
    food.add_argument("--source-id", required=True)
    secret = sub.add_parser("set-secret")
    secret.add_argument("name", choices=["xunji_train_key", "xunji_diet_key", "xunji_food_search_key", "xunji_body_key", "xunji_template_key"])
    sub.add_parser("plan-preview")
    sub.add_parser("self-check")
    migrate = sub.add_parser("migrate")
    migrate.add_argument("--legacy-root", type=Path, required=True)
    login = sub.add_parser("login-xiaomi")
    login.add_argument("--base-url", default="http://127.0.0.1:8321")
    login.add_argument("--timeout", type=int, default=300)
    keys = sub.add_parser("import-xunji-keys")
    keys.add_argument("--chat-id")
    keys.add_argument("--message-id", action="append", default=[])
    keys.add_argument("--start", required=True)
    keys.add_argument("--inspect", action="store_true")
    knowledge = sub.add_parser("knowledge", help="Manage the private body knowledge base")
    knowledge_sub = knowledge.add_subparsers(dest="knowledge_command", required=True)
    knowledge_sub.add_parser("status")
    knowledge_sub.add_parser("show")
    knowledge_search_parser = knowledge_sub.add_parser("search")
    knowledge_search_parser.add_argument("--query", default="")
    knowledge_search_parser.add_argument("--category", default="")
    knowledge_search_parser.add_argument("--limit", type=int, default=10)
    knowledge_add_parser = knowledge_sub.add_parser("add")
    knowledge_add_parser.add_argument("--json-file", type=Path, required=True)
    knowledge_add_parser.add_argument("--source-id", required=True)
    knowledge_add_parser.add_argument("--source", type=Path, action="append", default=[])
    knowledge_add_parser.add_argument("--no-sync", action="store_true")
    knowledge_sync_parser = knowledge_sub.add_parser("sync")
    knowledge_sync_parser.add_argument("--create", action="store_true")
    knowledge_sync_parser.add_argument("--force", action="store_true")
    knowledge_sync_parser.add_argument("--doc", help="Existing Lark document URL or token")
    knowledge_sync_parser.add_argument("--manual-doc", help="Living Lark training manual URL")
    args = parser.parse_args()
    set_data_dir(args.data_dir or _default_data_dir())
    if args.command == "self-check":
        return self_check(DATA_DIR)
    if args.command == "migrate":
        print(json.dumps(migrate_legacy(args.legacy_root), sort_keys=True))
        return 0
    if args.command == "login-xiaomi":
        return login_xiaomi(args.base_url, args.timeout)
    if args.command == "import-xunji-keys":
        mappings = dict(item.split("=", 1) for item in args.message_id if "=" in item)
        return import_xunji_keys(args.chat_id or load_config().get("chat_id", ""), mappings, args.start, args.inspect)
    if args.command == "doctor":
        return doctor()
    if args.command == "knowledge":
        if args.knowledge_command == "status":
            print(json.dumps(knowledge_status(), ensure_ascii=False, indent=2))
            return 0
        if args.knowledge_command == "show":
            print(render_knowledge_document().read_text(encoding="utf-8"))
            return 0
        if args.knowledge_command == "search":
            print(json.dumps(knowledge_search(args.query, args.category, args.limit), ensure_ascii=False, indent=2))
            return 0
        if args.knowledge_command == "add":
            return add_knowledge(args.json_file, args.source_id, args.source, args.no_sync)
        if args.knowledge_command == "sync":
            if args.doc:
                meta_set("knowledge_lark_doc", args.doc.strip())
                meta_set("knowledge_lark_hash", "")
            if args.manual_doc:
                meta_set("training_manual_lark_doc", args.manual_doc.strip())
                meta_set("knowledge_lark_hash", "")
            result = sync_knowledge_document(args.create, args.force)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["status"] in {"ok", "unchanged"} else 2
    if args.command == "daily":
        return run_daily(args.force, args.dry_run)
    if args.command == "weekly":
        return run_weekly(args.dry_run)
    if args.command == "meal-reminder":
        return run_meal_reminder(args.dry_run, args.force)
    if args.command == "card-actions":
        return run_card_actions(args.watch)
    if args.command == "food":
        return write_food(args.json_file, args.source_id)
    if args.command == "set-secret":
        secret_set(args.name, getpass.getpass(f"{args.name}: "))
        return 0
    if args.command == "plan-preview":
        print("confirmation_id=" + plan_preview())
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
