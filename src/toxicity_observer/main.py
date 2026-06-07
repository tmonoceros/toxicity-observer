import json
import logging
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), format="%(levelname)s: %(message)s")

from .steam_scraper import SteamScraper
from .scorers.perspective import PerspectiveScorer
from .scorers.omni import OmniScorer
from .discord_markdown_reporter import DiscordReporter
from .models import ToxicPost

CONFIG_PATH = os.environ.get("TOXICITY_OBSERVER_CONFIG_PATH")

if not CONFIG_PATH or not os.path.exists(CONFIG_PATH):
    logging.error(f"No config file found at {CONFIG_PATH}")
    raise SystemExit(1)

def _build_scorer(config: dict):
    if "perspective_scorer_config" in config:
        logging.info("Using PerspectiveScorer")
        return PerspectiveScorer(config["perspective_scorer_config"])
    if "omni_scorer_config" in config:
        logging.info("Using OmniScorer")
        return OmniScorer(config["omni_scorer_config"])
    logging.error("No scorer configured")
    raise SystemExit(3)

DB_PATH = Path("cache/db.json")


def _resolve_cutoff(steam_cfg: dict, run_start: datetime) -> datetime:
    if "cutoff_hours" in steam_cfg:
        hours = steam_cfg["cutoff_hours"]
        cutoff = run_start - timedelta(hours=hours)
        logging.info(f"Looking back to {cutoff.isoformat()} (source: cutoff_hours config ({hours}h))")
        return cutoff
    if DB_PATH.exists():
        db = json.loads(DB_PATH.read_text())
        cutoff = datetime.fromisoformat(db["last_run_utc"])
        logging.info(f"Looking back to {cutoff.isoformat()} (source: last run timestamp from db.json)")
        return cutoff
    cutoff = run_start - timedelta(hours=24)
    logging.info(f"Looking back to {cutoff.isoformat()} (source: default 24h, no db.json found)")
    return cutoff


def main():
    with open(CONFIG_PATH) as f:
        config = json.load(f)

    run_start = datetime.now(timezone.utc)
    steam_cfg = config["steam_scraper_config"]
    cutoff = _resolve_cutoff(steam_cfg, run_start)

    scraper = SteamScraper(steam_cfg)
    scorer = _build_scorer(config)
    reporter = DiscordReporter(config["discord_reporter_config"])

    apps = steam_cfg.get("steam_apps", [])

    if (len(apps) == 0):
        logging.error("No steam apps configured in config file")
        raise SystemExit(2)

    results: dict[str, list[ToxicPost]] = {}

    for app in apps:
        app_id = app["appId"]
        app_name = app["name"]
        logging.info(f"Processing {app_name} (appId={app_id})")

        posts = scraper.scrape_app(app_id, cutoff)
        logging.info(f"[{app_name}] Retrieved {len(posts)} comments.")

        toxic_posts = []
        for post in posts:
            result = scorer.score_message(post.content, url=post.url)
            if result and result.toxic:
                toxic_posts.append(ToxicPost(
                    author_name=post.author_name,
                    timestamp=post.timestamp,
                    url=result.url,
                    message=result.message,
                    toxicity_score=result.toxicity_score,
                    violated_rule=result.violated_rule,
                ))

        logging.info(f"[{app_name}] Ignored {len(posts) - len(toxic_posts)} non-toxic posts, found {len(toxic_posts)} toxic posts.")
        results[app_name] = toxic_posts

    reporter.report(results)

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    DB_PATH.write_text(json.dumps({"last_run_utc": run_start.isoformat()}))
    logging.info(f"Saved last run timestamp to {DB_PATH}: {run_start.isoformat()}")

if __name__ == "__main__":
    main()