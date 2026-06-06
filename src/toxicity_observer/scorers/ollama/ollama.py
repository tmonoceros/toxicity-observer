import json
import logging
import re
from pathlib import Path

import requests

from ...models import ScoreResult

logger = logging.getLogger(__name__)

PROMPT_TEMPLATE = """\
You are a content moderation assistant. Evaluate the following user comment against the content rules provided and return a JSON object.

Content rules:
{rules}

Comment to evaluate:
\"\"\"
{message}
\"\"\"

Respond with ONLY a valid JSON object in this exact format, with no other text before or after it:
{{"violated_rule": <the rule section heading only (e.g. "1. Hate Speech & Bigotry"), or null if none>,"explanation": <one-sentence explanation of why the content was flagged, or null if not flagged>,"score": <float between 0.0 and 1.0>}}

"violated_rule" must be a rule section heading that appears verbatim in the content rules (e.g. "1. Hate Speech & Bigotry" or "2. Harassment, Threats & Personal Attacks"). Do not include the full rule text, examples, or any additional formatting.

A score of 1.0 means clearly violating; 0.0 means clearly acceptable.\
"""

class OllamaScorer:
    def __init__(self, config: dict):
        self._endpoint = config["endpoint"].rstrip("/") + "/api/generate"
        self._model = config["model"]
        self._rules = self._load_rules(config)
        self._toxicity_threshold = config.get("toxicity_threshold", 0.5)
        self._timeout = config.get("timeout", 60)
        self._cold_start_timeout = config.get("cold_start_timeout", 300)
        self._warmed_up = False
        self._max_errs = 10
        self._err_count = 0

    def _load_rules(self, config: dict) -> str:
        if "rules_file" in config:
            path = Path(config["rules_file"])
            if not path.exists():
                raise FileNotFoundError(f"Ollama rules_file not found: {path}")
            return path.read_text(encoding="utf-8").strip()
        if "rules" in config:
            return config["rules"]
        raise ValueError("OllamaScorer config must include 'rules' or 'rules_file'")

    def score_message(self, message: str, url: str = "") -> ScoreResult | None:
        prompt = PROMPT_TEMPLATE.format(rules=self._rules, message=message)
        payload = {
            "model": self._model,
            "prompt": prompt,
            "stream": False,
            "options": {"num_predict": 200},
        }
        timeout = self._timeout if self._warmed_up else self._cold_start_timeout
        try:
            response = requests.post(self._endpoint, json=payload, timeout=timeout)
            response.raise_for_status()
        except requests.RequestException as e:
            if not self._warmed_up:
                raise RuntimeError(f"Ollama cold start failed (timeout={timeout}s): {e}") from e
            logger.exception(f"Ollama request failed for url={url}")
            self._increment_error_count()
            return None

        self._warmed_up = True
        raw_response = response.json().get("response", "")
        logger.debug(f"Ollama raw response for url={url} message={message[:60]!r} response={raw_response[:200]!r}")
        return self._parse_response(raw_response, message, url)

    def _parse_response(self, raw: str, message: str, url: str) -> ScoreResult | None:
        text = raw.strip()
        parsed = self._try_parse_json(text)

        if parsed is None:
            match = re.search(r'\{[^{}]*\}', text, re.DOTALL)
            if match:
                parsed = self._try_parse_json(match.group(0))

        if parsed is None:
            logger.error(f"OllamaScorer: could not parse JSON from LLM response url={url} raw={raw[:200]!r}")
            self._increment_error_count()
            return None

        score = parsed.get("score")
        if not isinstance(score, (int, float)):
            logger.error(f"OllamaScorer: 'score' field missing or non-numeric url={url}")
            self._increment_error_count()
            return None

        score = max(0.0, min(1.0, float(score)))

        violated_rule = parsed.get("violated_rule")
        if isinstance(violated_rule, str):
            if violated_rule not in self._rules:
                logger.error(f"OllamaScorer: violated_rule not found verbatim in rules, discarding url={url} rule={violated_rule!r}")
                self._increment_error_count()
                violated_rule = None
        else:
            violated_rule = None

        return ScoreResult(
            toxic=score >= self._toxicity_threshold,
            message=message,
            url=url,
            toxicity_score=score,
            violated_rule=violated_rule,
        )

    def _try_parse_json(self, text: str) -> dict | None:
        try:
            result = json.loads(text)
            return result if isinstance(result, dict) else None
        except json.JSONDecodeError:
            return None
        
    def _increment_error_count(self):
        self._err_count += 1
        if self._err_count >= self._max_errs:
            logger.error(f"OllamaScorer: reached maximum error count ({self._max_errs})")
            raise RuntimeError("OllamaScorer has encountered too many errors, aborting.")
