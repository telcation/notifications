"""リマインダー管理Web GUI(Flask)

backup-server上で常駐させ、同一LAN内のブラウザから
件名・通知日時・繰り返し(n日ごと/nヶ月ごと/n年ごと/1回のみ)・有効/無効を編集する。
あわせて、カレンダー印刷(calendar_print_sa.py)をボタン1つで再実行する機能も提供する
(プリンターの電源が入っていなかった等の理由で失敗した際、SSHせずに再印刷できるようにするため)。

開発用の簡易起動:
  python reminder_web.py           # http://<backup-serverのIP>:6001 で待受

本番運用は systemd (reminder-web.service) 経由での常駐を推奨(README参照)。
"""
import contextlib
import io
from datetime import datetime

from flask import Flask, redirect, render_template, request, url_for

from reminders_store import (
    REPEAT_UNIT_CHOICES,
    REPEAT_UNIT_LABELS,
    find_reminder,
    format_repeat_label,
    load_reminders,
    new_id,
    save_reminders,
)
from send_reminder import next_notification
import calendar_print_sa

app = Flask(__name__)

WEEKDAY_NAMES = ["月", "火", "水", "木", "金", "土", "日"]


def format_next(dt: datetime | None) -> str:
    """次回の予定の表示(例: 2026-12-28（月）09:00)。予定がなければ「なし」"""
    if dt is None:
        return "なし"
    return f"{dt:%Y-%m-%d}（{WEEKDAY_NAMES[dt.weekday()]}）{dt:%H:%M}"


@app.route("/")
def index():
    now = datetime.now()
    rows = [(r, next_notification(r, now)) for r in load_reminders()]
    # 次回の予定が早い順。予定がないものは後ろに、登録した通知日時の順で並べる
    rows.sort(key=lambda x: (x[1] is None, x[1] or now, x[0].get("notify_datetime", "")))
    return render_template(
        "index.html",
        rows=rows,
        format_next=format_next,
        format_repeat_label=format_repeat_label,
    )


@app.route("/add", methods=["GET", "POST"])
def add():
    if request.method == "GET":
        return render_template(
            "form.html",
            mode="add",
            reminder=None,
            repeat_unit_choices=REPEAT_UNIT_CHOICES,
            repeat_unit_labels=REPEAT_UNIT_LABELS,
            error=None,
        )

    message = request.form.get("message", "").strip()
    notify_datetime = request.form.get("notify_datetime", "").strip()
    repeat_unit = request.form.get("repeat_unit", "none")
    repeat_interval_raw = request.form.get("repeat_interval", "1").strip()

    error, repeat_interval = validate_input(message, notify_datetime, repeat_unit, repeat_interval_raw)
    if error:
        return render_template(
            "form.html",
            mode="add",
            reminder={
                "message": message,
                "notify_datetime": notify_datetime,
                "repeat_unit": repeat_unit,
                "repeat_interval": repeat_interval_raw,
            },
            repeat_unit_choices=REPEAT_UNIT_CHOICES,
            repeat_unit_labels=REPEAT_UNIT_LABELS,
            error=error,
        )

    reminders = load_reminders()
    reminders.append({
        "id": new_id(),
        "message": message,
        "notify_datetime": notify_datetime,
        "repeat_unit": repeat_unit,
        "repeat_interval": repeat_interval,
        "enabled": True,
        "cycle_start": None,
        "active": True,
    })
    save_reminders(reminders)
    return redirect(url_for("index"))


@app.route("/edit/<reminder_id>", methods=["GET", "POST"])
def edit(reminder_id):
    reminders = load_reminders()
    reminder = find_reminder(reminders, reminder_id)
    if reminder is None:
        return "指定されたリマインダーが見つかりません。", 404

    if request.method == "GET":
        return render_template(
            "form.html",
            mode="edit",
            reminder=reminder,
            repeat_unit_choices=REPEAT_UNIT_CHOICES,
            repeat_unit_labels=REPEAT_UNIT_LABELS,
            error=None,
        )

    message = request.form.get("message", "").strip()
    notify_datetime = request.form.get("notify_datetime", "").strip()
    repeat_unit = request.form.get("repeat_unit", "none")
    repeat_interval_raw = request.form.get("repeat_interval", "1").strip()

    error, repeat_interval = validate_input(message, notify_datetime, repeat_unit, repeat_interval_raw)
    if error:
        return render_template(
            "form.html",
            mode="edit",
            reminder={
                "id": reminder_id,
                "message": message,
                "notify_datetime": notify_datetime,
                "repeat_unit": repeat_unit,
                "repeat_interval": repeat_interval_raw,
            },
            repeat_unit_choices=REPEAT_UNIT_CHOICES,
            repeat_unit_labels=REPEAT_UNIT_LABELS,
            error=error,
        )

    reminder["message"] = message
    reminder["notify_datetime"] = notify_datetime
    reminder["repeat_unit"] = repeat_unit
    reminder["repeat_interval"] = repeat_interval
    # 内容を変更した場合、次の該当時刻に必ず送信されるよう周期状態をリセットする
    reminder["enabled"] = True
    reminder["cycle_start"] = None
    save_reminders(reminders)
    return redirect(url_for("index"))


@app.route("/toggle/<reminder_id>", methods=["POST"])
def toggle(reminder_id):
    """スヌーズ状態(enabled)を切り替える(「スヌーズON」「スヌーズOFF」ボタン。表示はいまの状態)。"""
    reminders = load_reminders()
    reminder = find_reminder(reminders, reminder_id)
    if reminder is None:
        return "指定されたリマインダーが見つかりません。", 404
    reminder["enabled"] = not reminder.get("enabled", False)
    save_reminders(reminders)
    return redirect(url_for("index"))


@app.route("/toggle_active/<reminder_id>", methods=["POST"])
def toggle_active(reminder_id):
    """リマインダー自体の有効/無効(active)を切り替える(「状態」列のボタン)。"""
    reminders = load_reminders()
    reminder = find_reminder(reminders, reminder_id)
    if reminder is None:
        return "指定されたリマインダーが見つかりません。", 404
    reminder["active"] = not reminder.get("active", True)
    save_reminders(reminders)
    return redirect(url_for("index"))


@app.route("/delete/<reminder_id>", methods=["POST"])
def delete(reminder_id):
    reminders = load_reminders()
    reminders = [r for r in reminders if r["id"] != reminder_id]
    save_reminders(reminders)
    return redirect(url_for("index"))


@app.route("/calendar/reprint", methods=["GET", "POST"])
def calendar_reprint():
    if request.method == "GET":
        return render_template("calendar_reprint.html", result=None)

    # calendar_print_sa.main() は成功/失敗どちらの場合も内部でLINE通知まで行うため、
    # ここでは実行結果(標準出力)をそのまま画面にも表示するだけでよい。
    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output):
            calendar_print_sa.main()
    except Exception as e:
        print(f"予期しないエラー: {e}", file=output)

    return render_template("calendar_reprint.html", result=output.getvalue())


def validate_input(message: str, notify_datetime: str, repeat_unit: str, repeat_interval_raw: str):
    """(エラーメッセージ or None, 検証済みrepeat_interval:int) を返す"""
    if not message:
        return "件名を入力してください。", None
    try:
        datetime.fromisoformat(notify_datetime)
    except ValueError:
        return "通知日時の形式が正しくありません。", None
    if repeat_unit not in REPEAT_UNIT_CHOICES:
        return "繰り返し単位の指定が正しくありません。", None

    if repeat_unit == "none":
        return None, 1

    try:
        repeat_interval = int(repeat_interval_raw)
    except (TypeError, ValueError):
        return "繰り返し間隔は整数で入力してください。", None
    if repeat_interval < 1:
        return "繰り返し間隔は1以上で入力してください。", None

    return None, repeat_interval


if __name__ == "__main__":
    # LAN内の他端末からアクセスできるよう 0.0.0.0 で待受
    # 5001 は、本番を代わりに動かすときに受講者画面(students)が使うので、使わない
    app.run(host="0.0.0.0", port=6001, debug=False)
