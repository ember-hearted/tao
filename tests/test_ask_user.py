"""ask_user 的参数形状。"""

from __future__ import annotations

import unittest

from agent.ask_user import Question
from ai.message import JsonValue


class QuestionParseTest(unittest.TestCase):
    def test_free_text_without_options(self) -> None:
        question = Question.parse({"question": " 给谁看? "})
        self.assertEqual(question.text, "给谁看?")
        self.assertEqual((question.options, question.recommended), ((), None))

    def test_options_take_two_to_four_and_require_a_matching_recommendation(self) -> None:
        params: dict[str, JsonValue] = {
            "question": "选?",
            "options": ["A", "B", "C", "D"],
            "recommended": "C",
        }
        question = Question.parse(params)
        self.assertEqual(question.options, ("A", "B", "C", "D"))
        self.assertEqual(question.recommended, "C")
        with self.assertRaisesRegex(ValueError, "2 到 4"):
            Question.parse({"question": "选?", "options": ["A"], "recommended": "A"})
        with self.assertRaisesRegex(ValueError, "2 到 4"):
            Question.parse(
                {"question": "选?", "options": ["A", "B", "C", "D", "E"], "recommended": "A"}
            )
        with self.assertRaisesRegex(ValueError, "recommended"):
            Question.parse({"question": "选?", "options": ["A", "B"]})
        with self.assertRaisesRegex(ValueError, "recommended"):
            Question.parse({"question": "选?", "options": ["A", "B"], "recommended": "C"})

    def test_recommended_without_options_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "recommended"):
            Question.parse({"question": "选?", "recommended": "A"})

    def test_extra_or_duplicate_fields_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            Question.parse({"question": "选?", "kind": "question"})
        with self.assertRaisesRegex(ValueError, "不重复"):
            Question.parse({"question": "选?", "options": ["A", "A"], "recommended": "A"})


if __name__ == "__main__":
    unittest.main()
