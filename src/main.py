import asyncio
import csv
import hashlib
import json
import logging
import os
import re
from collections import defaultdict

from tabulate import tabulate

from src.calculator.score_engine import get_vfm_score
from src.database.db_manager import DBManager
from src.models.mac_spec import MacBookSpec, device_class
from src.notifier import send_alert, send_heartbeat
from src.parser.condition_flags import defects_for, find_defects
from src.parser.text_extractor import has_multiple_prices
from src.parser.llm_parser import (
    GeminiDailyQuotaExhausted,
    extract_specs_from_text,
    infer_correct_year,
    parse_deal_llm,
)
from src.scrapers.carousell import CarousellScraper
from src.scrapers.ptt import PTTScraper
from src.scrapers.shopee import ShopeeScraper
from src.utils.chip_extract import (
    APPLE_SILICON_FIRST_YEAR,
    INVALID_CHIPS,
    force_extract_chip,
    is_intel_era_title,
)
from src.utils.logging_setup import configure_logging

DEFAULT_ALERT_VFM_THRESHOLD = 500.0

# A listing is retired only after this many days without being seen again. Both
# scrapers read a rolling window, not full inventory, so "missing from this run"
# is not evidence a listing is gone — see DBManager.sweep_stale.
STALE_DAYS = int(os.getenv("STALE_DAYS", "14"))

# Upper bound on listings revisited per source per run, longest unseen first.
# Carousell at its default delay spends about half a second per listing.
RECHECK_MAX_PER_SOURCE = int(os.getenv("RECHECK_MAX_PER_SOURCE", "200"))

configure_logging()
logger = logging.getLogger(__name__)


# The parse step re-reads stored text, so its cost scales with the size of the
# database rather than with how many new listings turned up. Left uncapped it
# grows into the Gemini free tier's 500-a-day ceiling on its own: at the
# observed rate roughly 770 rows would have been enough.
MAX_REPAIR_CALLS = int(os.getenv("MAX_REPAIR_CALLS_PER_RUN", "50"))


def _to_number(value) -> float:
    """What pd.to_numeric(errors="coerce").fillna(0) did, for one value.

    Rows come out of get_all_parsed_deals() as plain dicts loaded from JSON, so
    a missing or unparseable field is None or a string — never NaN. pandas was
    manufacturing the NaN itself and then being asked to check for it.
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _parse_input_hash(title: str, body: str) -> str:
    """Fingerprint of the text a parse attempt would read."""
    payload = f"{title or ''}\x00{body or ''}".encode()
    return hashlib.sha256(payload).hexdigest()[:16]


def _read_alert_threshold(klass: str = "laptop") -> float | None:
    """The alert threshold for one device class, or None to never alert it.

    Laptop and desktop scores are not comparable: a box with no screen and no
    battery is cheaper per benchmark point, so a current Mac mini at its retail
    price already clears the laptop threshold (M4, 16 GB, NT$19,900 scores
    about 740 against a default of 500). Desktops therefore read their own
    variable, and until someone sets it — after seeing where their p75 lands —
    they do not alert at all. Better silent than crying bargain every night.
    """
    # Literal names, so scripts/check_docs.py can see them read.
    if klass == "laptop":
        name, default = "ALERT_VFM_THRESHOLD", DEFAULT_ALERT_VFM_THRESHOLD
        raw = os.getenv("ALERT_VFM_THRESHOLD")
    else:
        name, default = "ALERT_VFM_THRESHOLD_DESKTOP", None
        raw = os.getenv("ALERT_VFM_THRESHOLD_DESKTOP")
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number; using default %s", name, raw, default)
        return default


def _is_intel_era_row(chip, release_year, title: str) -> bool:
    """Whether a parsed row claims an Apple chip it cannot have.

    The chip can arrive from the LLM, which does not know about the Intel
    collision. Two signals overrule it:

    - A parsed year before 2020. Apple Silicon starts there, and the year is
      the more trustworthy of the two because it is read from the whole
      listing rather than matched from four characters of the title.
    - An Intel-era signal in the title itself. The year cannot carry the veto
      alone: infer_correct_year() rewrites a desktop's year from its chip
      (Mac mini + M1 -> 2020), so "mac mini m1 2012 2014/i7/..." came back as
      a 2020 M1 and sailed past the year check. force_extract_chip() refuses
      that title outright, but it is only consulted when the LLM found no
      chip -- and here the LLM found one, in the same title.
    """
    if not chip:
        return False
    if is_intel_era_title(title):
        return True
    try:
        return bool(release_year) and int(release_year) < APPLE_SILICON_FIRST_YEAR
    except (TypeError, ValueError):
        return False


def run_valuation_pipeline(source: str = "all", dry_run: bool = False, skip_scrape: bool = False):
    db = DBManager()

    raw_listings = []
    urls_seen_by_source: dict[str, set[str]] = defaultdict(set)
    sources_attempted: set[str] = set()
    upsert_counts: dict[str, int] = defaultdict(int)
    # source -> error string. A source in here failed outright; its 0 count means
    # "broken", not "nothing new today".
    source_errors: dict[str, str] = {}
    # source -> outcome -> count, from Step 1b.
    revisit_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    if skip_scrape:
        print("=== Step 1: Skipped (--skip-scrape) — reusing existing DB data ===")
    else:
        print(f"=== Step 1: Fetching from scrapers (source={source}) ===")
        all_scrapers = {
            "ptt": PTTScraper(),
            "shopee": ShopeeScraper(),
            "carousell": CarousellScraper(),
        }
        # Name each source by its key. The previous isinstance check assumed
        # exactly two scrapers and would have labelled any third one "ptt",
        # mixing its listings into PTT's counts and sweep.
        if source == "all":
            selected = all_scrapers
        else:
            # Comma-separated so CI can ask for the sources a runner can serve
            # ("ptt,carousell") without running the whole pipeline once per source.
            wanted = [s.strip() for s in source.split(",") if s.strip()]
            unknown = [s for s in wanted if s not in all_scrapers]
            if unknown:
                raise SystemExit(
                    f"unknown source(s): {', '.join(unknown)}. "
                    f"Choose from: {', '.join(all_scrapers)}, all"
                )
            selected = {s: all_scrapers[s] for s in wanted}
        for src_name, scraper in selected.items():
            sources_attempted.add(src_name)
            try:
                listings = asyncio.run(scraper.fetch_listings())
                raw_listings.extend(listings)
                for lst in listings:
                    if lst and lst.url:
                        urls_seen_by_source[src_name].add(lst.url)
            except Exception as e:
                logger.error("Scraper %s failed: %s", type(scraper).__name__, e)
                source_errors[src_name] = f"{type(e).__name__}: {e}"

        for listing in raw_listings:
            src = listing.source or "ptt"
            existing = db.get_cached_deal(listing.url)
            if not existing:
                db.save_deal(listing.url, listing.title, listing.body_content,
                             status=listing.status, source=listing.source)
                upsert_counts[src] += 1
            elif listing.status == "sold" and existing.get("status") != "sold":
                db.save_deal(listing.url, listing.title, listing.body_content,
                             status="sold", source=listing.source)
                upsert_counts[src] += 1
            else:
                # Seen again. This branch used to do nothing, so last_seen was
                # never refreshed after the first sighting and every listing,
                # live or not, aged out on day STALE_DAYS. Sold stays sold.
                db.record_revisit(listing.url,
                                  "sold" if existing.get("status") == "sold" else listing.status)

        # Step 1b: Revisit what the window no longer shows. Each scraper reads
        # only its newest listings, so without this a deleted listing stays on
        # the dashboard as available until the age-based sweep in Step 6.
        if not dry_run:
            for src_name, scraper in selected.items():
                if src_name in source_errors or not scraper.REVISITS:
                    continue
                urls = [u for u in db.available_urls(src_name)
                        if u not in urls_seen_by_source[src_name]][:RECHECK_MAX_PER_SOURCE]
                if not urls:
                    continue
                outcomes = asyncio.run(scraper.revisit(urls))
                tally = revisit_counts[src_name]
                for url, outcome in outcomes.items():
                    if outcome is None:
                        tally["unknown"] += 1
                    elif db.record_revisit(url, outcome):
                        tally[outcome] += 1
                logger.info("Revisit source='%s': checked=%d %s", src_name, len(urls), dict(tally))

    if dry_run:
        print(f"\n=== DRY-RUN: {len(raw_listings)} listings survived scraper filters ===")
        for lst in raw_listings:
            m = re.search(r'售價為 (\d+) 元', lst.body_content or "")
            price_str = m.group(1) if m else "N/A"
            print(f"  [{lst.source}] {lst.title[:60]}  @  {price_str} TWD")
        return

    print("\n=== Step 2: Database Repair & Hard Extraction ===")
    # Only the sources this run actually scraped. A source that was not fetched
    # cannot have gained a row, and rewriting its rows here made a Shopee-only
    # local run touch PTT and Carousell data that CI is responsible for.
    # --skip-scrape is the exception: it exists to re-parse what is already
    # stored, so scoping it to the sources of a scrape that did not happen would
    # leave it with nothing to do.
    all_items = db.get_all_deals()
    if not skip_scrape:
        all_items = [d for d in all_items if d.get("source") in sources_attempted]

    budget = MAX_REPAIR_CALLS
    skipped_unchanged = 0
    quota_exhausted = None

    for i, item in enumerate(all_items):
        url, title, body = item["url"], item["title"], item["body_content"]
        p_json = json.loads(item["parsed_json"]) if item["parsed_json"] else None

        needs_fix = (
            not p_json
            or not p_json.get("chip")
            or p_json.get("chip") == "None"
            # `location == "未知"` used to appear here. It cannot: the tail of
            # this loop *sets* location to "未知" when it is missing, so the
            # repair produced the exact value that marked the row as needing
            # repair. 69 of 186 rows looped on that alone — 57% of the nightly
            # LLM spend, on work that could never succeed.
            or not p_json.get("price")
            or not p_json.get("ram_gb")
            or not p_json.get("ssd_gb")
            # Laptops only. A desktop never has a screen, and requiring one
            # would mark every Mac mini incomplete forever — the parse
            # fingerprint below would stop the repeat LLM calls, but the row
            # would still be flagged as needing work it can never finish.
            or (device_class(p_json.get("series")) == "laptop"
                and not p_json.get("screen_size"))
            # A missing year is not cosmetic: the scorer falls back to 2020,
            # which dates a current machine six years old and halves its VFM.
            or not p_json.get("release_year")
        )

        if not needs_fix:
            continue

        # The parse reads only text already in the database — it never refetches
        # the page. So a second attempt on unchanged text asks the same question
        # and gets the same answer. Retry only once the listing itself changed.
        text_hash = _parse_input_hash(title, body)
        if p_json and p_json.get("parse_input_hash") == text_hash:
            skipped_unchanged += 1
            continue

        if budget <= 0:
            logger.warning("MAX_REPAIR_CALLS_PER_RUN (%d) reached — %d rows left for the "
                           "next run", MAX_REPAIR_CALLS, len(all_items) - i)
            break
        budget -= 1

        print(f"   [{i+1}/{len(all_items)}] REPAIRING: {title[:30]}...")
        clean_title = re.sub(r"\[.*?\]", "[販售]", title)

        try:
            spec_obj = parse_deal_llm(clean_title, body)
        except GeminiDailyQuotaExhausted as e:
            # Nothing else today will succeed either. Stop asking and let the
            # run finish scoring, alerting and sweeping on what is already
            # parsed, rather than sleeping into the scheduler's time limit.
            quota_exhausted = str(e)
            logger.warning("Gemini daily quota exhausted after %d parse call(s); "
                           "skipping the rest of Step 2 and continuing the run",
                           MAX_REPAIR_CALLS - budget)
            break
        res_dict = spec_obj.model_dump() if spec_obj else (p_json or {})

        if not res_dict.get("chip") or res_dict.get("chip") == "None":
            res_dict["chip"] = force_extract_chip(title)  # may still be None — that is correct

        # infer_correct_year() runs inside parse_deal_llm and keys off the chip,
        # so a listing whose chip the LLM missed comes back with no year — and
        # force_extract_chip fills the chip only afterwards. Re-derive the year
        # now that it is known. Without this the scorer fell back to 2020, which
        # dated a brand-new M5 six years old and halved its VFM: two identical
        # listings scored 432 and 204 purely on whether the year survived.
        if not res_dict.get("release_year") and res_dict.get("chip"):
            inferred, _ = infer_correct_year(res_dict, title)
            if inferred:
                res_dict["release_year"] = inferred

        ram, ssd = extract_specs_from_text(title)
        if ram and not res_dict.get("ram_gb"):
            res_dict["ram_gb"] = ram
        if ssd and not res_dict.get("ssd_gb"):
            res_dict["ssd_gb"] = ssd

        if not res_dict.get("price") and not has_multiple_prices(body):
            price_match = re.search(r"(\d{5,6})", title.replace(",", ""))
            if price_match:
                res_dict["price"] = float(price_match.group(1))

        if not res_dict.get("location") or res_dict.get("location") == "未知":
            res_dict["location"] = "未知"

        if _is_intel_era_row(res_dict.get("chip"), res_dict.get("release_year"), title):
            logger.info("Intel-era listing: discarding '%s' (chip=%s, year=%s)",
                        title[:40], res_dict.get("chip"), res_dict.get("release_year"))
            if p_json:
                db.update_parsed(url, {**p_json, "parse_input_hash": text_hash})
            continue

        chip = res_dict.get("chip")
        if chip is None or str(chip).strip().lower() in INVALID_CHIPS:
            logger.info("Chip filter: discarding '%s' (chip=%s)", title[:40], chip)
            # Record the attempt even though the row is being discarded, or it
            # comes back for another LLM call every single run — the loop this
            # whole budget exists to stop.
            #
            # Only for a row that already had a parsed spec. Writing one here
            # for a row that has none would create a parsed_json holding just a
            # hash, and Step 3 reads every row with a non-null parsed_json. A
            # listing that has never parsed at all is worth one attempt a day.
            if p_json:
                db.update_parsed(url, {**p_json, "parse_input_hash": text_hash})
            continue

        # Detected here because this is the only place the body is still in
        # hand. Every read path drops body_content, so a fault described only
        # in the post body was invisible to both the alert and the dashboard.
        res_dict["defects"] = find_defects(title, res_dict.get("condition"), body)

        # Stamp the text this parse was derived from. If the row still comes out
        # incomplete, the next run recognises it has already asked this exact
        # question and moves on; a rescrape that changes the text clears it.
        res_dict["parse_input_hash"] = text_hash

        # update_parsed, not save_deal: nothing here saw the listing on the
        # platform, so last_seen must not move. See DBManager.update_parsed.
        db.update_parsed(url, res_dict)
        # No sleep here: llm_parser throttles itself to GEMINI_RPM. A flat 1 s
        # wait allowed up to 60 calls a minute against a 15 RPM free-tier cap.

    if skipped_unchanged:
        logger.info("Parse: skipped %d row(s) whose text has not changed since the "
                    "last unsuccessful attempt", skipped_unchanged)

    print("\n=== Step 3: Aggregating Final Data ===")
    all_parsed = db.get_all_parsed_deals()
    if not all_parsed:
        return

    for row in all_parsed:
        for col in ("ram_gb", "ssd_gb", "screen_size", "release_year", "price"):
            row[col] = _to_number(row.get(col))

    print(f"=== Step 4: Scoring {len(all_parsed)} items ===")
    final_results = []
    for row in all_parsed:
        try:
            chip_val = row.get("chip")
            if chip_val is None or not str(chip_val).strip() or str(chip_val).strip() == "None":
                continue
            chip = str(chip_val)

            price = float(row["price"])
            if price < 5000:
                continue

            series_val = row.get("series")
            if series_val is None or not str(series_val).strip():
                series_val = "Air"
            klass = device_class(series_val)

            spec_obj = MacBookSpec(
                chip=chip,
                ram_gb=int(row["ram_gb"] or 8),
                ssd_gb=int(row["ssd_gb"] or 256),
                # The 13.3" fallback is a laptop default; a desktop has none.
                screen_size=None if klass == "desktop" else float(row["screen_size"] or 13.3),
                release_year=int(row["release_year"] or 2020),
                series=str(series_val),
                price=price,
                location=str(row["location"]),
            )
            score = get_vfm_score(spec_obj)

            final_results.append({
                "Title": row["original_title"][:40] + "...",
                "Class": klass,
                "Chip": chip,
                "RAM": f"{int(spec_obj.ram_gb)}G",
                "SSD": f"{int(spec_obj.ssd_gb)}G",
                "Size": f'{spec_obj.screen_size}"' if spec_obj.screen_size else "",
                "Year": int(spec_obj.release_year),
                "Price": f"{int(price):,}",
                "Region": str(row["location"]),
                "VFM Score": round(score, 2),
                "_url": row["url"],
                "_device_class": klass,
                "_source": row.get("source") or "?",
                "_raw_title": row["original_title"],
                "_raw_price": int(price),
                "_raw_score": float(score),
                # The alert calls a listing a bargain; if it is cheap because it
                # is broken, that has to travel with it.
                "_defects": defects_for(row),
            })
        except Exception as e:
            logger.warning("Scoring error for '%s': %s", row.get("original_title", "?")[:30], e)
            continue

    final_results.sort(key=lambda x: x["VFM Score"], reverse=True)

    # Step 5: Notifier — alert on high-VFM listings whose price changed since last alert.
    alerts_sent = 0
    try:
        alerts_sent = _run_notifier(db, final_results)
    except Exception as e:
        logger.error("Notifier step failed (non-fatal): %s", e)

    # Step 6: Sweep — mark URLs that disappeared from this run as 'unavailable'.
    for src_name in sources_attempted:
        if src_name in source_errors:
            # The source errored out, so nothing was refreshed and every row looks
            # stale. Sweeping now would mark the whole source unavailable.
            logger.warning("Sweep skipped for source='%s': scraper failed this run", src_name)
            continue
        n = db.sweep_stale(src_name, max_age_days=STALE_DAYS)
        logger.info("Sweep result: source='%s' marked_unavailable=%d (unseen for >%d days, saw %d urls)",
                    src_name, n, STALE_DAYS, len(urls_seen_by_source.get(src_name, set())))

    # Step 7: Heartbeat — send daily run summary to Discord.
    try:
        send_heartbeat({
            "counts": {src: upsert_counts.get(src, 0) for src in sorted(sources_attempted)},
            "errors": source_errors,
            "alerts_sent": alerts_sent,
            "revisits": {src: dict(t) for src, t in revisit_counts.items()},
            # Reported separately from source_errors: no scraper failed, and
            # calling it a scrape failure would be a lie that also hides the
            # one thing worth acting on.
            "quota_exhausted": quota_exhausted,
        })
    except Exception as e:
        logger.error("Heartbeat step failed (non-fatal): %s", e)

    # Strip private fields before writing the public CSV report.
    public_results = [{k: v for k, v in r.items() if not k.startswith("_")} for r in final_results]
    if public_results:
        # utf-8-sig so Excel opens the Chinese columns without being told to.
        # Field names are the union across rows, in first-seen order: a row
        # missing a key would make DictWriter raise, and pandas used to paper
        # over that by unioning the columns itself.
        fieldnames = list(dict.fromkeys(k for r in public_results for k in r))
        with open("valuation_report.csv", "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, restval="")
            writer.writeheader()
            writer.writerows(public_results)
    print(tabulate(public_results[:15], headers="keys", tablefmt="fancy_grid"))
    print(f"\nDone. Total items in report: {len(public_results)}")


def _run_notifier(db: DBManager, final_results: list[dict]) -> int:
    """Return the number of Discord alerts successfully sent this run."""
    thresholds = {"laptop": _read_alert_threshold("laptop"),
                  "desktop": _read_alert_threshold("desktop")}
    sent = 0
    skipped_classes: set[str] = set()
    for row in final_results:
        threshold = thresholds.get(row.get("_device_class") or "laptop")
        if threshold is None:
            skipped_classes.add(row.get("_device_class") or "laptop")
            continue
        score = row.get("_raw_score")
        if score is None or score <= threshold:
            continue
        url = row.get("_url")
        price = row.get("_raw_price")
        if not url or price is None:
            continue
        state = db.get_alert_state(url)
        last_alerted = state.get("last_alerted_price") if state else None
        if last_alerted is not None and int(last_alerted) == int(price):
            continue
        ok = send_alert({
            "source": row.get("_source"),
            "title": row.get("_raw_title"),
            "defects": row.get("_defects"),
            "price": price,
            "vfm_score": score,
            "url": url,
        })
        if ok:
            db.update_last_alerted_price(url, price)
            sent += 1
    if skipped_classes:
        logger.info("Notifier: no threshold configured for %s — not alerting that class",
                    ", ".join(sorted(skipped_classes)))
    if sent:
        logger.info("Notifier: sent %d Discord alert(s) (thresholds %s)", sent, thresholds)
    return sent


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default="all",
                        help="all, one source, or a comma-separated list "
                             "(ptt, shopee, carousell). Example: --source ptt,carousell")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-scrape", action="store_true",
                         help="Skip Step 1 (scraping) and reuse existing DB data — for testing repair/scoring/notifier without hitting network scrapers or LLM quota on new listings.")
    args = parser.parse_args()

    # The heartbeat is Step 7, at the very end of the pipeline. Anything that
    # aborts before it — a scraper raising past its handler, the database
    # refusing a connection — sent nothing at all, and a night with no Discord
    # message is indistinguishable from a night that went fine and was quiet.
    # Silence has no shape: you cannot set an alert on a message that never came.
    #
    # This covers failures inside the pipeline only. A python that cannot finish
    # importing never reaches this line either, which is why the wrapper in
    # scripts/run_local_scrape.ps1 reports from outside the process as well.
    try:
        run_valuation_pipeline(source=args.source, dry_run=args.dry_run, skip_scrape=args.skip_scrape)
    except Exception as e:
        logger.exception("Pipeline aborted before completing")
        try:
            send_heartbeat({"fatal": f"{type(e).__name__}: {e}"})
        except Exception as notify_error:
            logger.error("Could not report the abort to Discord: %s", notify_error)
        raise
