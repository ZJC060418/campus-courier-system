import os
import tempfile
import unittest


TEST_DIR = tempfile.TemporaryDirectory()
DB_FILE = os.path.join(TEST_DIR.name, "test.db")
os.environ["DATA_DB_PATH"] = DB_FILE
os.environ["SECRET_KEY"] = "test-only-secret"
os.environ["EMAIL_ENABLED"] = "false"

import db
import app as app_module


class SmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.DB_PATH = DB_FILE
        db.init_db()
        db.seed_db()
        app_module.app.config.update(TESTING=True, SECRET_KEY="test-only-secret")

    @classmethod
    def tearDownClass(cls):
        TEST_DIR.cleanup()

    def setUp(self):
        self.client = app_module.app.test_client()

    def login_as_demo_user(self):
        token = "test-csrf-token"
        with self.client.session_transaction() as session:
            session["csrf_token"] = token
        response = self.client.post(
            "/login",
            data={
                "account": "20240001",
                "password": "123456",
                "csrf_token": token,
            },
        )
        self.assertEqual(response.status_code, 302)
        return token

    def test_anonymous_order_detail_requires_login(self):
        response = self.client.get("/order/1")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_anonymous_upload_requires_login(self):
        response = self.client.get("/uploads/not-a-real-file.png")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])

    def test_login_and_order_hall(self):
        token = self.login_as_demo_user()
        with self.client.session_transaction() as session:
            session["csrf_token"] = token

        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("校园快递代取管理系统", response.get_data(as_text=True))

    def test_post_without_csrf_is_rejected(self):
        response = self.client.post(
            "/login",
            data={"account": "20240001", "password": "123456"},
        )
        self.assertEqual(response.status_code, 302)


if __name__ == "__main__":
    unittest.main()
