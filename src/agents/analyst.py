"""
src/agents/analyst.py

The Analyst weighs MARKET evidence and ARTICLE evidence together and returns
INVEST or HOLD. The LLM makes that decision. Trade direction (BUY or SELL) is
NOT chosen here: the RiskManager derives it from the price trend.

Flow (ONE model call per ticker)
  1. Python collects the evidence the model is allowed to see:
       - market facts: close, SMA 10, RSI, sentiment score, and the price trend
         exactly as the RiskManager will measure it (so the model can see what
         direction a trade would take);
       - articles: dated, de-duplicated, last NEWS_LOOKBACK_DAYS days, each with
         the direction the scoring stage gave it;
       - earlier coverage of the ticker (context only).
  2. The model first labels every article with a closed-set category (the
     reliable part of the earlier design: concrete company event, analyst
     opinion, rumour, routine item, sector news, other).
  3. With those labels written down, the model assesses which evidence is
     relevant and significant, whether the market evidence supports or
     contradicts it, and returns signal, confidence and a one-sentence
     justification that names the decisive articles.
  4. Python validates the answer. It can only make a decision SAFER: an
     unusable answer becomes HOLD, and objective vetoes turn INVEST into
     HOLD (flat price trend; no concrete event at all). It never turns HOLD into INVEST.

No Python rule decides INVEST. The old rule-based decision is still computed
and stored as analyst_rule_signal, for comparison only.

No eligible news -> HOLD without a model call (set RAATS_ANALYST_ALLOW_NO_NEWS=1
to let the model judge on market evidence alone).
"""

import copy
import json
import logging
import math
import os
import re
import time
from collections import Counter
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Tuple

try:
    import ollama
except ImportError:
    ollama = None

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("raats.agent.analyst")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


DEFAULT_ANALYST_MODEL = os.environ.get("RAATS_ANALYST_MODEL", "Melioda96/Qwen-Open-Finance-R-8B")
NEWS_LOOKBACK_DAYS = 7
MAX_NEWS_ARTICLES = 10

ANALYST_NUM_PREDICT = int(_env_float("RAATS_ANALYST_NUM_PREDICT", 700))
ANALYST_NUM_CTX = int(_env_float("RAATS_ANALYST_NUM_CTX", 8192))
ANALYST_TEMPERATURE = _env_float("RAATS_ANALYST_TEMPERATURE", 0.0)

NO_NEWS_CONFIDENCE = 0.90
MIN_INVEST_CONFIDENCE = _env_float("RAATS_ANALYST_MIN_INVEST_CONF", 0.60)
ALLOW_NO_NEWS = _env_flag("RAATS_ANALYST_ALLOW_NO_NEWS", False)

TREND_VETO = _env_flag("RAATS_ANALYST_TREND_VETO", True)
REQUIRE_EVENT = _env_flag("RAATS_ANALYST_REQUIRE_EVENT", True)
VETO_HOLD_CONFIDENCE = 0.70


# ---------------------------------------------------------------------------
# Label vocabulary
# ---------------------------------------------------------------------------

# Confirmed, financially meaningful events involving the company itself.
MATERIAL_CATEGORIES = (
    "earnings_result",
    "guidance_change",
    "contract_win_loss",
    "regulatory_action",
    "legal_action",
    "cybersecurity_incident",
    "recall_disruption",
    "operational_disruption",
    "corporate_action",
    "management_change",
)

# These categories cannot justify INVEST on their own.
NON_MATERIAL_CATEGORIES = (
    "analyst_opinion",
    "rumour",
    "routine_event",
    "sector_macro",
    "other",
)

CATEGORY_ORDER = list(MATERIAL_CATEGORIES) + list(NON_MATERIAL_CATEGORIES)
VALID_CATEGORIES = set(CATEGORY_ORDER)
VALID_DIRECTIONS = ("positive", "negative", "neutral")

_CATEGORY_ALIASES = {
    "earnings": "earnings_result",
    "results": "earnings_result",
    "guidance": "guidance_change",
    "outlook": "guidance_change",
    "contract": "contract_win_loss",
    "customer": "contract_win_loss",
    "regulatory": "regulatory_action",
    "regulation": "regulatory_action",
    "lawsuit": "legal_action",
    "litigation": "legal_action",
    "legal": "legal_action",
    "cyber": "cybersecurity_incident",
    "cybersecurity": "cybersecurity_incident",
    "data_breach": "cybersecurity_incident",
    "hack": "cybersecurity_incident",
    "ransomware": "cybersecurity_incident",
    "recall": "recall_disruption",
    "disruption": "operational_disruption",
    "shutdown": "operational_disruption",
    "outage": "operational_disruption",
    "dilution": "corporate_action",
    "financing": "corporate_action",
    "merger": "corporate_action",
    "acquisition": "corporate_action",
    "bankruptcy": "corporate_action",
    "restructuring": "corporate_action",
    "job_cuts": "corporate_action",
    "layoffs": "corporate_action",
    "workforce_reduction": "corporate_action",
    "management": "management_change",
    "leadership": "management_change",
    "ceo_change": "management_change",
    "analyst": "analyst_opinion",
    "opinion": "analyst_opinion",
    "rumor": "rumour",
    "routine": "routine_event",
    "event": "routine_event",
    "macro": "sector_macro",
    "sector": "sector_macro",
    "industry": "sector_macro",
    "competitor": "sector_macro",
}

ANALYST_SCHEMA = {
    "type": "object",
    "properties": {
        "articles": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "category": {"type": "string", "enum": CATEGORY_ORDER},
                    "direction": {"type": "string", "enum": list(VALID_DIRECTIONS)},
                },
                "required": ["id", "category", "direction"],
            },
        },
        "signal": {"type": "string", "enum": ["INVEST", "HOLD"]},
        "confidence": {"type": "number"},
        "justification": {"type": "string"},
    },
    "required": ["articles", "signal", "confidence", "justification"],
}

_SOFT_FLAGS = {
    "extra_label_ignored",
    "confidence_was_percent",
    "long_justification",
    "empty_justification",
    "bad_article_reference",
    "invest_without_material_event",
    "invest_below_min_confidence",
    "veto_flat_trend",
    "veto_no_event",
    "json_fallback_mode",
}

# These flags indicate that the model's response cannot be trusted.
# An INVEST with any of these flags is forced to HOLD.
_FATAL_FLAGS = {
    "no_article_list",
    "bad_label_row",
    "bad_article_id",
    "duplicate_article_id",
    "invalid_category",
    "invalid_direction",
    "missing_article_labels",
    "invalid_signal",
    "invalid_confidence",
    "missing_category",
    "missing_direction",
    "unclassified_article",
}

_SCHEMA_FORMAT_SUPPORTED = True
_EXACT_COUNT_SUPPORTED = True
_LAST_OUTPUT_MODE = "schema_exact"      # schema_exact | schema | json  (json = no enum, no forced structure)


# ---------------------------------------------------------------------------
# Analyst prompt
# ---------------------------------------------------------------------------



ANALYST_PROMPT = """You are an objective financial analyst evaluating {ticker} on {as_of_date}.

Your task is to decide whether the combined MARKET EVIDENCE and ARTICLE EVIDENCE
show a genuine opportunity that should be evaluated by the RiskManager.

You return INVEST or HOLD only. You do not choose BUY or SELL.

IMPORTANT ROLE SEPARATION

You identify and evaluate trading opportunities.
The RiskManager independently determines trade direction and manages execution risk.

INVEST does not mean BUY.
A negative opportunity can result in a SELL.
A positive opportunity can result in a BUY.
You must never reject an opportunity simply because its direction is negative
or because the price trend is DOWN.

MARKET EVIDENCE
{market_block}

ARTICLE EVIDENCE ({n_articles} articles)
{news_context}

EARLIER COVERAGE (context only; not current evidence)
{history_block}


STEP 1 - LABEL EVERY ARTICLE

Assign exactly one category and one direction to every supplied article.

{article_rule}

MATERIAL COMPANY EVENTS

These are concrete events involving {ticker} itself:

- earnings_result:
  Reported revenue, profit, margins, earnings beat or earnings miss.

- guidance_change:
  The company raises, cuts or withdraws its own forecast or outlook.

- contract_win_loss:
  A confirmed major contract, order, customer win, renewal or loss.

- regulatory_action:
  A regulator approves, clears, fines, restricts or halts the company or
  its product. A regulator dropping or dismissing an investigation is positive.

- legal_action:
  A material lawsuit, court judgment, settlement, prosecution, fraud case
  or legal dispute involving the company.

- cybersecurity_incident:
  A confirmed data breach, cyberattack, ransomware incident, security failure
  or material compromise of the company's systems or customer data.

- recall_disruption:
  A product recall, safety failure or product-related disruption.

- operational_disruption:
  A material plant shutdown, production interruption, outage, supply-chain
  disruption or other interruption to the company's operations.

- corporate_action:
  A confirmed acquisition, merger, divestiture, share or debt offering,
  dilution, restructuring, bankruptcy, layoffs or workforce reduction.

- management_change:
  A significant confirmed departure, resignation or replacement of a senior
  executive, CEO or other key company leader.

NON-MATERIAL CATEGORIES

These do not establish a concrete company event by themselves:

- analyst_opinion:
  Broker upgrades, downgrades, ratings, price targets and valuation commentary
  without new company facts.

- rumour:
  Unconfirmed reports, speculation, "sources say", reports the company denies,
  or events described as possible rather than confirmed.

- routine_event:
  Scheduled presentations, conferences, routine appointments and recurring
  announcements without a material change.

- sector_macro:
  News about competitors, other companies, the industry, commodities,
  interest rates, inflation or the wider economy.

- other:
  Vague commentary, generic forecasts, share-price speculation, trading or
  holdings activity by outside investors, or anything that does not fit
  another category.


ADDITIONAL ARTICLE CLASSIFICATION RULES

- Classify articles using their actual content, not isolated words or phrases
  in their headlines.
- Do not infer that an event occurred merely because a headline uses words
  associated with a material category.
- A valuation discussion, stock-price decline or analyst assessment is not
  automatically a company event.
- A general software-sector selloff, AI-related industry concern or market-wide
  decline is sector_macro, not cybersecurity_incident.
- cybersecurity_incident requires evidence of an actual cyber incident
  involving the company's systems or data.
- Do not classify an article as a material company event simply because
  it mentions {ticker}.
- Buying or selling of the company's shares by funds, institutions or other
  outside investors (holdings filings, "sells X shares", "acquires X shares",
  "raises stake") is the investor's action, not the company's. Classify it
  as other. A share or debt offering or dilution announced by the company
  itself remains corporate_action.
- If an article discusses another company or the wider industry, classify
  it according to its actual subject.
- Do not invent facts, events, confirmations or financial consequences that
  are not supported by the supplied article evidence.
- Every supplied article must still receive exactly one category and one
  direction, including articles that are irrelevant or non-material.
- Do not omit an article because it does not support an INVEST decision.


STEP 2 - LABEL THE DIRECTION

Direction describes the likely effect of the reported event on the company's
business or value, not the direction of the share price.

Use:
- positive: the reported event is favourable to the company.
- negative: the reported event is unfavourable to the company.
- neutral: the effect is unclear or there is no material change.

Examples:
- Confirmed job cuts or workforce reductions: corporate_action, negative.
- Confirmed data breach or ransomware attack: cybersecurity_incident, negative.
- Material lawsuit filed against the company: legal_action, negative.
- Investigation dropped or lawsuit dismissed: regulatory_action or legal_action,
  positive, when the reported outcome clearly benefits the company.
- Confirmed acquisition: corporate_action. Judge its direction from the stated
  impact. Do not assume every acquisition is positive.
- CEO resignation: management_change. Judge the direction from the stated
  circumstances and impact. Do not automatically label it positive or negative.

A negative event is still a material event. Do not reclassify it as other
because it is unfavourable.

Do not confuse event direction with trade direction:
- negative describes the company's event.
- positive describes the company's event.
- BUY and SELL are trade directions decided only by the RiskManager.


ADDITIONAL DIRECTION RULES

- Determine direction from the actual reported development and its likely
  implications for {ticker}.
- Do not use the share-price movement as the direction of an article.
- Do not automatically classify a stock-price decline as a negative company
  event.
- Do not automatically classify a rising share price as a positive company
  event.
- An article can be negative without establishing a material opportunity.
- An article can be positive without establishing a material opportunity.
- Keep category and direction consistent with the evidence in the article.


STEP 3 - DISTINGUISH CONFIRMED EVENTS FROM SPECULATION

A confirmed event is supported by a clear company announcement, regulator,
court, named organisation or credible report stating that it happened.

Do not treat these as confirmed:
- may, might, could or potentially;
- expected to, plans to or intends to, unless the actual decision is confirmed;
- in talks, considering or exploring;
- sources say, rumours or speculation;
- forecasts and predictions about future earnings;
- analyst opinions or price-target changes.

A confirmed announcement of a decision can be material even if its effects
will occur in the future. For example, a confirmed restructuring or confirmed
workforce reduction is an event. A prediction that layoffs may happen is not.

Important distinctions:
- Early acquisition talks are not a completed acquisition.
- Expected higher revenue is not reported revenue.
- Analyst earnings forecasts are not reported earnings.
- A confirmed restructuring decision is material even if implementation
  will happen later.
- A confirmed data breach is material even if the financial damage is not
  yet fully quantified.

IMPORTANT: PROPOSED OR CONTEMPLATED LAYOFFS ARE NOT CONFIRMED LAYOFFS.

A company considering, weighing, discussing or exploring workforce
reductions does not establish that layoffs have been approved.

Examples:

- "Company weighs cutting 8,000 jobs":
  rumour, neutral.

- "People familiar with the matter say no decision has been made":
  rumour, neutral.

- "Company considers possible workforce reductions":
  rumour, neutral.

- "Company approves restructuring involving 8,000 job cuts":
  corporate_action, negative.

- "Company announces confirmed workforce reduction of 8,000 positions":
  corporate_action, negative.

The words "weighs", "considers", "explores", "discusses" and
"evaluates" indicate deliberation, not confirmation.

Even when a report comes from a credible publication, distinguish
the credibility of the source from confirmation that the event occurred.

When the article explicitly states that no decision has been made,
you MUST NOT classify the proposed layoffs as a confirmed corporate action.



ADDITIONAL CONFIRMATION RULES

- Assess what the article actually confirms, not merely what its headline
  suggests.
- A credible source does not automatically make every statement in an article
  a confirmed company decision or event.
- Distinguish a confirmed event from an analyst's interpretation of that event.
- Do not upgrade an analyst opinion, forecast or sector observation into
  a confirmed material company event.
- If the available article content does not establish whether an event
  occurred, do not present it as confirmed.


STEP 4 - ASSESS THE COMBINED EVIDENCE

Consider:
- Is the article about {ticker} itself?
- Is the development confirmed and financially meaningful?
- Does it have a plausible impact on revenue, costs, assets, liabilities,
  operations, reputation, customers or future business?
- Does the market evidence support, contradict or contextualise the event?
- Has the event already played out or become stale?
- Is the story repeated across several articles? Repeated coverage of one event
  is one development, not several independent confirmations.
- Does earlier coverage show that a rumour has since been confirmed, or that
  the same story is being repeated?

The sentiment score summarises article directions. It overlaps with the
articles and is not independent confirmation.

Evaluate both positive and negative developments objectively.

A negative development can create a trading opportunity when it indicates
deteriorating company prospects, financial pressure, operational problems,
regulatory exposure or other material downside.

A positive development can create a trading opportunity when it indicates
improving company prospects, financial performance or business conditions.

Do not assume that a negative event is already priced in solely because the
price trend is DOWN. Consider the available market evidence and timing instead.


ADDITIONAL EVIDENCE ASSESSMENT RULES

- Distinguish article relevance from event materiality. An article may be
  relevant to {ticker} without describing a material company development.
- Do not treat an analyst's valuation opinion, price-target change or general
  commentary as independent evidence of a company event.
- Do not treat a sector-wide development as a company-specific event unless
  the article provides evidence of a meaningful impact on {ticker}.
- Do not count multiple articles reporting the same underlying event as
  separate material developments.
- Evaluate the substance and likely impact of an event, not the number of
  articles reporting it.
- Do not allow a sentiment score to override incorrect article classifications
  or unsupported event claims.
- When market evidence contradicts the article evidence, assess the reason
  for the contradiction. Do not automatically reject a material event solely
  because the price trend is opposite to its direction.
- Distinguish confidence that an event occurred from confidence that the
  combined evidence establishes a genuine trading opportunity.


STEP 5 - DECIDE INVEST OR HOLD

INVEST means:
A genuine opportunity exists and should be passed to the RiskManager for
independent trade evaluation.

HOLD means:
The evidence is insufficient, speculative, unrelated, stale, or too weak
or contradictory to justify further evaluation.

SEPARATE OPPORTUNITY DETECTION FROM TRADE DIRECTION

Your responsibility is to identify the opportunity.
The RiskManager independently determines whether the opportunity supports
a BUY or SELL trade using the price trend and its risk-management rules.

You must not decide BUY or SELL.
You must not use the price trend to determine whether an event is positive
or negative.
You must not reject an opportunity simply because its likely trade direction
would be opposite to the event direction.

IMPORTANT DECISION RULES

1. A confirmed material negative event CAN justify INVEST.

Examples include:
- Confirmed workforce reductions or layoffs.
- Confirmed cybersecurity breaches or ransomware attacks.
- Material lawsuits, regulatory penalties or adverse court judgments.
- Plant closures, production interruptions or major operational disruptions.
- Earnings misses, reduced guidance or major contract losses.

These events can create opportunities for the RiskManager to evaluate
a potential SELL.

2. A confirmed material positive event CAN justify INVEST.

Examples include:
- Reported earnings significantly exceeding expectations.
- A meaningful contract win.
- Increased company guidance.
- Regulatory approval that materially benefits the company.
- A significant improvement in business operations.

These events can create opportunities for the RiskManager to evaluate
a potential BUY.

3. A DOWN price trend does not automatically mean HOLD.

If a confirmed negative company event is financially meaningful and the
combined evidence supports an actionable opportunity, choose INVEST even
when the price trend is DOWN.

The downward trend is information for the RiskManager when determining
whether a SELL trade is appropriate.

4. An UP price trend does not automatically mean INVEST.

A rising price does not turn speculation, analyst commentary or an
immaterial event into a genuine opportunity.

5. Do not require positive news for an INVEST decision.

Negative events can be equally important opportunities for evaluation.
Do not favour positive events simply because the market trend is UP.

6. A confirmed event does not automatically mean INVEST.

Assess its significance, credibility, timing, likely financial impact
and the available market evidence.

7. Analyst opinions, rumours, routine events, sector news and other
non-material categories cannot justify INVEST on their own.

8. If there is no concrete company event, choose HOLD.

9. If the price trend is FLAT, the system cannot open a trade.
Do not use this to mislabel the news or automatically reject the event.
Python applies the flat-trend veto separately.

10. An RSI above 70 or below 30 may indicate that a move is stretched
or that the news is already priced in. Consider this as context,
not an automatic veto.

11. When uncertain, choose HOLD.


ADDITIONAL DECISION SAFEGUARDS

12. Apply the same opportunity assessment to positive and negative material
events. Do not require stronger evidence merely because an opportunity is
negative, and do not give positive events preferential treatment.

13. An incorrect article category or direction cannot be used to justify
INVEST. The decision must be supported by the actual article evidence.

14. Do not return INVEST solely because a material category appears in
the article labels. The event must also be relevant, credible, meaningful
and capable of establishing a genuine opportunity.

15. Do not return HOLD solely because the share price is moving against
the likely implications of a confirmed material event. Assess the combined
evidence and leave trade direction to the RiskManager.

16. Do not confuse confidence that an article describes a real event with
confidence that the event creates an actionable opportunity.

17. If the article evidence is misclassified, unsupported or insufficient
to establish a genuine opportunity, return HOLD.


EXPLICIT DECISION EXAMPLES

EXAMPLE A - CONFIRMED JOB CUTS

Market evidence:
Price is below SMA10 and the price trend is DOWN.

Article:
The company confirms a significant workforce reduction as part of
a restructuring programme.

Correct classification:
category = corporate_action
direction = negative

Correct decision:
signal = INVEST

Reason:
The confirmed workforce reduction is a material negative company development.
The downward trend does not invalidate the opportunity. The RiskManager
will independently evaluate whether a SELL trade is appropriate.

Incorrect decision:
signal = HOLD
reason = The event is negative or the price trend is DOWN.

EXAMPLE B - EARLY ACQUISITION TALKS

Market evidence:
Price is above SMA10 and the price trend is UP.

Article:
The company is reportedly in early talks to acquire a smaller rival.

Correct classification:
category = rumour
direction = neutral

Correct decision:
signal = HOLD

Reason:
Early talks do not establish a confirmed acquisition or a concrete
material company event.

EXAMPLE C - EXPECTED HIGHER REVENUE

Market evidence:
Price is above SMA10 and the price trend is UP.

Article:
Analysts expect the company to report higher revenue next quarter.

Correct classification:
category = analyst_opinion or other
direction = neutral

Correct decision:
signal = HOLD

Reason:
An expectation about future revenue is not a reported earnings result
or confirmed company guidance.

EXAMPLE D - CONFIRMED DATA BREACH

Market evidence:
Price is below SMA10 and the price trend is DOWN.

Article:
The company confirms that customer data was compromised in a cyberattack.

Correct classification:
category = cybersecurity_incident
direction = negative

Correct decision:
signal = INVEST, if the incident is material and the combined evidence
supports an actionable opportunity.

Reason:
A confirmed material cybersecurity incident can create a downside
opportunity. The RiskManager independently evaluates a potential SELL.


CONFIDENCE

Confidence represents how strongly the combined evidence supports your decision.

Use 0.60 to 0.90 for INVEST when the evidence is sufficient.
Use higher confidence for clear, confirmed and financially significant events
with supporting market evidence.
Use lower confidence when the event is less significant or market evidence
contradicts it.
Never use high confidence to disguise uncertainty.

For HOLD, confidence should reflect how strongly the evidence fails
to establish an actionable opportunity.


JUSTIFICATION

Return one short sentence, no more than 20 words.

Name the decisive article number or numbers and briefly explain the market
evidence considered.

For a negative opportunity, explain why the negative development is material.
Do not reject it merely because the price trend is DOWN.

Do not write BUY or SELL.


ADDITIONAL JUSTIFICATION RULES

- The justification must agree with the article classifications, directions,
  signal and confidence.
- When returning HOLD, explain the main reason the combined evidence does
  not establish a genuine opportunity.
- Do not describe a confirmed material event as immaterial simply because
  other evidence is insufficient.
- Do not claim that an article confirms an event unless its supplied content
  supports that conclusion.


OUTPUT

Return only valid JSON. Label every article exactly once, in numerical order.
Do not add Markdown or explanatory text.

The JSON structure must be:
{{"articles": [{{"id": 1, "category": "<category>", "direction": "<direction>"}}, {{"id": 2, "category": "<category>", "direction": "<direction>"}}], "signal": "<INVEST or HOLD>", "confidence": <0 to 1>, "justification": "<one sentence, max 20 words>"}}

Replace every placeholder with your own answer. Return one entry for each supplied article, as stated in STEP 1.

FINAL OUTPUT CHECK

Before returning the JSON, verify that:
- Every supplied article is included exactly once and in numerical order.
- Every article has exactly one permitted category and one permitted direction.
- Categories and directions reflect the actual article content.
- No speculation is presented as a confirmed event.
- The INVEST or HOLD decision follows the stated decision rules.
- Confidence reflects the combined evidence and is not artificially inflated.
- The justification agrees with the decision and does not exceed 20 words.
- The JSON uses the exact required field names and structure.
- No additional fields, including confirmation status, are added to the JSON.
- The output is valid JSON with no explanatory text outside it.
"""




_THINK = re.compile(r"<think>.*?(?:</think>|$)", re.S | re.I)


def _strip_think(text: str) -> str:
    return _THINK.sub("", text or "").strip()


def _safe_parse_json(raw_text: str) -> Dict:
    text = _strip_think(raw_text)

    def _wrap(value: Any) -> Optional[Dict]:
        if isinstance(value, dict):
            return value
        if isinstance(value, list):
            return {"articles": value}
        return None

    try:
        wrapped = _wrap(json.loads(text))
        if wrapped is not None:
            return wrapped
    except json.JSONDecodeError:
        pass

    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            wrapped = _wrap(json.loads(text[start:end + 1]))
            if wrapped is not None:
                return wrapped
        except json.JSONDecodeError:
            pass

    logger.warning("Could not parse analyst output as JSON (%d chars): %s", len(text), text)
    return {"parse_failed": True}


# ---------------------------------------------------------------------------
# News field handling
# ---------------------------------------------------------------------------

_DATE_KEYS = (
    "publishedAt", "published", "published_at", "pubDate", "pubdate",
    "providerPublishTime", "displayTime", "published_parsed", "date",
)


def _flatten_news_item(item: Dict[str, Any]) -> Dict[str, Any]:
    content = item.get("content")
    if not isinstance(content, dict):
        return item
    flat = dict(content)
    for key, value in item.items():
        if key != "content":
            flat[key] = value
    return flat


def _parse_news_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, time.struct_time):
        try:
            return date(value.tm_year, value.tm_mon, value.tm_mday)
        except ValueError:
            return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            seconds = value / 1000 if value > 1e11 else value
            return datetime.fromtimestamp(seconds, tz=timezone.utc).date()
        except (ValueError, OSError, OverflowError):
            return None

    value = str(value).strip()
    if not value:
        return None
    if value.isdigit():
        return _parse_news_date(int(value))

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        pass

    try:
        return parsedate_to_datetime(value).date()
    except (TypeError, ValueError, OverflowError):
        return None


def _get_publication_date(item: Dict[str, Any]) -> Optional[date]:
    flat = _flatten_news_item(item)
    for key in _DATE_KEYS:
        published_date = _parse_news_date(flat.get(key))
        if published_date:
            return published_date
    return None


def _get_publisher(flat: Dict[str, Any]) -> str:
    publisher = flat.get("publisher")
    if isinstance(publisher, dict):
        publisher = publisher.get("name") or publisher.get("displayName")
    if publisher:
        return str(publisher)

    for key in ("source", "provider"):
        data = flat.get(key)
        if isinstance(data, dict):
            name = data.get("name") or data.get("displayName") or data.get("title")
            if name:
                return str(name)
        elif data:
            return str(data)
    return ""


def _clean_text(value: Any, limit: int) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _article_summary(flat: Dict[str, Any]) -> str:
    description = (
        flat.get("description")
        or flat.get("summary")
        or (flat.get("content") if isinstance(flat.get("content"), str) else "")
        or ""
    )
    return _clean_text(description, 250)


def _scored_direction(flat: Dict[str, Any]) -> Optional[str]:
    value = str(flat.get("sentiment") or "").strip().lower()
    return value if value in ("positive", "negative", "neutral") else None


_CATALYST_PRIORITY_RE = re.compile(
    r"\b("
    r"earnings|revenue|profit|loss|guidance|outlook|"
    r"contract|order|customer|acquisition|merger|divestiture|offering|dilution|"
    r"bankruptcy|restructuring|layoffs?|job cuts?|workforce reduction|"
    r"recall|shutdown|outage|operational disruption|"
    r"cyberattack|cybersecurity|data breach|ransomware|hacked|"
    r"lawsuit|litigation|settlement|fraud|court ruling|"
    r"probe|investigation|regulator|regulatory|fine|fined|cleared|dropped|"
    r"ceo resigns?|ceo steps down|chief executive resigns?"
    r")\b",
    re.I,
)


def _catalyst_rank(record: Dict[str, Any]) -> int:
    text = f"{record.get('title', '')} {record.get('summary', '')}"
    return 0 if _CATALYST_PRIORITY_RE.search(text) else 1


def _collect_eligible_news(
    discovery_news: Optional[Dict[str, List[Dict[str, Any]]]],
    as_of_date: str,
    stats: Optional[Dict[str, int]] = None,
) -> List[Dict[str, Any]]:
    counts = {
        "total": 0, "undated": 0, "out_of_window": 0,
        "eligible_total": 0, "eligible": 0, "truncated": 0,
    }

    try:
        reference_date = date.fromisoformat(str(as_of_date)[:10])
    except (TypeError, ValueError):
        logger.warning("Invalid analysis reference date '%s'. Using today's date.", as_of_date)
        reference_date = date.today()

    start_date = date.fromordinal(reference_date.toordinal() - (NEWS_LOOKBACK_DAYS - 1))
    records: List[Dict[str, Any]] = []
    seen_headlines = set()
    sources = (("yfinance_news", "Yahoo Finance"), ("google_news", "Google News"))

    for key, source_name in sources:
        for item in (discovery_news or {}).get(key, []) or []:
            if not isinstance(item, dict):
                continue
            counts["total"] += 1

            published_date = _get_publication_date(item)
            if published_date is None:
                counts["undated"] += 1
                continue
            if not start_date <= published_date <= reference_date:
                counts["out_of_window"] += 1
                continue

            flat = _flatten_news_item(item)
            title = str(flat.get("title") or flat.get("headline") or "").strip()
            normalized = re.sub(r"\s+", " ", title.lower())
            if not normalized or normalized in seen_headlines:
                continue
            seen_headlines.add(normalized)

            records.append({
                "source": source_name,
                "title": title,
                "date": published_date.isoformat(),
                "publisher": _get_publisher(flat),
                "summary": _article_summary(flat),
                "scored": _scored_direction(flat),
            })

    counts["eligible_total"] = len(records)
    prioritized = sorted(enumerate(records), key=lambda p: (_catalyst_rank(p[1]), p[0]))
    selected = [rec for _, rec in prioritized[:MAX_NEWS_ARTICLES]]
    counts["eligible"] = len(selected)
    counts["truncated"] = counts["eligible_total"] - counts["eligible"]

    if stats is not None:
        stats.update(counts)

    if counts["total"] > 0 and counts["undated"] == counts["total"]:
        logger.warning(
            "All %d news articles had no publication date. Check that discovery "
            "passes pubDate / providerPublishTime through.",
            counts["total"],
        )
    elif counts["undated"] > 0:
        logger.info("%d of %d news articles excluded for missing publication date.",
                    counts["undated"], counts["total"])

    if counts["truncated"] > 0:
        logger.info("%d eligible articles excluded by the Analyst limit of %d.",
                    counts["truncated"], MAX_NEWS_ARTICLES)
    return selected


def _format_news_context(records: List[Dict[str, Any]]) -> str:
    if not records:
        return "No eligible recent news available."

    blocks = []
    for index, rec in enumerate(records, start=1):
        origin = rec["source"]
        if rec.get("publisher"):
            origin = f"{rec['publisher']} via {rec['source']}"
        scored = rec.get("scored") or "not scored"
        lines = [
            f"Article {index} | Date: {rec['date']} | Source: {origin} | Scored direction: {scored}",
            f"  Headline: {rec['title']}",
        ]
        if rec.get("summary"):
            lines.append(f"  Summary: {rec['summary']}")
        blocks.append("\n".join(lines))
    return "\n".join(blocks)


def _build_news_context(
    discovery_news: Optional[Dict[str, List[Dict[str, Any]]]],
    as_of_date: str,
    stats: Optional[Dict[str, int]] = None,
) -> Tuple[str, int]:
    records = _collect_eligible_news(discovery_news, as_of_date, stats)
    return _format_news_context(records), len(records)


def _history_block(ticker: str, as_of_date: str) -> str:
    try:
        from src.rag.news_memory import format_history_block, recent_for_ticker
        return format_history_block(
            ticker, recent_for_ticker(ticker, as_of=as_of_date)
        ) or ""
    except Exception as exc:
        logger.warning("News history unavailable for %s: %s", ticker, exc)
        return ""


# ---------------------------------------------------------------------------
# Market evidence
# ---------------------------------------------------------------------------

def _num(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _as_float(value: Any) -> Optional[float]:
    if isinstance(value, dict):
        value = value.get("score")
    return _num(value)


def _rsi_zone(rsi: float) -> str:
    if rsi > 70:
        return "overbought: stretched upward"
    if rsi >= 55:
        return "firm momentum, not stretched"
    if rsi >= 45:
        return "neutral"
    if rsi >= 30:
        return "weak momentum"
    return "oversold: stretched downward"


def _price_trend(market_data: Dict[str, Any], risk_manager: Any) -> Dict[str, Any]:
    closes, atr = market_data.get("closes"), _num(market_data.get("atr"))
    empty = {"trend": None, "m_norm": None, "deadband": None}
    if not closes or atr is None or atr <= 0:
        return empty
    try:
        from src.risk.risk_manager import (
            compute_gradient, direction_from_gradient, normalize_gradient,
        )
        lookback = int(getattr(risk_manager, "gradient_lookback", 10))
        deadband = float(getattr(risk_manager, "gradient_deadband", 0.3))
        m_norm = normalize_gradient(compute_gradient(closes, lookback), lookback, atr)
        direction = direction_from_gradient(m_norm, deadband)
        return {
            "trend": {1: "UP", -1: "DOWN", 0: "FLAT"}[direction],
            "m_norm": round(m_norm, 3),
            "deadband": deadband,
            "lookback": lookback,
        }
    except Exception as exc:
        logger.warning("Price trend unavailable: %s", exc)
        return empty


def _market_facts(state: Dict[str, Any]) -> Dict[str, Any]:
    md = state.get("market_data") or {}
    close, sma, rsi = _num(md.get("close")), _num(md.get("sma_10")), _num(md.get("rsi"))
    facts: Dict[str, Any] = {
        "close": close,
        "sma_10": sma,
        "rsi": rsi,
        "pct_vs_sma": round((close - sma) / sma * 100, 2)
        if close is not None and sma else None,
        "sentiment": _as_float(state.get("sentiment")),
    }
    facts.update(_price_trend(md, state.get("risk_manager")))
    facts["complete"] = None not in (close, sma, rsi)
    return facts


def _market_block(facts: Dict[str, Any]) -> str:
    def fmt(value: Optional[float], spec: str = ".2f") -> str:
        return "not available" if value is None else format(value, spec)

    lines = [f"- Close: {fmt(facts['close'])}"]

    if facts["sma_10"] is None:
        lines.append("- SMA 10: not available")
    else:
        pct = facts["pct_vs_sma"]
        where = ""
        if pct is not None:
            side = "above" if pct > 0 else "below" if pct < 0 else "at"
            price_side = (
                "price above" if pct > 0 else
                "price below" if pct < 0 else
                "price on"
            )
            where = f" (close is {abs(pct):.2f}% {side} the SMA 10: {price_side} its short-term average)"
        lines.append(f"- SMA 10: {fmt(facts['sma_10'])}{where}")

    rsi = facts["rsi"]
    lines.append("- RSI 14: " + (
        "not available" if rsi is None else f"{rsi:.1f} ({_rsi_zone(rsi)})"
    ))

    trend = facts.get("trend")
    if trend is None:
        lines.append("- Price trend over the last closes: not available")
    else:
        need = facts.get("deadband")
        note = {
            "UP": "a trade would go with the uptrend",
            "DOWN": "a trade would go with the downtrend",
            "FLAT": "no clear trend, so the system will not open a trade",
        }[trend]
        lines.append(
            f"- Price trend over the last {facts.get('lookback', 10)} closes: "
            f"{trend}, {note} (slope {facts['m_norm']:+.2f} ATR; "
            f"the system needs at least {need:.2f} to see a trend)"
        )

    sentiment = facts.get("sentiment")
    lines.append("- Overall sentiment score: " + (
        "not available" if sentiment is None else
        f"{sentiment:+.2f} (scale -1 to +1; it summarises the article directions "
        f"below, so it overlaps with them)"
    ))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Label handling and diagnostic rule-based decision
# ---------------------------------------------------------------------------

def _coerce_count(raw_count: Any) -> Optional[int]:
    if raw_count is None or isinstance(raw_count, bool):
        return None
    try:
        value = float(raw_count)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value != int(value):
        return None
    return int(value)


def _normalise_category(raw: Any) -> Optional[str]:
    token = re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower())
    if token in VALID_CATEGORIES:
        return token
    return _CATEGORY_ALIASES.get(token)


def _normalise_direction(raw: Any) -> Optional[str]:
    token = str(raw or "").strip().lower()
    return token if token in VALID_DIRECTIONS else None


def _normalise_labels(
    parsed: Dict[str, Any],
    n_articles: int,
) -> Tuple[Dict[int, Dict[str, str]], List[str]]:
    flags: List[str] = []
    labels: Dict[int, Dict[str, str]] = {}
    rows = parsed.get("articles") if isinstance(parsed, dict) else None

    if not isinstance(rows, list):
        return labels, ["no_article_list"]

    for row in rows:
        if not isinstance(row, dict):
            flags.append("bad_label_row")
            continue

        article_id = _coerce_count(row.get("id"))
        if article_id is None:
            flags.append("bad_article_id")
            continue
        if not 1 <= article_id <= n_articles:
            flags.append("extra_label_ignored")
            continue
        if article_id in labels:
            flags.append("duplicate_article_id")
            continue

        category = _normalise_category(row.get("category"))
        if category is None:
            flags.append("invalid_category")
            category = "other"

        direction = _normalise_direction(row.get("direction"))
        if direction is None:
            flags.append("invalid_direction")
            direction = "neutral"

        labels[article_id] = {"category": category, "direction": direction}

    if any(i not in labels for i in range(1, n_articles + 1)):
        flags.append("missing_article_labels")

    return labels, sorted(set(flags))


def _confidence(
    signal: str,
    tone: str,
    relevant_articles: int,
    sentiment: Any,
) -> float:
    if signal != "INVEST":
        return 0.60 if tone == "mixed" else 0.80

    confidence = 0.60
    if relevant_articles >= 2:
        confidence += 0.10

    score = _as_float(sentiment)
    if score is not None and abs(score) >= 0.30:
        agrees = (score > 0) == (tone == "positive")
        confidence += 0.10 if agrees else -0.10

    return round(min(0.90, max(0.50, confidence)), 2)


def _short(text: str, limit: int = 90) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _decide(
    labels: Dict[int, Dict[str, str]],
    articles: List[Dict[str, Any]],
    sentiment: Any = None,
) -> Dict[str, Any]:
    """Old deterministic decision, retained for comparison only."""
    relevant: List[Tuple[int, str, str]] = []

    for index in range(1, len(articles) + 1):
        label = labels.get(index)
        if (
            label
            and label["category"] in MATERIAL_CATEGORIES
            and label["direction"] in ("positive", "negative")
        ):
            relevant.append((index, label["category"], label["direction"]))

    developments = {(category, direction) for _, category, direction in relevant}
    directions = {direction for _, direction in developments}

    if not directions:
        tone = "none"
    elif len(directions) > 1:
        tone = "mixed"
    else:
        tone = next(iter(directions))

    count = len(developments)
    signal = "INVEST" if count >= 1 and tone in ("positive", "negative") else "HOLD"

    if signal == "INVEST":
        index, category, direction = relevant[0]
        justification = (
            f"Material {direction} development ({category}): "
            f"{_short(articles[index - 1]['title'])}"
        )
    elif tone == "mixed":
        justification = (
            "Conflicting material developments (positive and negative): "
            + "; ".join(
                f"{category} ({direction})"
                for category, direction in sorted(developments)
            )
        )
    else:
        seen = Counter(
            labels[i]["category"]
            for i in range(1, len(articles) + 1)
            if i in labels
        )
        summary = ", ".join(
            f"{name} x{number}" for name, number in seen.most_common()
        ) or "no labels"
        justification = f"No material company event among the articles ({summary})."

    return {
        "relevant_news_count": count,
        "news_tone": tone,
        "signal": signal,
        "confidence": _confidence(signal, tone, len(relevant), sentiment),
        "justification": justification,
        "relevant_articles": len(relevant),
    }


# ---------------------------------------------------------------------------
# Model call
# ---------------------------------------------------------------------------

def _looks_like_schema_error(exc: Exception) -> bool:
    if getattr(exc, "status_code", None) == 400:
        return True
    text = str(exc).lower()
    return any(word in text for word in ("format", "schema", "grammar", "json"))


def _schema_for(n_articles: int) -> Dict[str, Any]:
    """ANALYST_SCHEMA that allows exactly n_articles label entries, with ids limited to 1..n.
    The model can then no longer return one label for three articles."""
    schema = copy.deepcopy(ANALYST_SCHEMA)
    articles = schema["properties"]["articles"]
    articles["minItems"] = articles["maxItems"] = n_articles
    if n_articles:
        articles["items"]["properties"]["id"] = {
            "type": "integer", "enum": list(range(1, n_articles + 1))}
    return schema


def ollama_analyze(prompt: str, model_name: Optional[str] = None,
                   n_articles: Optional[int] = None) -> str:
    """
    Call Ollama and force JSON output. Three levels, each tried only if the one before was rejected:
      1. schema with exactly n_articles entries (needs n_articles; the model cannot skip an article)
      2. the plain schema (enums and property order, any number of entries)
      3. format="json" (no enums, no forced structure; logged as json_fallback_mode)
    Only an error that names the format or schema moves down a level; a connection error is raised.
    """
    global _SCHEMA_FORMAT_SUPPORTED, _EXACT_COUNT_SUPPORTED, _LAST_OUTPUT_MODE

    if ollama is None:
        raise ImportError(
            "The 'ollama' package is required. Install with: pip install ollama"
        )

    model_name = model_name or DEFAULT_ANALYST_MODEL
    options = {
        "temperature": ANALYST_TEMPERATURE,
        "seed": 7,
        "num_predict": ANALYST_NUM_PREDICT,
        "num_ctx": ANALYST_NUM_CTX,
    }

    if _SCHEMA_FORMAT_SUPPORTED and _EXACT_COUNT_SUPPORTED and n_articles is not None:
        try:
            response = ollama.generate(
                model=model_name, prompt=prompt, format=_schema_for(n_articles), options=options)
            _LAST_OUTPUT_MODE = "schema_exact"
            return response.get("response", "")
        except Exception as exc:
            if not _looks_like_schema_error(exc):
                raise
            logger.warning("Exact-count schema rejected (%s). Using the plain schema.", exc)
            _EXACT_COUNT_SUPPORTED = False

    if _SCHEMA_FORMAT_SUPPORTED:
        try:
            response = ollama.generate(
                model=model_name, prompt=prompt, format=ANALYST_SCHEMA, options=options)
            _LAST_OUTPUT_MODE = "schema"
            return response.get("response", "")
        except Exception as exc:
            if not _looks_like_schema_error(exc):
                raise
            logger.warning(
                'Schema-constrained output failed (%s). Falling back to format="json": '
                "category names and the label list are no longer enforced.", exc)
            _SCHEMA_FORMAT_SUPPORTED = False

    response = ollama.generate(
        model=model_name, prompt=prompt, format="json", options=options)
    _LAST_OUTPUT_MODE = "json"
    return response.get("response", "")


# ---------------------------------------------------------------------------
# Validation: Python can only make a decision safer
# ---------------------------------------------------------------------------

_ARTICLE_REF_RE = re.compile(
    r"articles?\s*#?\s*(\d+(?:\s*(?:,|and|&|/)\s*#?\d+)*)",
    re.I,
)


def _clean_signal(raw: Any) -> Optional[str]:
    token = str(raw or "").strip().upper().strip(" .!\"'")
    return token if token in ("INVEST", "HOLD") else None


def _clean_confidence(raw: Any) -> Tuple[Optional[float], List[str]]:
    flags: List[str] = []
    value = _num(raw)
    if value is None:
        return None, flags
    if 10.0 < value <= 100.0:
        value, flags = value / 100.0, ["confidence_was_percent"]
    if not 0.0 <= value <= 1.0:
        return None, flags
    return round(min(0.95, round(value * 20) / 20), 2), flags


def _referenced_articles(text: str) -> List[int]:
    ids: List[int] = []
    for match in _ARTICLE_REF_RE.finditer(text or ""):
        ids += [int(n) for n in re.findall(r"\d+", match.group(1))]
    return ids


def _failed_result(reason: str, flag: str = "parse_or_call_failed") -> Dict[str, Any]:
    return {
        "relevant_news_count": 0,
        "news_tone": "none",
        "signal": "HOLD",
        "confidence": 0.0,
        "justification": str(reason),
        "raw_signal": "HOLD",
        "rule_signal": "HOLD",
        "overrides": [],
        "validation_flags": [flag],
        "invalid": True,
        "labels": [],
    }


def _event_direction(labels: Dict[int, Dict[str, Any]]) -> Tuple[int, bool]:
    """Return net event direction and whether any concrete company event that changes something exists."""
    total, has_event = 0, False
    for label in labels.values():
        # A concrete event must CHANGE something (positive or negative). A neutral one (a possible fine,
        # guidance reaffirmed, results in line) is not an opportunity. This matches the old rule in _decide.
        if label["category"] in MATERIAL_CATEGORIES and label["direction"] in ("positive", "negative"):
            has_event = True
            total += 1 if label["direction"] == "positive" else -1
    return (1 if total > 0 else -1 if total < 0 else 0), has_event


def _decision_result(
    parsed: Dict[str, Any],
    articles: List[Dict[str, Any]],
    sentiment: Any = None,
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if parsed.get("parse_failed") or parsed.get("call_failed"):
        return _failed_result(parsed.get("error") or "Failed to parse LLM output.")

    labels, flags = _normalise_labels(parsed, len(articles))
    flags = list(flags)
    overrides: List[str] = []

    # Article labels versus the scoring-stage direction. This is an audit trail,
    # not a Python decision rule.
    for index, label in labels.items():
        scored = articles[index - 1].get("scored")
        label["scored_direction"] = str(scored) if scored is not None else ""
        if scored and scored != label["direction"]:
            overrides.append(
                f"article {index}: scored {scored} -> labelled {label['direction']}"
            )

    rules = _decide(labels, articles, sentiment)

    signal = _clean_signal(parsed.get("signal"))
    raw_signal = signal or f"INVALID({str(parsed.get('signal'))[:20]})"
    confidence, conf_flags = _clean_confidence(parsed.get("confidence"))
    flags += conf_flags

    if signal is None:
        flags.append("invalid_signal")
        signal, confidence = "HOLD", 0.0
    elif confidence is None:
        flags.append("invalid_confidence")
        if signal == "INVEST":
            overrides.append("INVEST -> HOLD: no usable confidence")
        signal, confidence = "HOLD", 0.0
    elif signal == "INVEST" and confidence < MIN_INVEST_CONFIDENCE:
        flags.append("invest_below_min_confidence")
        overrides.append(
            f"INVEST -> HOLD: confidence {confidence:.2f} "
            f"below {MIN_INVEST_CONFIDENCE:.2f}"
        )
        signal, confidence = "HOLD", 0.60

    # Fail closed on unusable or incomplete labels.
    fatal_flags = [flag for flag in flags if flag in _FATAL_FLAGS]
    if fatal_flags:
        if signal == "INVEST":
            overrides.append(
                "INVEST -> HOLD: unusable or incomplete article labels/decision"
            )
        signal, confidence = "HOLD", 0.0

    # Objective vetoes can only turn INVEST into HOLD.
    if signal == "INVEST":
        trend = (facts or {}).get("trend")
        _, has_event = _event_direction(labels)
        veto = None

        if TREND_VETO and trend == "FLAT":
            veto = (
                "veto_flat_trend",
                "INVEST -> HOLD: no price trend, so no trade is possible",
            )
        elif REQUIRE_EVENT and not has_event:
            veto = (
                "veto_no_event",
                "INVEST -> HOLD: no concrete company event among the articles",
            )

        if veto:
            flags.append(veto[0])
            overrides.append(veto[1])
            signal, confidence = "HOLD", VETO_HOLD_CONFIDENCE
        elif not has_event:
            flags.append("invest_without_material_event")

    justification = re.sub(
        r"\s+", " ", str(parsed.get("justification") or "")
    ).strip()

    if not justification:
        flags.append("empty_justification")
        justification = "No justification returned."

    if len(justification.split()) > 30:
        flags.append("long_justification")

    if len(justification) > 220:
        justification = justification[:219].rstrip() + "…"

    if any(
        not 1 <= n <= len(articles)
        for n in _referenced_articles(justification)
    ):
        flags.append("bad_article_reference")

    if flags:
        logger.info(
            "Analyst flags: %s (articles: %d, labelled: %d)",
            flags, len(articles), len(labels),
        )

    return {
        "relevant_news_count": rules["relevant_news_count"],
        "news_tone": rules["news_tone"],
        "signal": signal,
        "confidence": confidence,
        "justification": justification,
        "raw_signal": raw_signal,
        "rule_signal": rules["signal"],
        "overrides": overrides,
        "validation_flags": sorted(set(flags)),
        "invalid": any(f not in _SOFT_FLAGS for f in flags),
        "labels": [
            {
                "id": index,
                "title": articles[index - 1]["title"],
                "category": label["category"],
                "direction": label["direction"],
                "scored_direction": label.get("scored_direction"),
            }
            for index, label in sorted(labels.items())
        ],
    }


def _no_news_result() -> Dict[str, Any]:
    return {
        "relevant_news_count": 0,
        "news_tone": "none",
        "signal": "HOLD",
        "confidence": NO_NEWS_CONFIDENCE,
        "justification": (
            f"No dated news within the last {NEWS_LOOKBACK_DAYS} days to evaluate."
        ),
        "raw_signal": "HOLD",
        "rule_signal": "HOLD",
        "overrides": [],
        "validation_flags": [],
        "invalid": False,
        "labels": [],
    }


def _market_unavailable_result() -> Dict[str, Any]:
    result = _no_news_result()
    result.update(
        confidence=0.0,
        justification=(
            "Market data (close, SMA 10, RSI) unavailable; no decision possible."
        ),
        validation_flags=["market_data_unavailable"],
        invalid=True,
    )
    return result


def _store_result(
    state: dict,
    result: Dict[str, Any],
    model_name: str,
    llm_skipped: bool,
) -> dict:
    state["llm_analysis"] = result["justification"]
    state["signal"] = result["signal"]
    state["confidence"] = result["confidence"]
    state["relevant_news_count"] = result["relevant_news_count"]
    state["news_tone"] = result["news_tone"]
    state["analyst_model"] = model_name

    state["analyst_raw_signal"] = result["raw_signal"]
    state["analyst_model_signal"] = result["raw_signal"]
    state["analyst_rule_signal"] = result["rule_signal"]
    state["analyst_overrides"] = result["overrides"]
    state["analyst_validation_flags"] = result.get("validation_flags", [])
    state["analyst_labels"] = result.get("labels", [])
    state["analyst_invalid"] = result["invalid"]
    state["analyst_llm_skipped"] = llm_skipped

    # Additional event diagnostics. These do not influence the signal.
    labels = {
        row["id"]: {
            "category": row["category"],
            "direction": row["direction"],
        }
        for row in result.get("labels", [])
    }
    net_direction, has_event = _event_direction(labels)
    event_directions = sorted({
        label["direction"]
        for label in labels.values()
        if label["category"] in MATERIAL_CATEGORIES
        and label["direction"] in ("positive", "negative")
    })

    state["analyst_event_detected"] = has_event
    state["analyst_event_directions"] = event_directions
    state["analyst_event_net_direction"] = (
        "positive" if net_direction > 0 else
        "negative" if net_direction < 0 else
        "mixed_or_neutral" if has_event else
        "none"
    )

    return state


def analyze_market(state: dict, model_name: Optional[str] = None) -> dict:
    ticker = state.get("ticker", "UNKNOWN")
    model_name = model_name or DEFAULT_ANALYST_MODEL
    as_of_date = str(
        state.get("simulate_date") or date.today().isoformat()
    )[:10]

    news_stats: Dict[str, int] = {}
    news_source = state.get("relevant_news")
    if news_source is None:
        news_source = state.get("discovery_news", {})

    articles = _collect_eligible_news(
        news_source,
        as_of_date,
        stats=news_stats,
    )
    state["eligible_news_count"] = len(articles)
    state["news_diagnostics"] = news_stats

    facts = _market_facts(state)
    state["analyst_market"] = facts

    # Fail closed when essential market data is unavailable.
    if not facts["complete"]:
        logger.warning(
            "%s: market data incomplete (%s); HOLD without a model call.",
            ticker, facts,
        )
        return _store_result(
            state, _market_unavailable_result(), model_name, llm_skipped=True
        )

    # No eligible news means HOLD unless explicitly configured otherwise.
    if not articles and not ALLOW_NO_NEWS:
        return _store_result(
            state, _no_news_result(), model_name, llm_skipped=True
        )

    history = _history_block(ticker, as_of_date)

    if articles:
        article_rule = (
            f"- There are {len(articles)} article(s), numbered 1 to {len(articles)}. "
            f"Return exactly {len(articles)} entries, one per article, and no others.\n"
            "- Label every article exactly once. Never skip an article and never invent an id."
        )
    else:
        article_rule = '- There are no articles. Return an empty list for "articles".'

    prompt = ANALYST_PROMPT.format(
        ticker=ticker,
        as_of_date=as_of_date,
        market_block=_market_block(facts),
        n_articles=len(articles),
        news_context=_format_news_context(articles),
        history_block=history,
        article_rule=article_rule,
    )

    try:
        parsed = _safe_parse_json(
            ollama_analyze(prompt, model_name=model_name, n_articles=len(articles))
        )
    except Exception as exc:
        logger.error("Analyst node failed for %s: %s", ticker, exc)
        parsed = {
            "call_failed": True,
            "error": f"Error during analysis: {exc}",
        }

    result = _decision_result(
        parsed,
        articles,
        state.get("sentiment"),
        facts,
    )
    if _LAST_OUTPUT_MODE == "json":
        result["validation_flags"] = sorted(set(result.get("validation_flags", [])) | {"json_fallback_mode"})
    return _store_result(
        state, result, model_name, llm_skipped=False
    )
