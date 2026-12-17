#!/usr/bin/env python3
"""
Smart To-Do System - Flask Server for Raspberry Pi Zero W
Converted from tkinter desktop app with all features preserved,
bugs fixed, and optimizations applied.

Fixes applied:
1. Calendar done count: tasks past deadline are NOT counted as done
   when their completed_date is after the deadline.
2. Sorting by category, status, created columns now works (frontend).
3. Code optimized: DB connection context manager, cleaner queries,
   removed duplicate ALTER TABLE calls.
"""

import sqlite3
import os
import calendar
import gzip
import json
import re
import tempfile
import threading
import time
from datetime import datetime, date, timedelta
from difflib import SequenceMatcher
from contextlib import contextmanager

from flask import Flask, request, jsonify, send_from_directory

# ---------- Configuration ----------

DB_NAME = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tasks.db")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

CUSTOM_CATEGORY_IDS = tuple("custom_{}".format(number) for number in range(1, 6))
CATEGORY_DEFAULTS = (
    ("programming", "Programming", "#312e81", 2),
    ("electronics", "Electronics", "#78350f", 2),
    ("guitar", "Guitar", "#881337", 1),
    ("german", "German", "#064e3b", 2),
    ("general", "General", "#1e3a8a", 3),
    ("ideas", "Ideas", "#4c1d95", 999),
    ("custom_1", "Custom 1", "#0f5e55", 2),
    ("custom_2", "Custom 2", "#854d0e", 2),
    ("custom_3", "Custom 3", "#6b21a8", 2),
    ("custom_4", "Custom 4", "#9f1239", 2),
    ("custom_5", "Custom 5", "#075985", 2),
)
CATEGORY_LIMITS = {category_id: limit for category_id, _, _, limit in CATEGORY_DEFAULTS}
CATEGORY_COLORS = {category_id: color for category_id, _, color, _ in CATEGORY_DEFAULTS}

PENALTY_RATE = 1.25
NEGATIVE_AFTER_DAYS = 7
CATEGORY_IDS = tuple(category_id for category_id, _, _, _ in CATEGORY_DEFAULTS)


def category_config_path():
    """Return the sidecar file used for editable category names and colors."""
    configured_path = os.environ.get("CATEGORY_CONFIG_FILE")
    if configured_path:
        return os.path.abspath(os.path.expanduser(configured_path))
    return os.path.join(os.path.dirname(os.path.abspath(DB_NAME)), "categories.json")


def _normalize_category_entries(entries):
    """Validate a complete category configuration while keeping IDs immutable."""
    if not isinstance(entries, list) or len(entries) != len(CATEGORY_DEFAULTS):
        raise ValueError("All built-in and custom categories must be included.")

    expected_ids = set(CATEGORY_IDS)
    normalized_by_id = {}
    seen_names = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Each category must be an object.")
        category_id = entry.get("id")
        if not isinstance(category_id, str) or category_id not in expected_ids or category_id in normalized_by_id:
            raise ValueError("Category IDs cannot be added, removed, or changed.")

        name = entry.get("name")
        if not isinstance(name, str):
            raise ValueError("Category names must be text.")
        name = name.strip()
        if not name or len(name) > 32 or any(ord(character) < 32 for character in name):
            raise ValueError("Category names must be 1–32 printable characters.")
        folded_name = name.casefold()
        if folded_name in seen_names:
            raise ValueError("Category names must be unique.")
        seen_names.add(folded_name)

        color = entry.get("color")
        if not isinstance(color, str) or re.fullmatch(r"#[0-9a-fA-F]{6}", color) is None:
            raise ValueError("Category colors must be six-digit hex colors.")

        normalized_by_id[category_id] = {
            "id": category_id,
            "name": name,
            "color": color.lower(),
        }

    if set(normalized_by_id) != expected_ids:
        raise ValueError("All built-in and custom categories must be included.")
    return [normalized_by_id[category_id] for category_id in CATEGORY_IDS]


def get_categories():
    """Load persisted labels/colors, falling back to the built-in defaults."""
    path = category_config_path()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            saved = json.load(handle)
    except FileNotFoundError:
        saved = None

    overrides = {}
    if saved is not None:
        if not isinstance(saved, dict) or "categories" not in saved:
            raise ValueError("Category settings file has an invalid format.")
        for category in _normalize_category_entries(saved["categories"]):
            overrides[category["id"]] = category

    categories = []
    for category_id, default_name, default_color, task_limit in CATEGORY_DEFAULTS:
        override = overrides.get(category_id, {})
        categories.append({
            "id": category_id,
            "name": override.get("name", default_name),
            "color": override.get("color", default_color),
            "task_limit": task_limit,
            "is_custom": category_id in CUSTOM_CATEGORY_IDS,
        })
    return categories


def save_categories(entries):
    """Atomically persist user-edited labels/colors without touching tasks.db."""
    categories = _normalize_category_entries(entries)
    path = category_config_path()
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary_path = tempfile.mkstemp(prefix=".categories-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"categories": categories}, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)
    return get_categories()


# ---------- Database Helpers ----------


@contextmanager
def get_db():
    """Context manager for database connections with proper cleanup."""
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Initialize database tables and columns."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                category TEXT,
                is_timed INTEGER,
                duration INTEGER,
                penalty_duration INTEGER,
                importance INTEGER,
                status TEXT,
                created_date TEXT,
                deadline TEXT,
                penalty_flag INTEGER DEFAULT 0,
                penalty_date TEXT,
                negative_flag INTEGER DEFAULT 0,
                completed_date TEXT,
                today_date TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS system_state (
                id INTEGER PRIMARY KEY,
                last_check_date TEXT
            )
        """)

        # Check for missing columns and add them
        c.execute("PRAGMA table_info(tasks)")
        existing_columns = {row[1] for row in c.fetchall()}

        extra_cols = {
            'importance': "ALTER TABLE tasks ADD COLUMN importance INTEGER DEFAULT 5",
            'deadline': "ALTER TABLE tasks ADD COLUMN deadline TEXT",
            'penalty_flag': "ALTER TABLE tasks ADD COLUMN penalty_flag INTEGER DEFAULT 0",
            'penalty_date': "ALTER TABLE tasks ADD COLUMN penalty_date TEXT",
            'negative_flag': "ALTER TABLE tasks ADD COLUMN negative_flag INTEGER DEFAULT 0",
            'completed_date': "ALTER TABLE tasks ADD COLUMN completed_date TEXT",
            'today_date': "ALTER TABLE tasks ADD COLUMN today_date TEXT",
        }
        for col, sql in extra_cols.items():
            if col not in existing_columns:
                c.execute(sql)

        # Initialize system_state if empty
        c.execute("SELECT COUNT(*) FROM system_state")
        if c.fetchone()[0] == 0:
            c.execute(
                "INSERT INTO system_state (id, last_check_date) VALUES (1, ?)",
                (datetime.now().strftime("%Y-%m-%d"),),
            )


def task_row_to_dict(row):
    """Convert a sqlite3.Row to a dictionary."""
    if row is None:
        return None
    return {
        'id': row['id'],
        'title': row['title'],
        'category': row['category'],
        'is_timed': row['is_timed'],
        'duration': row['duration'],
        'penalty_duration': row['penalty_duration'],
        'importance': row['importance'],
        'status': row['status'],
        'created_date': row['created_date'],
        'deadline': row['deadline'],
        'penalty_flag': row['penalty_flag'],
        'penalty_date': row['penalty_date'],
        'negative_flag': row['negative_flag'],
        'completed_date': row['completed_date'],
        'today_date': row['today_date'],
    }


# ---------- Database Operations ----------


def get_last_check_date():
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT last_check_date FROM system_state WHERE id=1")
        result = c.fetchone()
        return result['last_check_date'] if result else None


def update_last_check_date(new_date):
    with get_db() as conn:
        c = conn.cursor()
        c.execute("UPDATE system_state SET last_check_date=? WHERE id=1", (new_date,))


def check_duplicate(title):
    """Check if a similar task already exists using fuzzy matching."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("SELECT title FROM tasks")
        rows = c.fetchall()
        for row in rows:
            similarity = SequenceMatcher(None, title.lower(), row['title'].lower()).ratio()
            if similarity > 0.8:
                return True
    return False


def get_tasks(status=None, category=None):
    """Get tasks with optional status and category filters."""
    with get_db() as conn:
        c = conn.cursor()
        query = "SELECT * FROM tasks WHERE 1=1"
        params = []

        if status is not None:
            query += " AND status=?"
            params.append(status)
        if category is not None:
            query += " AND category=?"
            params.append(category)

        query += " ORDER BY importance DESC, id ASC"
        c.execute(query, params)
        return [task_row_to_dict(row) for row in c.fetchall()]


def search_tasks(query, limit=100):
    """Search task text fields case-insensitively without changing the database."""
    needle = (query or "").strip().casefold()
    if not needle:
        return [], 0

    try:
        category_names = {category["id"]: category["name"] for category in get_categories()}
    except (OSError, ValueError):
        category_names = {category_id: name for category_id, name, _, _ in CATEGORY_DEFAULTS}

    matches = []
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM tasks ORDER BY importance DESC, id ASC")
        for row in cursor:
            category_id = str(row["category"] or "")
            searchable = " ".join((
                str(row["title"] or ""),
                category_id,
                category_names.get(category_id, ""),
                str(row["status"] or ""),
                str(row["deadline"] or ""),
            )).casefold()
            if needle in searchable:
                matches.append(task_row_to_dict(row))

    return matches[:limit], len(matches)


def add_task(title, category, is_timed, duration, importance, deadline=None):
    """Add a new task to the database."""
    if not is_timed:
        duration = 0

    with get_db() as conn:
        c = conn.cursor()
        c.execute("""
            INSERT INTO tasks
            (title, category, is_timed, duration, penalty_duration, importance,
             status, created_date, deadline, penalty_flag, penalty_date, negative_flag)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, 0, NULL, 0)
        """, (
            title, category, is_timed, duration, duration, importance,
            datetime.now().strftime("%Y-%m-%d"),
            deadline if deadline else None,
        ))
        return c.lastrowid


def update_task_status(task_id, status):
    """
    Update task status.
    When marking done: set completed_date and today_date.
    When un-marking done: clear completed_date and today_date.
    """
    with get_db() as conn:
        c = conn.cursor()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        today_date = datetime.now().strftime("%Y-%m-%d")

        if status == 'done':
            # Check current status
            c.execute("SELECT status FROM tasks WHERE id=?", (task_id,))
            row = c.fetchone()
            if row is None:
                return False

            current_status = row['status']
            if current_status != 'done':
                # First time marking done - set today_date
                c.execute("""
                    UPDATE tasks
                    SET status=?, completed_date=?, today_date=?
                    WHERE id=?
                """, (status, now, today_date, task_id))
            else:
                # Already done, just update completed_date
                c.execute("""
                    UPDATE tasks SET completed_date=? WHERE id=?
                """, (now, task_id))
        else:
            # Pending/undone tasks are incomplete and must not retain completion
            # or today's-assignment dates.
            c.execute("""
                UPDATE tasks
                SET status=?, completed_date=NULL, today_date=NULL
                WHERE id=?
            """, (status, task_id))

    return True


def delete_task(task_id):
    """Delete a task and reset ID counter."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        # Reset auto-increment counter
        c.execute("SELECT MAX(id) FROM tasks")
        max_id = c.fetchone()[0]
        if max_id is None:
            max_id = 0
        c.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'tasks'", (max_id,))


def move_idea_to_category(task_id, new_category):
    """Move an idea to a different category."""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("UPDATE tasks SET category=? WHERE id=?", (new_category, task_id))


def apply_daily_penalties():
    """Apply penalties to 'today' tasks that weren't completed (day change)."""
    today = datetime.now().strftime("%Y-%m-%d")
    with get_db() as conn:
        c = conn.cursor()
        c.execute("""
            SELECT id, is_timed, penalty_duration, penalty_flag, penalty_date, status
            FROM tasks WHERE status='today'
        """)
        rows = c.fetchall()

        for row in rows:
            task_id = row['id']
            is_timed = row['is_timed']
            penalty_duration = row['penalty_duration']

            if is_timed:
                new_duration = int((penalty_duration or 0) * PENALTY_RATE)
                c.execute(
                    "UPDATE tasks SET penalty_duration=?, status='pending', penalty_flag=1, penalty_date=? WHERE id=?",
                    (new_duration, today, task_id),
                )
            else:
                c.execute(
                    "UPDATE tasks SET penalty_flag=1, penalty_date=?, status='pending' WHERE id=?",
                    (today, task_id),
                )


def mark_negative_if_overdue():
    """Mark tasks as negative if penalty has been active for too long."""
    today_dt = datetime.now().date()
    with get_db() as conn:
        c = conn.cursor()
        c.execute("""
            SELECT id, penalty_date, status
            FROM tasks
            WHERE penalty_flag=1 AND negative_flag=0
        """)
        rows = c.fetchall()

        for row in rows:
            penalty_date = row['penalty_date']
            if penalty_date:
                pd = datetime.strptime(penalty_date, "%Y-%m-%d").date()
                if (today_dt - pd).days >= NEGATIVE_AFTER_DAYS and row['status'] != 'done':
                    c.execute("UPDATE tasks SET negative_flag=1 WHERE id=?", (row['id'],))


def check_day_change():
    """Check if the day has changed and apply penalties if so."""
    last_check = get_last_check_date()
    today = datetime.now().strftime("%Y-%m-%d")
    if last_check != today:
        apply_daily_penalties()
        mark_negative_if_overdue()
        update_last_check_date(today)
        return True
    return False


def calculate_task_priority(task):
    """Calculate priority score for task scheduling."""
    score = task['importance'] * 10

    if task['penalty_flag']:
        score += 100

    if task['deadline']:
        try:
            deadline_dt = datetime.strptime(task['deadline'], "%Y-%m-%d").date()
            today = datetime.now().date()
            days_until = (deadline_dt - today).days
            if days_until <= 0:
                score += 200
            elif days_until <= 3:
                score += 150
            elif days_until <= 7:
                score += 100
            elif days_until <= 14:
                score += 50
        except (ValueError, TypeError):
            pass

    if task['negative_flag']:
        score += 300

    return score


def generate_today_tasks():
    """Generate the daily task list using the priority algorithm."""
    check_day_change()

    with get_db() as conn:
        c = conn.cursor()

        # Reset non-done today tasks to pending
        c.execute("UPDATE tasks SET status='pending' WHERE status='today'")

        # Include explicitly undone tasks as eligible for a future daily list.
        c.execute("SELECT * FROM tasks WHERE status IN ('pending', 'undone') AND category!='ideas'")
        all_pending = [task_row_to_dict(row) for row in c.fetchall()]

        chosen = []
        tasks_by_cat = {
            category_id: []
            for category_id in CATEGORY_LIMITS
            if category_id != 'ideas'
        }

        for task in all_pending:
            cat = task['category']
            if cat in tasks_by_cat:
                priority = calculate_task_priority(task)
                tasks_by_cat[cat].append((task, priority))

        # Sort each category by priority (descending)
        for cat in tasks_by_cat:
            tasks_by_cat[cat].sort(key=lambda x: x[1], reverse=True)

        # Guarantee guitar and german if available
        if tasks_by_cat['guitar']:
            chosen.append(tasks_by_cat['guitar'][0][0]['id'])
        if tasks_by_cat['german']:
            chosen.append(tasks_by_cat['german'][0][0]['id'])

        # Fill from main categories
        main_cats = ['programming', 'electronics', 'general'] + list(CUSTOM_CATEGORY_IDS)
        for cat in main_cats:
            if len(chosen) >= 5:
                break
            if tasks_by_cat[cat]:
                chosen.append(tasks_by_cat[cat][0][0]['id'])
                tasks_by_cat[cat].pop(0)

        # Ensure minimum of 3 tasks
        while len(chosen) < 3:
            added = False
            for cat in main_cats:
                if tasks_by_cat[cat]:
                    chosen.append(tasks_by_cat[cat][0][0]['id'])
                    tasks_by_cat[cat].pop(0)
                    added = True
                    break
            if not added:
                break

        # Track category counts for balancing
        cat_counts = {category_id: 0 for category_id in main_cats}
        for tid in chosen:
            c.execute("SELECT category FROM tasks WHERE id=?", (tid,))
            row = c.fetchone()
            if row and row['category'] in cat_counts:
                cat_counts[row['category']] += 1

        # Fill up to 5 tasks with balance
        while len(chosen) < 5:
            best_task = None
            best_priority = -1
            for cat in main_cats:
                if cat_counts.get(cat, 0) < 2 and tasks_by_cat[cat]:
                    task, priority = tasks_by_cat[cat][0]
                    if priority > best_priority:
                        best_priority = priority
                        best_task = (cat, task)
            if best_task:
                cat, task = best_task
                chosen.append(task['id'])
                cat_counts[cat] += 1
                tasks_by_cat[cat].pop(0)
            else:
                break

        # Mark chosen tasks as 'today'
        today_str = datetime.now().strftime("%Y-%m-%d")
        for tid in chosen:
            c.execute("UPDATE tasks SET status='today', today_date=? WHERE id=?", (today_str, tid))

    return chosen


def get_daily_stats_for_month(year, month):
    """
    Get daily done/total stats for a month.

    BUG FIX: When a task has a deadline and is completed AFTER the deadline,
    it should NOT count as 'done' for calendar display purposes.
    Only tasks completed ON or BEFORE their deadline count as done.
    Tasks without a deadline always count as done when completed.
    """
    with get_db() as conn:
        c = conn.cursor()

        start = date(year, month, 1)
        end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)

        num_days = calendar.monthrange(year, month)[1]
        daily_stats = {}
        for day in range(1, num_days + 1):
            d = f"{year:04d}-{month:02d}-{day:02d}"
            daily_stats[d] = {'total': 0, 'done': 0}

        # Count totals from today_date
        c.execute("""
            SELECT today_date
            FROM tasks
            WHERE today_date IS NOT NULL
            AND today_date >= ?
            AND today_date < ?
            AND category != 'ideas'
            AND COALESCE(status, '') != 'undone'
        """, (start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")))

        for row in c.fetchall():
            d = row['today_date']
            if d in daily_stats:
                daily_stats[d]['total'] += 1

        # Count done from completed_date, BUT exclude tasks completed after deadline
        # FIX: Only count task as done if:
        #   - It has no deadline, OR
        #   - Its completed_date <= deadline (completed on time)
        c.execute("""
            SELECT DATE(completed_date) AS d, deadline, completed_date
            FROM tasks
            WHERE status='done'
            AND completed_date IS NOT NULL
            AND DATE(completed_date) >= ?
            AND DATE(completed_date) < ?
            AND category != 'ideas'
        """, (start, end))

        for row in c.fetchall():
            d = row['d']
            if d in daily_stats:
                deadline = row['deadline']
                completed = row['completed_date']

                # Check if task was completed on time
                if deadline and completed:
                    try:
                        deadline_dt = datetime.strptime(deadline, "%Y-%m-%d").date()
                        # Get just the date part of completed_date
                        completed_dt = datetime.strptime(completed[:10], "%Y-%m-%d").date()
                        if completed_dt > deadline_dt:
                            # Completed AFTER deadline - don't count as done
                            continue
                    except (ValueError, TypeError):
                        pass

                daily_stats[d]['done'] += 1

    return daily_stats


def get_month_stats(year, month):
    """Get monthly statistics."""
    with get_db() as conn:
        c = conn.cursor()
        prefix = f"{year:04d}-{month:02d}-%"

        c.execute("""
            SELECT
                SUM(CASE WHEN completed_date LIKE ? AND status='done' THEN 1 ELSE 0 END),
                SUM(CASE WHEN penalty_flag=1 THEN 1 ELSE 0 END),
                SUM(CASE WHEN penalty_flag=1 AND status!='done' THEN 1 ELSE 0 END),
                COUNT(*)
            FROM tasks
            WHERE created_date LIKE ? AND category != 'ideas'
        """, (prefix, prefix))

        row = c.fetchone()
        done = row[0] or 0
        penalized = row[1] or 0
        penalized_not_done = row[2] or 0
        total = row[3] or 0

    return {
        'done': done,
        'penalized': penalized,
        'penalized_not_done': penalized_not_done,
        'total': total,
    }


def calculate_monthly_score(year, month):
    """Calculate monthly performance score."""
    stats = get_month_stats(year, month)
    total = stats['total']
    done = stats['done']
    penalized = stats['penalized']
    penalized_not_done = stats['penalized_not_done']

    if total == 0:
        return {'score': 0, 'grade': 'No tasks'}

    done_score = (done / total) * 100
    penalty_deduction = (penalized / total) * 20
    undone_deduction = (penalized_not_done / total) * 30
    final_score = max(0, done_score - penalty_deduction - undone_deduction)

    if final_score >= 90:
        grade = "Excellent"
    elif final_score >= 75:
        grade = "Good"
    elif final_score >= 60:
        grade = "Average"
    elif final_score >= 40:
        grade = "Below Average"
    else:
        grade = "Poor"

    return {'score': round(final_score, 1), 'grade': grade}


# ---------- Background Thread ----------


def background_day_checker():
    """Background thread that checks for day changes every 60 seconds."""
    while True:
        time.sleep(60)
        try:
            check_day_change()
        except Exception:
            pass


# ---------- Flask App ----------

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path='')


@app.after_request
def compress_text_response(response):
    """Gzip larger text responses to reduce transfer time on slow Pi uplinks."""
    mimetype = (response.mimetype or '').lower()
    if not (mimetype.startswith('text/') or mimetype in ('application/json', 'application/javascript')):
        return response

    vary = [item.strip() for item in response.headers.get('Vary', '').split(',') if item.strip()]
    if not any(item.casefold() == 'accept-encoding' for item in vary):
        vary.append('Accept-Encoding')
    response.headers['Vary'] = ', '.join(vary)

    if request.method == 'HEAD' or request.headers.get('Range'):
        return response
    if response.status_code != 200 or response.headers.get('Content-Encoding'):
        return response

    gzip_quality = request.accept_encodings.quality('gzip')
    if gzip_quality is None or gzip_quality <= 0:
        return response

    # Avoid reading unusually large or tiny static files into memory. Flask's
    # send_from_directory uses direct passthrough, so materialize eligible files
    # only after checking their advertised length.
    content_length = response.content_length
    if content_length is not None and (content_length < 512 or content_length > 4 * 1024 * 1024):
        return response

    response.direct_passthrough = False
    body = response.get_data()
    if len(body) < 512 or len(body) > 4 * 1024 * 1024:
        return response

    compressed = gzip.compress(body, compresslevel=6)
    if len(compressed) >= len(body):
        return response

    response.set_data(compressed)
    response.headers['Content-Encoding'] = 'gzip'
    # The original ETag describes the uncompressed body, not this representation.
    response.headers.pop('ETag', None)
    return response


# Serve frontend
@app.route('/')
def serve_index():
    return send_from_directory(STATIC_DIR, 'index.html')


@app.route('/<path:path>')
def serve_static(path):
    return send_from_directory(STATIC_DIR, path)


# ---------- API Routes ----------


@app.route('/api/categories', methods=['GET'])
def api_get_categories():
    """Return built-in category slots and their editable display settings."""
    try:
        return jsonify({"categories": get_categories()})
    except (OSError, ValueError):
        return jsonify({"error": "Could not read category settings"}), 500


@app.route('/api/categories', methods=['PUT'])
def api_update_categories():
    """Update category display names/colors without changing task category IDs."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or "categories" not in data:
        return jsonify({"error": "A complete categories list is required"}), 400

    try:
        categories = save_categories(data["categories"])
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    except OSError:
        return jsonify({"error": "Could not save category settings"}), 500
    return jsonify({"categories": categories})


@app.route('/api/tasks', methods=['GET'])
def api_get_tasks():
    """Get tasks with optional filtering."""
    status = request.args.get('status')
    category = request.args.get('category')
    tasks = get_tasks(status=status, category=category)
    return jsonify(tasks)


@app.route('/api/tasks/search', methods=['GET'])
def api_search_tasks():
    """Search task titles, categories, statuses, and deadlines."""
    query = request.args.get('q', '').strip()
    if len(query) > 100:
        return jsonify({'error': 'Search query must be 100 characters or fewer'}), 400

    results, total = search_tasks(query)
    return jsonify({
        'results': results,
        'total': total,
        'truncated': total > len(results),
    })


@app.route('/api/tasks', methods=['POST'])
def api_add_task():
    """Add a new task."""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'No data provided'}), 400

    title = data.get('title', '').strip()
    category = data.get('category', 'general')
    is_timed = data.get('is_timed', 0)
    duration = data.get('duration', 0)
    importance = data.get('importance', 5)
    deadline = data.get('deadline')
    force = data.get('force', False)

    if not title:
        return jsonify({'error': 'Title is required'}), 400

    if not isinstance(importance, int) or not (1 <= importance <= 10):
        return jsonify({'error': 'Importance must be 1-10'}), 400

    if deadline:
        try:
            datetime.strptime(deadline, "%Y-%m-%d")
        except ValueError:
            return jsonify({'error': 'Deadline must be YYYY-MM-DD'}), 400

    # Check for duplicates
    if not force and check_duplicate(title):
        return jsonify({'id': -1, 'duplicate': True}), 200

    task_id = add_task(title, category, is_timed, duration, importance, deadline)
    return jsonify({'id': task_id, 'duplicate': False}), 201


@app.route('/api/tasks/check-duplicate', methods=['GET'])
def api_check_duplicate():
    """Check if a similar task exists."""
    title = request.args.get('title', '')
    return jsonify({'duplicate': check_duplicate(title)})


@app.route('/api/tasks/<int:task_id>/status', methods=['PUT'])
def api_update_status(task_id):
    """Update task status."""
    data = request.get_json()
    if not data or 'status' not in data:
        return jsonify({'error': 'Status is required'}), 400

    status = data['status']
    if status not in ('pending', 'today', 'done', 'undone'):
        return jsonify({'error': 'Invalid status'}), 400

    success = update_task_status(task_id, status)
    return jsonify({'success': success})


@app.route('/api/tasks/<int:task_id>', methods=['DELETE'])
def api_delete_task(task_id):
    """Delete a task."""
    delete_task(task_id)
    return jsonify({'success': True})


@app.route('/api/tasks/<int:task_id>/move', methods=['PUT'])
def api_move_idea(task_id):
    """Move an idea to a different category."""
    data = request.get_json()
    if not data or 'category' not in data:
        return jsonify({'error': 'Category is required'}), 400

    new_category = data['category']
    if new_category not in CATEGORY_LIMITS:
        return jsonify({'error': 'Invalid category'}), 400

    move_idea_to_category(task_id, new_category)
    return jsonify({'success': True})


@app.route('/api/tasks/add-to-today', methods=['POST'])
def api_add_to_today():
    """Add tasks to today's list."""
    data = request.get_json()
    if not data or 'task_ids' not in data:
        return jsonify({'error': 'task_ids is required'}), 400

    task_ids = data['task_ids']
    today_str = datetime.now().strftime("%Y-%m-%d")
    skipped = []

    with get_db() as conn:
        c = conn.cursor()
        for tid in task_ids:
            c.execute("SELECT status FROM tasks WHERE id=?", (tid,))
            row = c.fetchone()
            if row is None:
                continue
            if row['status'] == 'done':
                skipped.append(tid)
                continue
            c.execute(
                "UPDATE tasks SET status='today', today_date=? WHERE id=?",
                (today_str, tid),
            )

    return jsonify({'success': True, 'skipped': skipped})


@app.route('/api/tasks/remove-from-today', methods=['POST'])
def api_remove_from_today():
    """Remove non-penalty tasks from today's list."""
    data = request.get_json()
    if not data or 'task_ids' not in data:
        return jsonify({'error': 'task_ids is required'}), 400

    task_ids = data['task_ids']
    removed = 0

    with get_db() as conn:
        c = conn.cursor()
        for tid in task_ids:
            c.execute(
                "SELECT id, penalty_flag FROM tasks WHERE id=? AND status='today'",
                (tid,),
            )
            row = c.fetchone()
            if row and row['penalty_flag'] == 0:
                # Only change status to pending, preserve today_date
                c.execute("UPDATE tasks SET status='pending' WHERE id=?", (row['id'],))
                removed += 1

    return jsonify({'success': True, 'removed': removed})


@app.route('/api/generate-today', methods=['POST'])
def api_generate_today():
    """Generate today's task list."""
    chosen = generate_today_tasks()
    return jsonify({'success': True, 'chosen': chosen})


@app.route('/api/calendar/daily-stats', methods=['GET'])
def api_daily_stats():
    """Get daily stats for a month."""
    try:
        year = int(request.args.get('year', datetime.now().year))
        month = int(request.args.get('month', datetime.now().month))
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid year or month'}), 400

    stats = get_daily_stats_for_month(year, month)
    return jsonify(stats)


@app.route('/api/calendar/month-stats', methods=['GET'])
def api_month_stats():
    """Get monthly stats."""
    try:
        year = int(request.args.get('year', datetime.now().year))
        month = int(request.args.get('month', datetime.now().month))
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid year or month'}), 400

    stats = get_month_stats(year, month)
    return jsonify(stats)


@app.route('/api/calendar/month-score', methods=['GET'])
def api_month_score():
    """Get monthly score and grade."""
    try:
        year = int(request.args.get('year', datetime.now().year))
        month = int(request.args.get('month', datetime.now().month))
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid year or month'}), 400

    score = calculate_monthly_score(year, month)
    return jsonify(score)


@app.route('/api/system/check-day-change', methods=['POST'])
def api_check_day_change():
    """Check and handle day change."""
    changed = check_day_change()
    return jsonify({'changed': changed})


# ---------- Main ----------

if __name__ == '__main__':
    init_db()
    # Start background day checker
    checker_thread = threading.Thread(target=background_day_checker, daemon=True)
    checker_thread.start()
    # Run Flask server
    app.run(host='0.0.0.0', port=5000, debug=False)
