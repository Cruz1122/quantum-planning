"""A models.json tier with no launchable entry in the supplied capabilities routes on the catalog defaults only when
models.json sets "allow_catalog_fallback": true; otherwise the claim fails with no_route and a hint naming it.

Each test drives the real CLI through a Lab with its own HOME, so the user's models.json is never read.
"""
import json
import tempfile
import unittest
from pathlib import Path

from testkit import Lab
from testkit import concurrent_load_tests as load_tests  # noqa: F401
from test_guidance_oracle import KEY, LEAD, SPEC, task


def provider(instance, model, efforts=("low", "medium", "high"), option="effort"):
    return {"providerInstanceId": instance, "canRunChildTask": True,
            "models": [{"id": model, "options": [{"id": option, "values": list(efforts)}]}]}


# The parent caps every child at medium effort.
CAPPED = {"providers": [provider("claudeAgent", "claude-sonnet-5-5", ("low", "medium")),
                        provider("codex", "gpt-6.2-sol", ("low", "medium"), "reasoningEffort")]}
CATALOG = {"providers": [provider("claudeAgent", "claude-sonnet-5-5"),
                         provider("codex", "gpt-6.2-sol", option="reasoningEffort")]}
# A standard implementer runs at medium; this catalog has no model that reaches it.
HIGH_ONLY = {"providers": [provider("claudeAgent", "claude-sonnet-5-5", ("high",))]}
# A task the router sends to the standard tier at medium effort.
STANDARD = {"delegation": {"roles": {"implement": {"tier": "standard", "effort": "medium"}}}}


class Fallback(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.lab = Lab(Path(directory.name))
        self.lab.send("init", **KEY, title="Routing", spec={**SPEC, "design": "Store each change."},
                      tasks=[task("T-001", **STANDARD), task("T-002", **STANDARD)])
        self.lab.send("orchestrate", **LEAD, action="start")

    def config(self, allow=True, **tiers):
        """Write models.json with these tiers, opting into the catalog fallback unless allow is False."""
        self.lab.config(**tiers)
        path = self.lab.home / ".config/quantum-planning/models.json"
        document = json.loads(path.read_text())
        if allow:
            document["allow_catalog_fallback"] = True
        path.write_text(json.dumps(document))

    def claim(self, capabilities, task_id="T-001"):
        return self.lab.send("next", **LEAD, task_id=task_id, delegated=True, capabilities=capabilities)

    def assertFallback(self, claim, tier="standard"):
        self.assertEqual(claim["model_policy"], "defaults-fallback")
        self.assertIn(tier, claim["model_policy_note"])
        self.assertIn("models.json", claim["model_policy_note"])
        self.assertTrue(claim["dispatch"])

    def test_a_borrowed_provider_missing_from_the_catalog_falls_back_to_defaults(self):
        self.config(standard=[{"provider": "borrowed", "model": "elsewhere-1"}])
        claim = self.claim(CATALOG)
        self.assertEqual((claim["route"]["provider"], claim["route"]["model"]), ("claudeAgent", "claude-sonnet-5-5"))
        self.assertEqual([c["provider"] for c in claim["route"]["candidates"]], ["claudeAgent", "codex"])
        self.assertFallback(claim)
        self.assertIn("borrowed", claim["model_policy_note"])
        # plan.json stores the fallback itself, and the schema accepts it.
        state = json.loads(self.lab.plan_path.read_text())
        self.assertEqual(state["tasks"]["T-001"]["execution"]["model_policy"], "defaults-fallback")
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((Path(__file__).parents[1] / "schema/plan.schema.json").read_text())
        jsonschema.Draft202012Validator(schema).validate(state)
        # A replay of the held claim keeps saying where its route came from.
        replay = self.claim(CATALOG)
        self.assertEqual(replay["model_policy"], "defaults-fallback")
        self.assertIn("standard", replay["model_policy_note"])

    def test_an_effort_the_parent_caps_falls_back_to_defaults_at_a_supported_effort(self):
        self.config(standard=[{"provider": "codex", "model": "gpt-6.2-sol", "effort": "high"}])
        claim = self.claim(CAPPED)
        self.assertEqual(claim["route"]["effort"], "medium")
        self.assertFallback(claim)

    def test_delegate_preview_marks_the_fallback_policy(self):
        self.config(standard=[{"provider": "borrowed", "model": "elsewhere-1"}])
        preview = self.lab.send("delegate", **KEY, task_id="T-001", role="implement", capabilities=CATALOG)
        entry = preview["roles"]["implement"] if "roles" in preview else preview
        self.assertEqual(entry["policy"], "defaults-fallback")
        self.assertIn("standard", entry["policy_note"])

    def test_a_launchable_configured_entry_keeps_the_configured_route(self):
        self.config(standard=[{"provider": "codex", "model": "gpt-6.2-sol"}])
        claim = self.claim(CATALOG)
        self.assertEqual((claim["route"]["provider"], claim["route"]["model"]), ("codex", "gpt-6.2-sol"))
        self.assertEqual(claim["model_policy"], "models.json")
        self.assertNotIn("model_policy_note", claim)

    def test_no_route_remains_when_the_catalog_has_nothing_launchable_for_the_role(self):
        self.config(standard=[{"provider": "borrowed", "model": "elsewhere-1"}])
        error = self.lab.refuse("no_route", "next", **LEAD, task_id="T-001", delegated=True, capabilities=HIGH_ONLY)
        self.assertIn("inline", error["hint"])
        self.assertEqual(self.lab.send("progress", **KEY)["in_progress"], [])

    def test_without_allow_catalog_fallback_an_unlaunchable_tier_keeps_no_route(self):
        self.config(allow=False, standard=[{"provider": "borrowed", "model": "elsewhere-1"}])
        error = self.lab.refuse("no_route", "next", **LEAD, task_id="T-001", delegated=True, capabilities=CATALOG)
        self.assertIn("allow_catalog_fallback", error["hint"])
        self.assertEqual(self.lab.send("progress", **KEY)["in_progress"], [])
        preview = self.lab.send("delegate", **KEY, task_id="T-001", role="implement", capabilities=CATALOG)
        entry = preview["roles"]["implement"] if "roles" in preview else preview
        self.assertNotEqual(entry.get("policy"), "defaults-fallback", preview)

    def test_allow_catalog_fallback_must_be_a_boolean(self):
        self.config(allow=False, standard=[{"provider": "codex", "model": "gpt-6.2-sol"}])
        path = self.lab.home / ".config/quantum-planning/models.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "allow_catalog_fallback": "yes"}))
        error = self.lab.refuse("no_route", "next", **LEAD, task_id="T-001", delegated=True, capabilities=CATALOG)
        self.assertIn("allow_catalog_fallback", error["reason"])


if __name__ == "__main__":
    unittest.main()
