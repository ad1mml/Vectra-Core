"""
schema.py
==============================================================================
VectraCore prompts v2 - output schemas, one per plan.

The key names below are IDENTICAL to the keys the current backend (app.py) and
frontend (work.html) already read, so these prompts are a drop-in replacement.
Three keys keep a legacy name but carry a broader meaning (see core.py,
COMMON_FIELD_NOTES):
    support_resistance  -> KEY LEVELS MAP (S/R, trendlines, liquidity pools...)
    liquidity_sweep     -> LIQUIDITY / TRAP EVENT (sweep, false break, spring...)
    change_of_character -> SHIFT / CONFIRMATION (BOS, CHOCH, MA reclaim...)

The schema text inside every prompt is generated from these lists with
json.dumps, so it is always valid JSON and can never drift from the keys.
"""

import json

# (key, default value). Numbers are numbers, everything else is a string.
DEFAULT_FIELDS = [
    ("symbol", ""),
    ("timeframe", ""),
    ("chart_type", ""),
    ("current_price", ""),
    ("previous_analysis_link", ""),
    ("market_structure", ""),
    ("support_resistance", ""),
    ("demand_supply", ""),
    ("liquidity_sweep", ""),
    ("fair_value_gaps", ""),
    ("change_of_character", ""),
    ("decision", ""),
    ("entry", ""),
    ("stop_loss", ""),
    ("take_profit", ""),
    ("risk_reward", ""),
    ("buy_probability", 0),
    ("sell_probability", 0),
    ("buy_trigger", ""),
    ("sell_trigger", ""),
    ("reasoning", ""),
]

PRO_FIELDS = [
    ("symbol", ""),
    ("timeframe", ""),
    ("chart_type", ""),
    ("current_price", ""),
    ("previous_analysis_link", ""),
    ("market_structure", ""),
    ("support_resistance", ""),
    ("demand_supply", ""),
    ("liquidity_sweep", ""),
    ("fair_value_gaps", ""),
    ("change_of_character", ""),
    ("order_flow_read", ""),
    ("institutional_score", 0),
    ("decision", ""),
    ("entry", ""),
    ("stop_loss", ""),
    ("take_profit", ""),
    ("risk_reward", ""),
    ("buy_probability", 0),
    ("sell_probability", 0),
    ("buy_trigger", ""),
    ("sell_trigger", ""),
    ("reasoning", ""),
]

VIP_FIELDS = [
    ("symbol", ""),
    ("timeframe", ""),
    ("chart_type", ""),
    ("current_price", ""),
    ("previous_analysis_link", ""),
    ("market_structure", ""),
    ("support_resistance", ""),
    ("demand_supply", ""),
    ("liquidity_sweep", ""),
    ("fair_value_gaps", ""),
    ("change_of_character", ""),
    ("order_flow_read", ""),
    ("institutional_score", 0),
    ("market_regime", ""),
    ("monetary_policy_context", ""),
    ("geopolitical_risk", ""),
    ("decision", ""),
    ("entry", ""),
    ("stop_loss", ""),
    ("take_profit_1", ""),
    ("take_profit_2", ""),
    ("take_profit_3", ""),
    ("risk_reward", ""),
    ("buy_probability", 0),
    ("sell_probability", 0),
    ("buy_trigger", ""),
    ("sell_trigger", ""),
    ("vip_self_review", ""),
    ("reasoning", ""),
]

CHAT_FIELDS = [("answer", "")]


def keys(fields):
    return [k for k, _ in fields]


def render_schema(fields):
    """Pretty JSON skeleton for the prompt (valid JSON, 4-space indent)."""
    return json.dumps({k: v for k, v in fields}, indent=4, ensure_ascii=False)
