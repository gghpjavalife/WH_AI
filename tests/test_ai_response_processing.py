import json
from unittest.mock import MagicMock, patch

import pytest

from services.ai import ask_llm_agent


def _ask_with_response(content):
    response = MagicMock(text=content)
    chat = MagicMock()
    chat.send_message.return_value = response
    client = MagicMock()
    client.__enter__.return_value = client
    client.chats.create.return_value = chat
    with patch("services.ai.genai.Client", return_value=client):
        return ask_llm_agent(
            portfolio_summary="portfolio",
            available_cash=1000,
            live_prices={"RELIANCE": 110, "TCS": 105},
            candidate_tickers=["RELIANCE"],
            api_key="test-key",
            model="test-model",
        )


def _target(ticker, *, risk_reward=999):
    return {
        "Ticker": ticker,
        "Entry_Price": 100,
        "Target_Price": 120,
        "Stop_Loss": 90,
        "Risk_Reward_Ratio": risk_reward,
        "Confidence_Score": 80,
        "Holding_Period": "2-6 weeks",
        "Reasoning": "Supported by supplied data",
        "Entry_Rationale": "Wait for the entry level",
        "Risk_Rationale": "Exit below the stop",
    }


def test_ai_response_normalization_preserves_legacy_defaults_and_target_filtering():
    content = json.dumps(
        {
            "analysis": "review",
            "cash_deployment_list": [
                _target(" reliance "),
                _target("RELIANCE", risk_reward=2),
                _target("TCS"),
            ],
        }
    )

    result = _ask_with_response(content)

    assert result == {
        "analysis": (
            "review\n\n2 recommendation(s) were excluded because they were "
            "duplicate or lacked a supported authenticated live quote."
        ),
        "assessment": {
            "sentiment": "cautious",
            "summary": "review",
            "strengths": [],
            "warnings": [
                "The provider did not return categorized assessment details."
            ],
            "suggestions": [],
        },
        "cash_deployment_list": [
            {
                "Ticker": "RELIANCE",
                "Current_Price": 110.0,
                "Entry_Price": 100.0,
                "Target_Price": 120.0,
                "Stop_Loss": 90.0,
                "Risk_Reward_Ratio": 2.0,
                "Holding_Period": "2-6 weeks",
                "Entry_Rationale": "Wait for the entry level",
                "Risk_Rationale": "Exit below the stop",
                "Confidence_Score": 80.0,
                "Reasoning": "Supported by supplied data",
                "Sector": "Energy",
            }
        ],
    }


def test_ai_response_normalization_validates_assessment_and_removes_scenarios():
    result = _ask_with_response(
        json.dumps(
            {
                "analysis": "review",
                "assessment": {
                    "sentiment": "positive",
                    "summary": "Supported summary",
                    "strengths": ["Cash is available"],
                    "warnings": [],
                    "suggestions": ["Review before acting"],
                    "scenarios": [{"title": "Ignored legacy field"}],
                },
                "cash_deployment_list": [],
            }
        )
    )

    assert result["assessment"] == {
        "sentiment": "positive",
        "summary": "Supported summary",
        "strengths": ["Cash is available"],
        "warnings": [],
        "suggestions": ["Review before acting"],
    }


def test_ai_response_normalization_preserves_assessment_validation_errors():
    with pytest.raises(RuntimeError, match="Gemini returned an invalid assessment sentiment."):
        _ask_with_response(
            json.dumps(
                {
                    "analysis": "review",
                    "assessment": {
                        "sentiment": "unknown",
                        "summary": "Supported summary",
                        "strengths": [],
                        "warnings": [],
                        "suggestions": [],
                    },
                    "cash_deployment_list": [],
                }
            )
        )


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("not-a-target", "Gemini returned a malformed trade target."),
        (
                {**_target("RELIANCE"), "Confidence_Score": 101},
                "Gemini returned an unsupported or invalid trade target.",
        ),
    ],
)
def test_ai_response_normalization_preserves_trade_target_validation(target, message):
    with pytest.raises(RuntimeError, match=message):
        _ask_with_response(
            json.dumps({"analysis": "review", "cash_deployment_list": [target]})
        )


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("", "Gemini returned an empty analysis response."),
        ("not-json", "Gemini returned invalid JSON."),
        ("[]", "Gemini returned an invalid portfolio analysis."),
        (
                '{"analysis":"review"}',
                "Gemini response is missing the required JSON fields.",
        ),
    ],
)
def test_ai_response_normalization_preserves_existing_parse_errors(content, message):
    with pytest.raises(RuntimeError, match=message):
        _ask_with_response(content)
