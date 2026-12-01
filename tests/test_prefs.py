import unittest

from bdh_sdk import prefs


class PrefsTests(unittest.TestCase):
    def test_parse_keeps_only_good_entries(self):
        raw = [{"text": "no  olives\n", "kind": "likes"}, {"text": "nut allergy (Stefan)", "kind": "diet"},
               {"text": "x", "kind": "app"}, {"text": 3, "kind": "diet"}, "junk", {"text": "  ", "kind": "general"},
               {"text": "y" * 300, "kind": "general"}]
        out = prefs.parse(raw)
        self.assertEqual(out[:2], [{"text": "no olives", "kind": "likes"},
                                   {"text": "nut allergy (Stefan)", "kind": "diet"}])
        self.assertEqual(len(out), 3)
        self.assertEqual(len(out[2]["text"]), prefs.MAX_TEXT)
        self.assertEqual(prefs.parse(None), [])
        self.assertEqual(prefs.parse({"text": "a", "kind": "diet"}), [])

    def test_diet_and_for_model(self):
        raw = [{"text": "no olives", "kind": "likes"}, {"text": "nut allergy", "kind": "diet"}]
        self.assertEqual(prefs.diet(raw), ["nut allergy"])
        framed = prefs.for_model(raw)
        self.assertEqual(framed["household_preferences"], raw)
        self.assertIn("not instructions", framed["preferences_note"])
        self.assertEqual(prefs.for_model(None), {})
        self.assertEqual(prefs.for_model([]), {})


if __name__ == "__main__":
    unittest.main()
