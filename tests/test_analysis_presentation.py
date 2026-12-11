import unittest

from streamlit.testing.v1 import AppTest

from features.analysis.panel import (
    analysis_sentiment,
    format_analysis_time,
)
from ui.helpers import signed_in_label_html


class AnalysisPresentationTests(unittest.TestCase):
    def test_signed_in_label_is_inline_grey_and_does_not_wrap(self):
        markup = signed_in_label_html("CHINNA KRISHNAIA GARI GURUSWAMY")

        self.assertIn("white-space:nowrap", markup)
        self.assertIn("color:rgba(250,250,250,.6)", markup)
        self.assertIn("Signed in as", markup)
        self.assertIn("CHINNA KRISHNAIA GARI GURUSWAMY", markup)


    def test_analysis_time_is_formatted_for_the_configured_timezone(self):
        rendered_time = format_analysis_time("2026-11-01T10:00:00+05:30")

        self.assertIn("01 Nov 2026", rendered_time)
        self.assertIn(":", rendered_time)
        self.assertNotEqual("Analysis time unavailable", rendered_time)


    def test_analysis_summary_stays_visible_with_details_collapsed(self):
        app = AppTest.from_string(
            """
import streamlit as st
from features.analysis.panel import render_analysis_brief

st.session_state["analysis_timestamps"] = {
    "all": "2026-11-01T10:00:00+05:30",
}
st.session_state["analysis_metadata"] = {
    "all": {"provider": "Gemini", "model": "fast-model"},
}
render_analysis_brief(
    {
        "analysis": "The portfolio has mixed performance.",
        "assessment": {
            "sentiment": "cautious",
            "summary": "Portfolio performance is mixed.",
            "strengths": [],
            "warnings": ["Concentration risk."],
            "suggestions": [],
            "scenarios": [
                {
                    "title": "Downside case",
                    "condition": "The leading holding declines.",
                    "implication": "Review concentration.",
                },
            ],
        },
    },
    title="Equities AI brief",
    collapsible=True,
    last_analyzed_at=st.session_state["analysis_timestamps"]["all"],
    analysis_metadata=st.session_state["analysis_metadata"]["all"],
)
"""
        ).run()

        self.assertIn(
            "Portfolio performance is mixed.",
            [element.value for element in app.markdown],
        )
        self.assertEqual(app.expander[0].label, "Equities AI brief")
        self.assertFalse(app.expander[0].proto.expanded)
        self.assertEqual(app.button, [])
        rendered_text = [element.value for element in app.markdown]
        self.assertFalse(any("AI-powered portfolio review" in item for item in rendered_text))
        self.assertFalse(any("decision-support view" in item for item in rendered_text))
        self.assertFalse(any("Downside case" in item for item in rendered_text))
        self.assertFalse(any("Overall status" in item for item in rendered_text))
        timestamp_markup = next(
            item for item in rendered_text if "Last AI analysis:" in item
        )
        self.assertIn("text-align:right", timestamp_markup)
        self.assertIn("white-space:nowrap", timestamp_markup)
        self.assertIn(
            "Last AI analysis:&nbsp;<strong>01 Nov 2026 · 10:00:00 IST · "
            "Provider: Gemini · Model: fast-model</strong>",
            timestamp_markup,
        )
        self.assertNotIn("<br>", timestamp_markup)
        self.assertIn("color:rgba(250,250,250,.6)", timestamp_markup)
        self.assertEqual(
            analysis_sentiment(
                {"assessment": {"sentiment": "cautious"}}
            ),
            "cautious",
        )

    def test_analysis_brief_has_no_run_button(self):
        app = AppTest.from_string(
            """
import streamlit as st
from features.analysis.panel import render_analysis_brief

render_analysis_brief(
    None,
    title="Equities AI brief",
    placeholder=True,
)
"""
        ).run()

        self.assertFalse(app.exception)
        self.assertEqual(app.button, [])


    def test_signed_in_identity_is_icon_text_not_a_button(self):
        app = AppTest.from_string(
            """
import streamlit as st
st.markdown(
    ":gray[:material/account_circle: **Signed in as**] "
    "**CHINNA KRISHNAIA GARI GURUSWAMY**"
)
st.button(
    " ",
    key="disconnect",
    type="primary",
    icon=":material/swap_horiz:",
    help="Disconnect this broker and connect another account.",
)
"""
        ).run()

        self.assertIn(
            ":gray[:material/account_circle: **Signed in as**] "
            "**CHINNA KRISHNAIA GARI GURUSWAMY**",
            [element.value for element in app.markdown],
        )
        self.assertEqual([button.label for button in app.button], [" "])
        self.assertEqual(app.button[0].proto.type, "primary")



if __name__ == "__main__":
    unittest.main()
