import unittest

from api.content_schema import ContentValidationError, LINE_ROLES, normalize_content_payload


def valid_payload():
    return {
        "topic_a": "A", "topic_b": "B", "title_a": "A", "title_b": "B",
        "hook_text": "HOOK A B", "cta_text": "CTA A B",
        "lines": [
            {"id": i, "role": role, "text": f"LINE {i} KEY WORD", "image_prompt": f"scene {i}"}
            for i, role in enumerate(LINE_ROLES, start=1)
        ],
        "thumbnail_prompt": "thumbnail", "cta_prompt": "cta",
        "left_prompt": "left", "right_prompt": "right",
    }


class ContentSchemaTests(unittest.TestCase):
    def test_v2_valid_payload_is_strictly_valid(self):
        value = normalize_content_payload(valid_payload(), strict=True)
        self.assertTrue(value["is_valid"])
        self.assertEqual(12, len(value["lines"]))
        self.assertEqual("cta", value["lines"][11]["role"])

    def test_legacy_nested_prompts_are_normalized_and_lines_are_padded(self):
        value = normalize_content_payload({
            "topic_a": "A", "topic_b": "B",
            "lines": [{"id": 1, "text": "legacy"}],
            "image_prompts": {"thumbnail": "thumb", "card_left": "left", "card_right": "right"},
        })
        self.assertEqual("thumb", value["thumbnail_prompt"])
        self.assertEqual("left", value["left_prompt"])
        self.assertEqual("right", value["right_prompt"])
        self.assertEqual(12, len(value["lines"]))
        self.assertFalse(value["is_valid"])
        self.assertIn("line 12 text is required", value["validation_errors"])

    def test_ready_rejects_missing_scene_prompts(self):
        payload = valid_payload()
        payload["lines"][3]["image_prompt"] = ""
        with self.assertRaises(ContentValidationError) as error:
            normalize_content_payload(payload, strict=True)
        self.assertIn("line 4 image_prompt is required", error.exception.errors)


if __name__ == "__main__":
    unittest.main()

