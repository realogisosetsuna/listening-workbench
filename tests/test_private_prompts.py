from copy import deepcopy
import json
import unittest
from pathlib import Path
from ops import intake

from core.private_steps import check_prompts, load_submission
from tests import test_projects as projects


class PrivatePrompts(unittest.TestCase):
    def test_two_private_prompts_are_only_released_after_separate_confirmations(self):
        fixture = projects.ProjectsTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        task = deepcopy(projects.SPEC)
        public = task["steps"]
        public[1]["fields"][0]["label"] = "语气符合「{{private:低声耳语|兴高采烈}}」吗"
        projects.write_json(fixture.task, task)
        fixture.binding.update(version="prompts")
        fixture.bind()
        rows = []
        for i, word in enumerate(["低声耳语", "兴高采烈"], 1):
            steps = deepcopy(public)
            steps[1]["fields"][0]["label"] = f"语气符合「{word}」吗"
            check_prompts(public, steps, fixture.tracks)
            rows.append(dict(id=f"q{i}", tracks=fixture.tracks, steps=steps))
        (fixture.data / "manifest.jsonl").write_text("\n".join(map(json.dumps, rows)))
        self.assertEqual(len(load_submission(fixture.root, "compare", fixture.binding)["items"]), 2)
        trusted = Path(__file__).resolve().parents[1]
        self.assertEqual(
            intake.validate(trusted, fixture.root, "compare", fixture.binding, 2),
            load_submission(fixture.root, "compare", fixture.binding)["fingerprint"],
        )
        fixture.app = fixture.start()
        user = fixture.login()
        for number in (1, 2):
            url = f"{projects.BASE}/items/{number}"
            item = user.get(url).json
            self.assertNotIn("低声耳语", str(item))
            self.assertNotIn("兴高采烈", str(item))
            ids = [t["id"] for t in item["tracks"]]
            reply = user.put(
                url,
                json=dict(version="prompts", revision=0, heard=ids, values={"choice": ids[1]}, confirm=True),
            )
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(reply.json["step"], rows[number - 1]["steps"][1])
            self.assertEqual(reply.json["locked"]["choice"], ids[1])
        for change in ("early", "listen", "range", "no-prompt", "unmarked", "reversed"):
            altered = deepcopy(rows[0]["steps"])
            if change == "early":
                altered[0]["fields"][0]["label"] = "改写"
            elif change == "listen":
                altered[0]["listen"] = []
            elif change == "range":
                altered[1]["fields"][0]["max"] = 10
            elif change == "no-prompt":
                altered = deepcopy(public)
            elif change == "reversed":
                altered[1]["fields"][0]["label"] = "语气符合「越小越好」吗"
            else:
                altered[1]["fields"][0]["label"] = "替换全部文案"
            with self.assertRaises(ValueError):
                check_prompts(public, altered, fixture.tracks)
            rows[1]["steps"] = altered
            (fixture.data / "manifest.jsonl").write_text("\n".join(map(json.dumps, rows)))
            with self.assertRaises(ValueError):
                load_submission(fixture.root, "compare", fixture.binding)
            with self.assertRaises(ValueError):
                intake.validate(trusted, fixture.root, "compare", fixture.binding, 2)
