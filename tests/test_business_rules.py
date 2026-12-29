import os
import tempfile
import time
import unittest


TEST_DIR = tempfile.TemporaryDirectory()
os.environ["DATA_DB_PATH"] = os.path.join(TEST_DIR.name, "business-rules.db")
os.environ["SECRET_KEY"] = "test-only-secret"
os.environ["EMAIL_ENABLED"] = "false"

import app as app_module
import db
from chat import handle_message
from logic import adjust_credit
from scheduler import check_timeouts


class BusinessRuleTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        db.DB_PATH = os.path.join(self.temp_dir.name, "test.db")
        db.init_db()
        db.seed_db()
        self.conn = db.get_db()
        app_module.app.config.update(TESTING=True, SECRET_KEY="test-only-secret")
        self.counter = 0

    def tearDown(self):
        self.conn.close()
        self.temp_dir.cleanup()

    def create_user(self, student_id, name, credit=100):
        cursor = self.conn.execute(
            "INSERT INTO users(student_id,name,email,phone,password_hash,role,credit_score,created_at)"
            " VALUES(?,?,?,?,?,'user',?,?)",
            (
                student_id,
                name,
                f"{student_id}@stu.edu.cn",
                "",
                db.hash_pw("pass123"),
                credit,
                db.now_ts(),
            ),
        )
        self.conn.commit()
        return cursor.lastrowid

    def create_order(
        self,
        publisher_id,
        *,
        courier_id=None,
        status="pending",
        created_at=None,
        accepted_at=None,
        completed_at=None,
        remind_count=0,
        timeout_processed=0,
        receipt_image=None,
    ):
        self.counter += 1
        order_no = f"TEST{time.time_ns()}{self.counter}"
        cursor = self.conn.execute(
            "INSERT INTO orders(order_no,publisher_id,courier_id,station_id,pickup_code,"
            "item,reward,status,created_at,accepted_at,completed_at,remind_count,"
            "timeout_processed,receipt_image) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                order_no,
                publisher_id,
                courier_id,
                1,
                "8-1-1001",
                "测试包裹",
                5,
                status,
                created_at if created_at is not None else db.now_ts(),
                accepted_at,
                completed_at,
                remind_count,
                timeout_processed,
                receipt_image,
            ),
        )
        self.conn.commit()
        return cursor.lastrowid

    def client_for(self, account):
        client = app_module.app.test_client()
        token = "test-csrf-token"
        with client.session_transaction() as session:
            session["csrf_token"] = token
        response = client.post(
            "/login",
            data={"account": account, "password": "pass123", "csrf_token": token},
        )
        self.assertEqual(302, response.status_code)
        return client, token

    def test_accept_condition_prevents_double_claim(self):
        publisher = self.create_user("U-PUBLISHER", "发布者")
        courier_a = self.create_user("U-COURIER-A", "代取者甲")
        courier_b = self.create_user("U-COURIER-B", "代取者乙")
        order_id = self.create_order(publisher)

        client_a, token_a = self.client_for("U-COURIER-A")
        response = client_a.post(
            f"/order/{order_id}/accept", data={"csrf_token": token_a}
        )
        self.assertEqual(302, response.status_code)

        client_b, token_b = self.client_for("U-COURIER-B")
        response = client_b.post(
            f"/order/{order_id}/accept", data={"csrf_token": token_b}
        )
        self.assertEqual(302, response.status_code)

        order = self.conn.execute(
            "SELECT status,courier_id FROM orders WHERE id=?", (order_id,)
        ).fetchone()
        self.assertEqual("assigned", order["status"])
        self.assertEqual(courier_a, order["courier_id"])
        accepted_logs = self.conn.execute(
            "SELECT COUNT(*) FROM order_logs WHERE order_id=? AND action='accepted'",
            (order_id,),
        ).fetchone()[0]
        self.assertEqual(1, accepted_logs)
        self.assertNotEqual(courier_b, order["courier_id"])

    def test_publisher_cannot_accept_own_order(self):
        publisher = self.create_user("U-OWNER", "发布者")
        order_id = self.create_order(publisher)
        client, token = self.client_for("U-OWNER")

        response = client.post(
            f"/order/{order_id}/accept", data={"csrf_token": token}
        )

        self.assertEqual(302, response.status_code)
        order = self.conn.execute(
            "SELECT status,courier_id FROM orders WHERE id=?", (order_id,)
        ).fetchone()
        self.assertEqual("pending", order["status"])
        self.assertIsNone(order["courier_id"])

    def test_outsider_cannot_confirm_delivery(self):
        publisher = self.create_user("U-PUB", "发布者")
        courier = self.create_user("U-CUR", "代取者")
        self.create_user("U-OUT", "无关用户")
        order_id = self.create_order(
            publisher, courier_id=courier, status="picked"
        )
        client, token = self.client_for("U-OUT")

        response = client.post(
            f"/order/{order_id}/confirm", data={"csrf_token": token}
        )

        self.assertEqual(302, response.status_code)
        status = self.conn.execute(
            "SELECT status FROM orders WHERE id=?", (order_id,)
        ).fetchone()["status"]
        self.assertEqual("picked", status)

    def test_pending_order_expires_after_timeout(self):
        publisher = self.create_user("U-EXP", "发布者")
        order_id = self.create_order(
            publisher, created_at=db.now_ts() - 31 * 60
        )

        acts = check_timeouts(self.conn)

        order = self.conn.execute(
            "SELECT status,close_reason FROM orders WHERE id=?", (order_id,)
        ).fetchone()
        self.assertEqual("expired", order["status"])
        self.assertEqual("accept_timeout", order["close_reason"])
        self.assertIn(("expired", order_id), acts)

    def test_timeout_release_deducts_credit_only_once(self):
        publisher = self.create_user("U-REL-P", "发布者")
        courier = self.create_user("U-REL-C", "代取者")
        order_id = self.create_order(
            publisher,
            courier_id=courier,
            status="assigned",
            accepted_at=db.now_ts() - 121 * 60,
        )

        first_acts = check_timeouts(self.conn)
        second_acts = check_timeouts(self.conn)

        order = self.conn.execute(
            "SELECT status,courier_id,released_count FROM orders WHERE id=?",
            (order_id,),
        ).fetchone()
        credit = self.conn.execute(
            "SELECT credit_score FROM users WHERE id=?", (courier,)
        ).fetchone()["credit_score"]
        self.assertEqual("pending", order["status"])
        self.assertIsNone(order["courier_id"])
        self.assertEqual(1, order["released_count"])
        self.assertEqual(85, credit)
        self.assertIn(("released", order_id), first_acts)
        self.assertNotIn(("released", order_id), second_acts)

    def test_reminder_is_capped_and_not_charged_twice(self):
        publisher = self.create_user("U-REM-P", "发布者")
        courier = self.create_user("U-REM-C", "代取者")
        order_id = self.create_order(
            publisher,
            courier_id=courier,
            status="assigned",
            accepted_at=db.now_ts() - 95 * 60,
            remind_count=1,
        )

        check_timeouts(self.conn)
        credit_after_first = self.conn.execute(
            "SELECT credit_score FROM users WHERE id=?", (courier,)
        ).fetchone()["credit_score"]
        check_timeouts(self.conn)
        credit_after_second = self.conn.execute(
            "SELECT credit_score FROM users WHERE id=?", (courier,)
        ).fetchone()["credit_score"]
        remind_count = self.conn.execute(
            "SELECT remind_count FROM orders WHERE id=?", (order_id,)
        ).fetchone()["remind_count"]

        self.assertEqual(2, remind_count)
        self.assertEqual(95, credit_after_first)
        self.assertEqual(95, credit_after_second)

    def test_three_violations_restrict_accepting_orders(self):
        courier = self.create_user("U-VIO", "违约用户")

        for _ in range(3):
            adjust_credit(
                self.conn,
                courier,
                -15,
                "严重超时自动释放",
            )

        user = self.conn.execute(
            "SELECT credit_score,restricted_until FROM users WHERE id=?",
            (courier,),
        ).fetchone()
        self.assertEqual(55, user["credit_score"])
        self.assertIsNotNone(user["restricted_until"])
        self.assertGreater(user["restricted_until"], db.now_ts())

    def test_good_review_credit_is_granted_only_once(self):
        publisher = self.create_user("U-REV-P", "发布者")
        courier = self.create_user("U-REV-C", "代取者")
        order_id = self.create_order(
            publisher,
            courier_id=courier,
            status="completed",
            completed_at=db.now_ts(),
        )
        client, token = self.client_for("U-REV-P")

        for _ in range(2):
            response = client.post(
                f"/order/{order_id}/review",
                data={"rating": 5, "comment": "很好", "csrf_token": token},
            )
            self.assertEqual(302, response.status_code)

        credit = self.conn.execute(
            "SELECT credit_score FROM users WHERE id=?", (courier,)
        ).fetchone()["credit_score"]
        review_count = self.conn.execute(
            "SELECT COUNT(*) FROM reviews WHERE order_id=?", (order_id,)
        ).fetchone()[0]
        self.assertEqual(102, credit)
        self.assertEqual(1, review_count)

    def test_upload_access_is_limited_to_order_participants(self):
        publisher = self.create_user("U-UP-P", "发布者")
        courier = self.create_user("U-UP-C", "代取者")
        self.create_user("U-UP-X", "无关用户")
        self.create_order(
            publisher,
            courier_id=courier,
            status="assigned",
            receipt_image="proof.png",
        )
        original_upload_dir = app_module.UPLOAD_DIR
        app_module.UPLOAD_DIR = self.temp_dir.name
        with open(os.path.join(self.temp_dir.name, "proof.png"), "wb") as proof:
            proof.write(b"test-image")
        try:
            participant_client, _ = self.client_for("U-UP-P")
            outsider_client, _ = self.client_for("U-UP-X")
            with participant_client.get("/uploads/proof.png") as response:
                self.assertEqual(200, response.status_code)
            with outsider_client.get("/uploads/proof.png") as response:
                self.assertEqual(403, response.status_code)
        finally:
            app_module.UPLOAD_DIR = original_upload_dir

    def test_rule_based_chat_can_query_credit_score(self):
        user_id = self.create_user("U-CHAT", "聊天用户")
        user = self.conn.execute(
            "SELECT * FROM users WHERE id=?", (user_id,)
        ).fetchone()
        user = dict(user)

        reply, draft = handle_message(self.conn, user, "查一下我的信用分", None)

        self.assertIn("100", reply)
        self.assertIsNone(draft)


if __name__ == "__main__":
    unittest.main()
