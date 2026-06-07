import logging
import time
import requests

from ...models import ScoreResult

logger = logging.getLogger(__name__)

SCORED_CATEGORIES = {
    "harassment",
    "harassment/threatening",
    "hate",
    "hate/threatening",
    "illicit",
    "illicit/violent",
    "sexual",
    "sexual/minors",
    "violence/graphic",
}

_CATEGORY_LABELS = {
    "harassment": "Harassment",
    "harassment/threatening": "Threatening harassment",
    "hate": "Hate speech",
    "hate/threatening": "Hateful threats",
    "illicit": "Illicit content",
    "illicit/violent": "Violent illicit content",
    "sexual": "Sexual content",
    "sexual/minors": "Sexual content involving minors",
    "violence/graphic": "Graphic violence",
}


class OmniScorer:
    def __init__(self, config: dict):
        self._api_key = config.get("api_key")
        self._toxicity_threshold = config.get("toxicity_threshold", 0.5)
        self._model = config.get("model", "omni-moderation-latest")

    def score_message(self, message: str, url: str = "") -> ScoreResult | None:
        if not message.strip():
            return None

        if self._api_key is None:
            raise ValueError("OpenAI API key not configured")

        logger.debug(f"Scoring via Omni API: url={url} text={message[:60]!r}")

        max_retries = 5
        delay = 5
        for attempt in range(max_retries + 1):
            try:
                resp = requests.post(
                    "https://api.openai.com/v1/moderations",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json={"model": self._model, "input": message},
                    timeout=30,
                )
            except requests.RequestException as e:
                logger.error(f"Omni API request failed: {e}")
                return None

            if resp.status_code in (401, 403):
                raise ValueError("Invalid OpenAI API key")

            if resp.status_code == 429:
                if attempt >= max_retries:
                    logger.error(f"Omni API rate limited after {max_retries} retries for url={url}")
                    return None
                retry_after = resp.headers.get("Retry-After")
                wait = float(retry_after) if retry_after else delay * (2 ** attempt)
                logger.warning(f"Omni API rate limited, retrying in {wait:.0f}s (attempt {attempt + 1}/{max_retries})")
                time.sleep(wait)
                continue

            if not resp.ok:
                logger.error(f"Omni API returned {resp.status_code} for url={url}")
                logger.error(f"Response content: {resp.text}")
                return None

            break

        data = resp.json()
        results = data.get("results", [])
        if not results:
            logger.error(f"Omni API returned empty results for url={url}")
            return None

        all_scores = results[0].get("category_scores", {})
        scores = {k: v for k, v in all_scores.items() if k in SCORED_CATEGORIES}
        if not scores:
            logger.error(f"Omni API response missing expected category scores for url={url}")
            return None

        toxicity_score = max(scores.values())
        toxic = toxicity_score >= self._toxicity_threshold

        violated_rule = None
        if toxic:
            top_category = max(scores, key=scores.__getitem__)
            violated_rule = _CATEGORY_LABELS.get(top_category, top_category)

        logger.debug(f"Score result: score={toxicity_score:.4f} toxic={toxic} url={url}")

        return ScoreResult(
            toxic=toxic,
            message=message,
            url=url,
            toxicity_score=toxicity_score,
            violated_rule=violated_rule,
        )
