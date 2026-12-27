import gzip
import json
import tempfile
import unittest
from pathlib import Path

try:
    import app as todo_app
except ModuleNotFoundError as error:
    if error.name != "flask":
        raise
    todo_app = None


@unittest.skipIf(todo_app is None, "Flask is required for app/API tests")
class AppSearchTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="todo-app-test-")
        self.original_db_name = todo_app.DB_NAME
        todo_app.DB_NAME = str(Path(self.temp_dir.name) / "tasks.db")
        todo_app.init_db()
        self.client = todo_app.app.test_client()

    def tearDown(self):
        todo_app.DB_NAME = self.original_db_name
        self.temp_dir.cleanup()

    def add_task(self, title, category="general", deadline=None):
        task_id = todo_app.add_task(
            title=title,
            category=category,
            is_timed=0,
            duration=0,
            importance=5,
            deadline=deadline,
        )
        return task_id

    def search(self, query):
        response = self.client.get("/api/tasks/search", query_string={"q": query})
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_search_finds_title_category_status_and_deadline_case_insensitively(self):
        guitar_id = self.add_task("Guitar setup", category="guitar", deadline="2027-03-04")
        invoice_id = self.add_task("Review invoice")
        todo_app.update_task_status(invoice_id, "done")

        by_title = self.search("GUITAR")
        self.assertEqual(by_title["total"], 1)
        self.assertEqual(by_title["results"][0]["id"], guitar_id)

        by_deadline = self.search("2027-03")
        self.assertEqual([task["id"] for task in by_deadline["results"]], [guitar_id])

        by_status = self.search("DONE")
        self.assertEqual([task["id"] for task in by_status["results"]], [invoice_id])

    def test_empty_and_too_long_queries(self):
        self.add_task("A saved task")
        self.assertEqual(self.search("")["results"], [])

        response = self.client.get("/api/tasks/search", query_string={"q": "x" * 101})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "Search query must be 100 characters or fewer")

    def test_search_caps_results_and_reports_total(self):
        for number in range(105):
            self.add_task("needle task {}".format(number))

        result = self.search("needle")
        self.assertEqual(len(result["results"]), 100)
        self.assertEqual(result["total"], 105)
        self.assertTrue(result["truncated"])

    def test_frontend_assets_are_separate_and_gzipped(self):
        index = self.client.get("/")
        try:
            self.assertEqual(index.status_code, 200)
            self.assertIn(b"/app.js", index.data)
            self.assertIn(b"/app.css", index.data)
            self.assertIn(b"/search.js", index.data)
            self.assertIn(b"/search.css", index.data)
            self.assertIn(b"/category-settings.js", index.data)
            self.assertIn(b"/category-settings.css", index.data)
            self.assertIn(b"Search tasks", index.data)
            self.assertIn(b"Categories", index.data)
            self.assertIn(b"Loading Smart To-Do", index.data)
            self.assertLess(len(index.data), 5000)
        finally:
            index.close()

        for path, marker in (("/app.js", b"createRoot"), ("/app.css", b"--color-slate-950")):
            with self.subTest(path=path):
                response = self.client.get(path, headers={"Accept-Encoding": "gzip"})
                try:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers.get("Content-Encoding"), "gzip")
                    self.assertIn("Accept-Encoding", response.headers.get("Vary", ""))
                    self.assertIn(marker, gzip.decompress(response.data))
                finally:
                    response.close()

        for path in ("/search.js", "/search.css", "/category-settings.js", "/category-settings.css"):
            with self.subTest(path=path):
                response = self.client.get(path)
                try:
                    self.assertEqual(response.status_code, 200)
                finally:
                    response.close()

    def test_frontend_has_undo_actions_and_five_extra_category_slots(self):
        bundle = (Path(todo_app.STATIC_DIR) / "app.js").read_text(encoding="utf-8")
        styles = (Path(todo_app.STATIC_DIR) / "category-settings.css").read_text(encoding="utf-8")
        self.assertEqual(bundle.count("Mark Undone"), 2)
        self.assertIn("custom_5", bundle)
        self.assertIn('Vl.updateTaskStatus(T,"undone")', bundle)
        self.assertIn('Vl.updateTaskStatus(_,"undone")', bundle)
        self.assertIn('status!=="undone"', bundle)
        self.assertIn("task-row-done", bundle)
        self.assertIn("task-row-undone", bundle)
        self.assertIn("Manage categories", (Path(todo_app.STATIC_DIR) / "index.html").read_text(encoding="utf-8"))
        self.assertIn("mark-undone-button", styles)

    def test_task_rows_use_solid_neutral_gray_only_for_done_and_undone(self):
        bundle = (Path(todo_app.STATIC_DIR) / "app.js").read_text(encoding="utf-8")
        styles = (Path(todo_app.STATIC_DIR) / "category-settings.css").read_text(encoding="utf-8")
        for task, done, color in (("T", "dl", "W"), ("_", "Q", "dl")):
            with self.subTest(task=task):
                self.assertIn(
                    '{}?"task-row-done":{}.status==="undone"?"task-row-undone":""'.format(done, task),
                    bundle,
                )
                self.assertIn(
                    'style:{{backgroundColor:{}||{}.status==="undone"?undefined:{}}}'.format(done, task, color),
                    bundle,
                )
                self.assertNotIn('{}.status==="pending"||{}.status==="undone"?"task-row-undone"'.format(task, task), bundle)
        self.assertIn(".task-row-done,\n.task-row-undone {\n  background-color: #404040;\n}", styles)
        self.assertNotIn("linear-gradient", styles)
        self.assertNotIn("opacity: .68", styles)
        self.assertNotIn("opacity: .78", styles)
        self.assertIn("style:{backgroundColor:vf.ideas}", bundle)

    def test_vary_header_is_present_for_uncompressed_clients_too(self):
        response = self.client.get("/app.js", headers={"Accept-Encoding": "identity"})
        try:
            self.assertEqual(response.status_code, 200)
            self.assertIsNone(response.headers.get("Content-Encoding"))
            self.assertIn("Accept-Encoding", response.headers.get("Vary", ""))
        finally:
            response.close()

    def test_search_response_can_be_gzipped_without_changing_json(self):
        for number in range(5):
            self.add_task("compressible needle task {}".format(number))
        response = self.client.get(
            "/api/tasks/search?q=needle", headers={"Accept-Encoding": "gzip"}
        )
        try:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers.get("Content-Encoding"), "gzip")
            payload = json.loads(gzip.decompress(response.data).decode("utf-8"))
            self.assertEqual(payload["total"], 5)
            self.assertEqual(payload["results"][0]["title"], "compressible needle task 0")
        finally:
            response.close()

    def test_category_settings_rename_existing_and_custom_categories_without_db_migration(self):
        original_columns = self._task_columns()
        response = self.client.get("/api/categories")
        self.assertEqual(response.status_code, 200)
        categories = response.get_json()["categories"]
        self.assertEqual(len(categories), 11)
        self.assertEqual(categories[0]["id"], "programming")
        self.assertEqual(categories[-1]["id"], "custom_5")

        categories[0]["name"] = "Creative Work"
        categories[6]["name"] = "Reading"
        categories[6]["color"] = "#334455"
        response = self.client.put("/api/categories", json={"categories": categories})
        self.assertEqual(response.status_code, 200, response.get_json())
        updated = response.get_json()["categories"]
        self.assertEqual(updated[0]["name"], "Creative Work")
        self.assertEqual(updated[6]["name"], "Reading")
        self.assertTrue(updated[6]["is_custom"])
        self.assertEqual(self._task_columns(), original_columns)

        task_id = self.add_task("Book club", category="custom_1")
        self.assertEqual(self.search("reading")["results"][0]["id"], task_id)
        self.assertEqual(Path(todo_app.category_config_path()).is_file(), True)

    def test_category_settings_reject_duplicates_and_incomplete_lists(self):
        original = self.client.get("/api/categories").get_json()["categories"]
        duplicate = [dict(category) for category in original]
        duplicate[0]["name"] = duplicate[1]["name"]
        response = self.client.put("/api/categories", json={"categories": duplicate})
        self.assertEqual(response.status_code, 400)
        self.assertIn("unique", response.get_json()["error"])

        invalid_color = [dict(category) for category in original]
        invalid_color[6]["color"] = "red"
        response = self.client.put("/api/categories", json={"categories": invalid_color})
        self.assertEqual(response.status_code, 400)
        self.assertIn("hex colors", response.get_json()["error"])

        response = self.client.put("/api/categories", json={"categories": original[:-1]})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Path(todo_app.category_config_path()).exists(), False)

    def test_mark_undone_status_clears_completion_fields_and_today_assignment(self):
        task_id = self.add_task("Finish a draft")
        done = self.client.put(f"/api/tasks/{task_id}/status", json={"status": "done"})
        self.assertEqual(done.status_code, 200)
        task_before_undo = next(task for task in todo_app.get_tasks() if task["id"] == task_id)
        today = todo_app.datetime.now().strftime("%Y-%m-%d")
        self.assertEqual(task_before_undo["today_date"], today)

        undone = self.client.put(f"/api/tasks/{task_id}/status", json={"status": "undone"})
        self.assertEqual(undone.status_code, 200)
        task = next(task for task in todo_app.get_tasks() if task["id"] == task_id)
        self.assertEqual(task["status"], "undone")
        self.assertIsNone(task["completed_date"])
        self.assertIsNone(task["today_date"])
        today_tab_tasks = [
            current for current in todo_app.get_tasks()
            if current["today_date"] == today and current["category"] != "ideas"
        ]
        self.assertNotIn(task_id, [current["id"] for current in today_tab_tasks])
        self.assertEqual(self.search("undone")["results"][0]["id"], task_id)

    def test_undoing_a_task_from_today_removes_its_today_assignment(self):
        task_id = self.add_task("Keep this off today's list")
        added = self.client.post("/api/tasks/add-to-today", json={"task_ids": [task_id]})
        self.assertEqual(added.status_code, 200)
        today = todo_app.datetime.now().strftime("%Y-%m-%d")
        assigned = next(task for task in todo_app.get_tasks() if task["id"] == task_id)
        self.assertEqual(assigned["status"], "today")
        self.assertEqual(assigned["today_date"], today)

        undone = self.client.put(f"/api/tasks/{task_id}/status", json={"status": "undone"})
        self.assertEqual(undone.status_code, 200)
        updated = next(task for task in todo_app.get_tasks() if task["id"] == task_id)
        self.assertEqual(updated["status"], "undone")
        self.assertIsNone(updated["today_date"])
        daily = todo_app.get_daily_stats_for_month(
            todo_app.datetime.now().year, todo_app.datetime.now().month
        )[today]
        self.assertEqual(daily["total"], 0)
        self.assertEqual(daily["done"], 0)

    def test_undone_tasks_do_not_count_as_done_in_day_or_month_stats(self):
        now = todo_app.datetime.now()
        today = now.strftime("%Y-%m-%d")
        kept_done_id = self.add_task("Completed today")
        undone_id = self.add_task("Reopened task")
        todo_app.update_task_status(kept_done_id, "done")
        todo_app.update_task_status(undone_id, "done")

        response = self.client.put(f"/api/tasks/{undone_id}/status", json={"status": "undone"})
        self.assertEqual(response.status_code, 200)

        daily = todo_app.get_daily_stats_for_month(now.year, now.month)[today]
        monthly = todo_app.get_month_stats(now.year, now.month)
        self.assertEqual(daily["done"], 1)
        self.assertEqual(daily["total"], 1)
        self.assertEqual(monthly["done"], 1)

    def test_daily_generation_includes_undone_tasks(self):
        task_id = self.add_task("Retry a task", category="general")
        todo_app.update_task_status(task_id, "undone")

        selected = todo_app.generate_today_tasks()
        self.assertIn(task_id, selected)
        task = next(task for task in todo_app.get_tasks() if task["id"] == task_id)
        self.assertEqual(task["status"], "today")

    def test_daily_generation_includes_custom_interest_categories(self):
        for number in range(4):
            self.add_task("Read chapter {}".format(number), category="custom_1")

        selected = todo_app.generate_today_tasks()
        self.assertGreater(len(selected), 0)
        tasks = {task["id"]: task for task in todo_app.get_tasks()}
        self.assertTrue(all(tasks[task_id]["category"] == "custom_1" for task_id in selected))
        self.assertTrue(all(tasks[task_id]["status"] == "today" for task_id in selected))

    @staticmethod
    def _task_columns():
        with todo_app.get_db() as connection:
            return {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}


if __name__ == "__main__":
    unittest.main()
