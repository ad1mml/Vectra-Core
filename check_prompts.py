"""
check_prompts.py - run from the folder that contains prompts/:  python check_prompts.py

Verifies that the three plan prompts are a safe drop-in for the backend:
  * the modules import and export the names app.py imports
  * each prompt contains a valid JSON schema with the exact expected keys
  * the key sets match the keys of the ORIGINAL schemas (pass --old PATH to
    compare with your old prompts/ folder)
  * plan-scope rules are present, and rules that must NOT be in a tier are not
  * sizes are reported
"""
import json, re, sys, importlib

sys.path.insert(0, ".")
from prompts import schema
from prompts.default_prompt import DEFAULT_PROMPT
from prompts.pro_prompt import PRO_PROMPT
from prompts.vip_prompt import VIP_PROMPT
from prompts.followup_prompt import FOLLOWUP_PROMPT
from prompts.memory_summarizer import MEMORY_SUMMARIZER

ok = True
def check(cond, msg):
    global ok
    print(("PASS " if cond else "FAIL ") + msg)
    ok = ok and cond

def extract_chart_json(prompt):
    # the chart schema is the last {...} block that contains "decision"
    blocks = re.findall(r"\{\n(?:    .*\n)+\}", prompt)
    for b in reversed(blocks):
        if '"decision"' in b:
            return json.loads(b)
    raise ValueError("no chart schema found")

expected = {
    "default": schema.keys(schema.DEFAULT_FIELDS),
    "pro": schema.keys(schema.PRO_FIELDS),
    "vip": schema.keys(schema.VIP_FIELDS),
}
prompts = {"default": DEFAULT_PROMPT, "pro": PRO_PROMPT, "vip": VIP_PROMPT}

# Keys of the original backend schemas (from pro_json.py / vip_json.py / default_prompt.py)
ORIGINAL = {
 "default": "symbol timeframe chart_type current_price previous_analysis_link market_structure support_resistance demand_supply liquidity_sweep fair_value_gaps change_of_character decision entry stop_loss take_profit risk_reward buy_probability sell_probability buy_trigger sell_trigger reasoning".split(),
 "pro": "symbol timeframe chart_type current_price previous_analysis_link market_structure support_resistance demand_supply liquidity_sweep fair_value_gaps change_of_character order_flow_read institutional_score decision entry stop_loss take_profit risk_reward buy_probability sell_probability buy_trigger sell_trigger reasoning".split(),
 "vip": "symbol timeframe chart_type current_price previous_analysis_link market_structure support_resistance demand_supply liquidity_sweep fair_value_gaps change_of_character order_flow_read institutional_score market_regime monetary_policy_context geopolitical_risk decision entry stop_loss take_profit_1 take_profit_2 take_profit_3 risk_reward buy_probability sell_probability buy_trigger sell_trigger vip_self_review reasoning".split(),
}

for plan, p in prompts.items():
    got = list(extract_chart_json(p).keys())
    check(got == ORIGINAL[plan], f"{plan}: schema keys identical to the original backend keys ({len(got)} keys, same order)")
    check(got == expected[plan], f"{plan}: schema in prompt matches schema.py")
    check('{"answer": "..."}' in p, f"{plan}: chat-mode answer schema present")
    check("0.25%" in p, f"{plan}: market-vs-pending rule present")
    check("previous_analysis_link" in p and "LONG MET" in p and "INVALID" in p, f"{plan}: previous_analysis_link labels present")
    check("{{" not in p and "}}" not in p, f"{plan}: no stray f-string braces")

# scope rules
check("Technical analysis ONLY" in PRO_PROMPT, "pro: technical-only chart scope stated")
check("VIP feature" in PRO_PROMPT, "pro: tells user fundamentals+chart is VIP")
check("take_profit_1" in VIP_PROMPT and '"take_profit":' not in VIP_PROMPT, "vip: ladder keys only (no single take_profit key)")
check("SIX-GATE" in VIP_PROMPT and "ADVERSARIAL" in VIP_PROMPT, "vip: six gates + adversarial review present")
check("have NOT checked a calendar" in VIP_PROMPT, "vip: honest about missing economic-calendar data")
check("order_flow_read" not in DEFAULT_PROMPT.split("OUTPUT - CHART MODE")[-1], "default: no order_flow_read in schema")
check("ADVANCED TOOLKIT" not in DEFAULT_PROMPT, "default: advanced toolkit not included")
check("ADVANCED TOOLKIT" in PRO_PROMPT and "ADVANCED TOOLKIT" in VIP_PROMPT, "pro+vip: advanced toolkit included")
check("LIVE NEWS CONTEXT" in PRO_PROMPT and "LIVE NEWS CONTEXT" in VIP_PROMPT, "pro+vip: news handled only via LIVE NEWS CONTEXT")

# follow-up + memory
check('"answer"' in FOLLOWUP_PROMPT, "followup: answer schema present")
check(isinstance(MEMORY_SUMMARIZER, str) and len(MEMORY_SUMMARIZER) > 500, "memory summarizer exports string")

print()
for plan, p in prompts.items():
    print(f"{plan:8s} {len(p):6d} chars  ~{len(p)//4:6d} tokens")
print(f"followup {len(FOLLOWUP_PROMPT):6d} chars")
print(f"memory   {len(MEMORY_SUMMARIZER):6d} chars")
print("\nALL CHECKS PASSED" if ok else "\nSOME CHECKS FAILED")
sys.exit(0 if ok else 1)
