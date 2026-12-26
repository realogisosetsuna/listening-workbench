import tempfile
import unittest

from run import setup_demo
from server import create_app


class Demo(unittest.TestCase):
    def test_every_module_is_reachable_and_framing_limited(self):
        with tempfile.TemporaryDirectory() as temp:
            codes = setup_demo(temp)
            app = create_app(temp, allowed_audio_roots=[temp])
            c = app.test_client()
            self.assertEqual(c.get("/api/projects/custom/frame").status_code, 401)
            self.assertEqual(c.get("/healthz").json["status"], "ok")
            c.post("/api/login", json={"reviewer": "demo", "passcode": codes["annotator"]})
            self.assertEqual(c.get("/api/projects/ab/frame").status_code, 404)
            self.assertEqual(c.get("/api/projects/custom/items/1").headers["X-Frame-Options"], "DENY")
            response = c.get("/api/projects/custom/frame")
            self.assertEqual(response.status_code, 200)
            policy = response.headers["Content-Security-Policy"]
            self.assertIn("default-src 'none'", policy)
            self.assertIn("sandbox allow-scripts", policy)
            self.assertNotIn("allow-same-origin", policy)
            self.assertNotIn("unsafe-eval", policy)
            self.assertNotIn(b"client_session_token", response.data)
            self.assertTrue(
                {"single", "ab", "panel", "staged", "custom", "segment"}
                <= {r["id"] for r in c.get("/api/projects").json["projects"]}
            )
            segment = c.get("/api/projects/segment/items/1").get_json()
            self.assertEqual(
                [f["kind"] for f in segment["step"]["fields"]], ["multiple_choice", "interval", "text"]
            )
            self.assertEqual([t["role"] for t in segment["tracks"]], ["target"])
            for task in c.get("/api/tasks").json["tasks"]:
                self.assertEqual(c.get("/api/tasks/" + task["id"]).status_code, 200)
