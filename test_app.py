import os, unittest, hmac, json
from unittest.mock import patch

os.environ["RUN_WORKER"] = "0"
import app as a


class Studio(unittest.TestCase):
    def setUp(self):
        a.ready = True
        a.APP_SECRET = "test"
        a.eng = a.create_engine("sqlite://")
        a.init_db()
        self.c = a.app.test_client()
        self.graph = patch.object(a, "graph").start()
        self.addCleanup(patch.stopall)
        self.assertEqual(self.c.get("/dashboard").status_code, 401)
        a.q(
            "insert into accounts values('1','studio',:t,:n,null)",
            t=a.enc("token"),
            n=a.now(),
        )
        with self.c.session_transaction() as s:
            s.update(ig="1", csrf="x")
        self.post(
            "/rules",
            keyword="link, price",
            media_id="",
            comment_reply="Thanks",
            dm_text="Hey {username}",
        )

    def post(self, path, **data):
        r = self.c.post(path, data=dict(csrf="x", **data))
        self.assertLess(r.status_code, 400)
        return r

    def event(self):
        body = json.dumps(
            {
                "entry": [
                    {
                        "id": "1",
                        "changes": [
                            {
                                "field": "comments",
                                "value": {
                                    "from": {"id": "2", "username": "sam"},
                                    "text": "Link!",
                                    "id": "42",
                                },
                            }
                        ],
                    }
                ]
            }
        ).encode()
        self.assertEqual(self.c.post("/webhook", data=body).status_code, 403)
        for _ in range(2):
            self.assertEqual(
                self.c.post(
                    "/webhook",
                    data=body,
                    content_type="application/json",
                    headers={
                        "X-Hub-Signature-256": "sha256="
                        + hmac.digest(b"test", body, "sha256").hex()
                    },
                ).status_code,
                200,
            )
        a.work()
        a.work()

    def test_delivery(self):
        self.graph.side_effect = [{"id": "3"}, {"message_id": "4"}]
        self.event()
        self.assertEqual(self.graph.call_count, 2)
        self.assertEqual(
            a.q("select status from inbox", True)["status"], "Replied · DM sent"
        )
        a.respond("1", "5", "token", False, "2", "", "price", "")
        self.assertEqual(self.graph.call_count, 2)

    def test_failure(self):
        self.graph.return_value = {"error": "denied"}
        self.event()
        self.assertEqual(
            [x["kind"] for x in a.q("select * from activity")], ["Error", "Error"]
        )

    def test_import(self):
        self.post(
            "/schedule",
            run_at="2099-01-02T10:00:00+05:30",
            image_url="https://example.org/image.jpg",
            caption="future",
        )
        self.graph.return_value = {
            "data": [
                dict(
                    id="3",
                    timestamp=a.now(),
                    comments={"data": [dict(id="42", timestamp=a.now(), text="link")]},
                )
            ]
        }
        self.post("/api/sync")
        self.assertEqual(
            a.q("select run_at from queue", True)["run_at"], "2099-01-02 04:30:00"
        )
        self.assertFalse(a.q("select * from activity"))
        self.assertEqual(a.q("select status from inbox", True)["status"], "Imported")
        self.graph.side_effect = [
            {"id": "7"},
            {"status_code": "IN_PROGRESS"},
            {"status_code": "FINISHED"},
            {"id": "8"},
        ]
        a.q("update queue set run_at=:n", n=a.now())
        a.work()
        a.work()
        self.assertEqual(a.q("select status from queue", True)["status"], "published")

    def test_preview(self):
        self.assertEqual(self.post("/api/simulate", body="blink").json["dm"], "")
        self.assertEqual(
            self.post("/api/simulate", body="link").json["dm"], "Hey @visitor"
        )
        self.assertFalse(a.q("select * from activity"))
        self.graph.assert_not_called()

    def test_isolation(self):
        a.q("insert into flows(ig_id,keyword) values('2','private')")
        self.assertEqual(self.c.post("/disconnect").status_code, 403)
        self.post("/rules/2/delete")
        self.post("/disconnect")
        self.assertEqual(a.q("select keyword from flows"), [dict(keyword="private")])

    def test_oauth(self):
        self.assertEqual(self.c.get("/callback?code=x&state=wrong").status_code, 400)
        self.c.get("/login")
        with self.c.session_transaction() as s:
            state = s["state"]
        self.graph.side_effect = [
            dict(access_token="short"),
            dict(access_token="long"),
            dict(user_id="3", username="other"),
            dict(success=True),
        ]
        self.assertEqual(self.c.get("/callback?code=x&state=" + state).status_code, 302)
        self.assertEqual(
            a.dec(a.q("select token from accounts where ig_id='3'", True)["token"]),
            "long",
        )

    def test_instagram_only(self):
        from urllib.parse import urlsplit, parse_qs

        self.c.post("/logout", data={"csrf": "x"})
        self.assertIn(b"Continue with Instagram", self.c.get("/").data)
        link = urlsplit(self.c.get("/login?switch=1").location)
        self.assertEqual(link.hostname, "www.instagram.com")
        params = parse_qs(link.query)
        self.assertEqual(params["enable_fb_login"], ["0"])
        self.assertEqual(params["force_authentication"], ["1"])
        self.assertEqual(params["redirect_uri"], [a.BASE_URL + "/callback"])
        with self.c.session_transaction() as s:
            s["login_started"] = 1
        self.assertEqual(
            self.c.get("/callback?code=x&state=" + params["state"][0]).status_code, 400
        )
        self.graph.assert_not_called()

    def test_setup_pending(self):
        with patch.object(a, "ready", False):
            r = self.c.get("/login")
            self.assertEqual(r.status_code, 503)
            self.assertIn(b"Connection pending", r.data)
            self.graph.assert_not_called()
