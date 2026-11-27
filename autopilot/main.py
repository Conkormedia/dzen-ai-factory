"""Entrypoint: `python -m autopilot.main`. One long-running process, safe to
run under systemd with Restart=always — every external call is wrapped so a
single failure never crashes the whole service."""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from . import draft_cleanup, images, login_portal, positioning, publish_queue, reports
from . import topics as topics_mod
from . import writer
from .config import Settings, settings as default_settings
from .db import Database
from .dzen_client import (AlreadyPublished, CaptchaRequired, CsrfStale, DzenClient, NoChannel, SessionExpired,
                          publish_full_article)
from .llm import LLM, LLMError
from .news_sources import fetch_recent_news
from .research import run_research
from .telegram import InvalidToken, Telegram, capture_chat_id
from .vnc_portal import VncPortal

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                    stream=sys.stdout)
log = logging.getLogger("autopilot.main")

TICK_SECONDS = 90
DRAFT_SWEEP_MAX_PER_TICK = 3
DRAFT_SWEEP_IDLE_SECONDS = 1800
REVIEW_CHECK_SECONDS = 600
KNOWLEDGE_MAX_AGE_DAYS = 14
STATS_REFRESH_SECONDS = 3600
CSRF_ALERT_KEY = "dzen_csrf_alert_at"


def seed_projects(db: Database, settings: Settings) -> None:
    seed_path = Path(__file__).with_name("projects.seed.json")
    if not seed_path.is_file():
        return
    try:
        seed = json.loads(seed_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        log.exception("projects.seed.json is invalid, skipping seed")
        return
    for item in seed:
        before = db.project(item["slug"])
        project = db.upsert_project(
            item["slug"], item["name"], item.get("url", ""), item.get("brief", ""),
            daily_quota=int(item.get("daily_quota", 10)), tone=item.get("tone", ""),
            owner_json=json.dumps(item.get("owner") or {}, ensure_ascii=False),
        )
        # The dossier was built from the old brief - rebuild it so its summary,
        # pillars and facts follow what the owner says now.
        if before and before["brief"] != project["brief"]:
            db.mark_knowledge_stale(project["id"])
            log.info("brief changed for %s - knowledge will be re-researched", project["slug"])
    log.info("seeded/updated %s projects", len(seed))


def wait_for_telegram(settings: Settings, db: Database, env_path: Path) -> Telegram:
    nagged_no_token = False
    nagged_bad_token = False
    while True:
        bot_token = settings.telegram_bot_token or db.get_setting("telegram_bot_token", "")
        if not bot_token:
            if not nagged_no_token:
                log.warning("Waiting for TELEGRAM_BOT_TOKEN. Set it with deploy/robocall/configure.sh and restart the service.")
                nagged_no_token = True
            time.sleep(20)
            settings.telegram_bot_token = Settings().telegram_bot_token
            continue
        chat_id = db.get_setting("telegram_chat_id", "") or settings.telegram_chat_id
        if chat_id:
            return Telegram(bot_token, chat_id)
        try:
            captured = capture_chat_id(bot_token, env_path=env_path, db=db, timeout_seconds=20)
        except InvalidToken:
            if not nagged_bad_token:
                log.error(
                    "TELEGRAM_BOT_TOKEN is rejected by Telegram (401) — this is not a real token from "
                    "@BotFather. Fix it with deploy/robocall/configure.sh TELEGRAM_BOT_TOKEN <real token>."
                )
                nagged_bad_token = True
            time.sleep(60)  # back off hard instead of hammering Telegram with a bad token
            settings.telegram_bot_token = Settings().telegram_bot_token
            continue
        if captured:
            return Telegram(bot_token, captured)
        log.info("Waiting for the owner to send /start to the bot…")


def wait_for_llm(settings: Settings, db: Database, tg: Telegram) -> LLM:
    nagged = False
    while True:
        fresh = Settings()
        settings.__dict__.update(fresh.__dict__)
        try:
            return LLM(settings, db)
        except LLMError:
            if not nagged:
                tg.safe_send(
                    "🔑 Нужен ключ LLM, чтобы писать статьи: задай один из "
                    "ANTHROPIC_API_KEY / OPENROUTER_API_KEY / OPENAI_API_KEY / DEEPSEEK_API_KEY "
                    "в /etc/dzen-autopilot.env и перезапусти сервис: "
                    "`systemctl restart dzen-autopilot`."
                )
                nagged = True
            time.sleep(30)


def _today_window(settings: Settings, now: datetime) -> float:
    """Fraction (0..1) of today's publish window that has elapsed."""
    local = now.astimezone(settings.tz)
    sh, sm = (int(x) for x in settings.window_start.split(":"))
    eh, em = (int(x) for x in settings.window_end.split(":"))
    start = local.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end = local.replace(hour=eh, minute=em, second=0, microsecond=0)
    if end <= start:
        end = start.replace(hour=23, minute=59)
    total = max(1.0, (end - start).total_seconds())
    elapsed = max(0.0, min(total, (local - start).total_seconds()))
    return elapsed / total


def _published_today(db: Database, project_id: int, settings: Settings, now: datetime) -> int:
    local = now.astimezone(settings.tz)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    end = local.replace(hour=23, minute=59, second=59, microsecond=0).astimezone(timezone.utc).isoformat()
    rows = db.query(
        "SELECT COUNT(*) n FROM articles WHERE project_id=? AND status='published' AND published_at>=? AND published_at<=?",
        (project_id, start, end),
    )
    return int(rows[0]["n"]) if rows else 0


def _days_old(iso_ts: str | None) -> float:
    if not iso_ts:
        return 999.0
    try:
        ts = datetime.fromisoformat(iso_ts)
    except ValueError:
        return 999.0
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds() / 86400.0


def _safe_fetch_news(project_slug: str) -> list[dict]:
    try:
        return fetch_recent_news(project_slug)
    except Exception:  # noqa: BLE001
        log.exception("news fetch failed for %s", project_slug)
        return []


def _prefetch_one(llm: LLM, db: Database, settings: Settings, project: dict) -> bool:
    knowledge = db.knowledge(project["id"])
    stale = (not knowledge) or (_days_old(knowledge.get("_updated_at")) > KNOWLEDGE_MAX_AGE_DAYS)
    if stale:
        try:
            knowledge = run_research(llm, db, project, max_pages=12)
        except Exception:  # noqa: BLE001
            log.exception("research failed for %s", project["slug"])
            if not knowledge:
                return False
    knowledge = positioning.apply_owner(knowledge, project)

    mined_titles = db.mined_titles(project["id"])
    # News-mode grounding is disabled after a live incident: even with a
    # genuinely real source link, the writer fabricated specific claims
    # about a named third party (a car maker's model launch) beyond what
    # any headline states, and named that company directly - a hard "never"
    # per the user. Evergreen-only until a version that discusses a real
    # trend WITHOUT naming its subject is built and verified.
    added = topics_mod.ensure_topic_bank(llm, db, project, knowledge, mined_titles, minimum=6, batch=12,
                                        news_items=None)
    if added:
        log.info("project=%s topics_added=%s", project["slug"], added)

    topic = db.claim_topic(project["id"])
    if not topic:
        return False

    try:
        article = writer.write_article(
            llm, project, topic, knowledge,
            min_chars=settings.article_min_chars, target_chars=settings.article_target_chars,
            max_chars=settings.article_max_chars,
        )
    except Exception:
        log.exception("write_article failed for topic #%s (%s)", topic["id"], topic["title"])
        db.finish_topic(topic["id"], "error")
        db.add_run("write", "failed", project_id=project["id"], note=str(topic["title"])[:200])
        return False

    # Real images only, pulled from the brand's own crawled site pages — no
    # generated/stock substitute. Zero found is fine; the article just
    # publishes without one rather than with a synthetic cover.
    out_dir = settings.images_dir / project["slug"]
    site_pages = db.site_pages(project["id"])
    wanted = 1 + max(0, settings.images_per_article)
    found = images.pick_real_images(site_pages, article["title"], out_dir, count=wanted)
    cover_path = found[0] if found else None
    inline_paths: list[Path] = found[1:]
    if not found:
        log.info("project=%s no real images found on the brand's own site; publishing without one",
                 project["slug"])

    db.add_article(
        project["id"], topic["id"], title=article["title"], description=article["description"],
        tags=article["tags"], markdown=article["markdown"], quality=article["quality"],
        cover_path=str(cover_path) if cover_path else "", images=[{"path": str(p)} for p in inline_paths],
        status="ready",
    )
    db.finish_topic(topic["id"], "used")
    db.add_run("write", "ok", project_id=project["id"], note=article["title"][:200])
    log.info("project=%s article_ready=%r score=%s", project["slug"], article["title"], article["quality"].get("score"))
    return True


# Pause for any captcha that isn't a publish (e.g. during draft cleanup) -
# publish captchas instead hold the article in awaiting_captcha until a human
# resolves it (see publish_queue).
CAPTCHA_COOLDOWN_SECONDS = 3600


def _publish_one(db: Database, settings: Settings, tg: Telegram, client: DzenClient, publisher_id: str,
                 project: dict, portal: VncPortal) -> bool:
    article = db.claim_article(project["id"])
    if not article:
        return False
    try:
        live_url = client.published_url_by_id(publisher_id, article.get("dzen_publication_id") or "")
        if live_url:
            db.update_article(article["id"], status="published", dzen_url=live_url, publish_mode="publish",
                              published_at=datetime.now(timezone.utc).isoformat(), last_error="")
            db.add_run("publish", "ok", project_id=project["id"], article_id=article["id"],
                       note=f"recovered (its draft is already live): {article['title'][:150]}")
            return True
        already_live = client.find_published_by_title(publisher_id, article["title"])
        if already_live:
            db.update_article(
                article["id"], status="published", dzen_publication_id=already_live["publication_id"],
                dzen_url=already_live["url"], publish_mode="publish",
                published_at=datetime.now(timezone.utc).isoformat(),
            )
            db.add_run("publish", "ok", project_id=project["id"], article_id=article["id"],
                       note=f"recovered (already live, crash-safety check): {article['title'][:150]}")
            log.info("article #%s already live on Dzen, recovered instead of re-publishing: %s",
                     article["id"], already_live["url"])
            tg.safe_send(f"♻️ {project['name']}: уже было опубликовано раньше (защита от дублей)\n"
                        f"{article['title']}\n{already_live['url']}")
            return True
        tags = json.loads(article.get("tags_json") or "[]")
        images_meta = json.loads(article.get("images_json") or "[]")
        inline_paths = [Path(x["path"]) for x in images_meta if x.get("path")]
        cover = Path(article["cover_path"]) if article.get("cover_path") else None

        def _persist_draft_id(pid: str, _article_id: int = article["id"]) -> None:
            # Fires the moment a NEW draft exists, before the risky UI step -
            # if that step fails or the process crashes, the next retry reuses
            # this exact draft instead of leaving it orphaned.
            db.update_article(_article_id, dzen_publication_id=pid)

        result = publish_full_article(
            client, publisher_id, title=article["title"], markdown=article["markdown"],
            description=article["description"], tags=tags, cover_path=cover,
            inline_image_paths=inline_paths, mode=settings.publish_mode,
            draft_id=article.get("dzen_publication_id") or "", on_draft_created=_persist_draft_id,
        )
        db.update_article(
            article["id"], status="published" if result["mode"] == "publish" else "draft_saved",
            dzen_publication_id=result["publication_id"], dzen_url=result["url"],
            publish_mode=result["mode"], published_at=datetime.now(timezone.utc).isoformat(),
        )
        db.add_run("publish", "ok", project_id=project["id"], article_id=article["id"], note=article["title"][:200])
        tg.safe_send(f"🟢 {project['name']}: опубликовано\n{article['title']}\n{result['url']}")
        log.info("published project=%s article_id=%s url=%s", project["slug"], article["id"], result["url"])
        return True
    except CaptchaRequired as exc:
        # Hold it: the tab stays on the captcha for the human, nothing is
        # re-submitted, and the gate blocks all browser work until Dzen says
        # published / in review / rejected.
        saved = db.one("SELECT dzen_publication_id FROM articles WHERE id=?", (article["id"],)) or {}
        db.update_article(article["id"], status="awaiting_captcha", last_error=str(exc)[:500])
        publish_queue.gate_set(db, article["id"], saved.get("dzen_publication_id") or "")
        log.warning("article #%s awaiting captcha (draft %s) - publishing paused until it resolves",
                    article["id"], saved.get("dzen_publication_id") or "?")
        db.add_run("publish", "captcha", project_id=project["id"], article_id=article["id"], note=article["title"][:200])
        tg.safe_send("⏸ Дзен просит «Я не робот». Статья ждёт тебя, повторно не отправляю, "
                     "остальные публикации на паузе до ответа Дзена.\n"
                     f"{project['name']}: {article['title']}\n" + portal.message())
        return False
    except AlreadyPublished as exc:
        # check_in_review records the URL once Dzen lists it among publications
        db.update_article(article["id"], status="in_review", last_error=str(exc)[:500])
        log.warning("article #%s: %s - moved to in_review instead of re-publishing", article["id"], exc)
        return False
    except (SessionExpired, NoChannel):
        db.update_article(article["id"], status="ready", last_error="dzen session expired")
        raise  # bubble up: main() re-runs login_portal.ensure_login()
    except Exception as exc:  # noqa: BLE001 - DzenError or a raw Playwright error
        log.exception("publish failed for article #%s", article["id"])
        _record_publish_failure(db, tg, project, article, f"{type(exc).__name__}: {exc}")
        return False


def _record_publish_failure(db: Database, tg: Telegram, project: dict, article: dict, error: str) -> None:
    # claim_article returns the row as it was before its attempts+1
    attempts = int(article.get("attempts") or 0) + 1
    status = "failed" if attempts >= publish_queue.MAX_ATTEMPTS else "ready"
    db.update_article(article["id"], status=status, last_error=error[:500])
    db.add_run("publish", "failed", project_id=project["id"], article_id=article["id"], note=error[:200])
    if status == "failed":
        tg.safe_send(f"⚠️ {project['name']}: {attempts} неудачные попытки, статью отложил, больше не пробую\n"
                     f"{article['title']}\n{error[:300]}")


def _prefetch_batch(llm: LLM, db: Database, settings: Settings, projects: list[dict], now: datetime) -> None:
    """Research/topic-gen/write are pure LLM+HTTP calls (no browser) — run as
    many as are actually needed right now CONCURRENTLY, across every project
    at once, instead of one project/article at a time. Bounded by
    settings.write_concurrency so this speeds things up without just
    hammering the shared free-tier pool harder."""
    jobs: list[dict] = []
    for project in projects:
        ready = db.count_articles(project["id"], "ready")
        published_today = _published_today(db, project["id"], settings, now)
        remaining_quota = max(0, project["daily_quota"] - published_today)
        needed = max(0, min(settings.queue_depth - ready, remaining_quota))
        jobs.extend([project] * needed)

    if not jobs:
        return
    workers = max(1, min(len(jobs), settings.write_concurrency))
    log.info("prefetch batch: %s job(s) across %s project(s), %s worker(s)",
             len(jobs), len({j['id'] for j in jobs}), workers)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="prefetch") as pool:
        futures = {pool.submit(_prefetch_one, llm, db, settings, project): project for project in jobs}
        for future in as_completed(futures):
            project = futures[future]
            try:
                future.result()
            except Exception:  # noqa: BLE001 - isolate one job's crash from the rest of the batch
                log.exception("prefetch job crashed for project %s", project.get("slug"))
                db.log_event(f"Prefetch job crashed for {project.get('slug')}", kind="tick", level="error")


def run_forever(settings: Settings, db: Database, tg: Telegram, llm: LLM, publisher_id: str) -> None:
    portal = VncPortal(settings)
    portal.start()
    os.environ["DISPLAY"] = settings.login_display
    headed_settings = Settings(**{**settings.__dict__, "headless": False})

    tg.safe_send(
        "🚀 Автопилот запущен.\n"
        f"Проекты: {', '.join(p['name'] for p in db.projects(only_active=True))}\n"
        f"Режим публикации: {settings.publish_mode} · окно {settings.window_start}-{settings.window_end} МСК · "
        f"параллельно пишем до {settings.write_concurrency}.\n"
        + ("📱 Капча на публикации придёт ссылкой сюда (Tailscale)." if portal.via_tailscale
           else "⚠️ Tailscale не поднят — при капче придётся заходить через SSH-туннель.")
    )
    last_stats_refresh = 0.0
    last_review_check = 0.0
    next_sweep_at = 0.0
    try:
        with DzenClient(headed_settings) as client:
            try:
                publish_queue.recover_after_restart(db, client, tg, publisher_id)
            except (SessionExpired, NoChannel):
                raise
            except Exception:  # noqa: BLE001
                log.exception("restart recovery of the publish queue failed")
            while True:
                now = datetime.now(timezone.utc)
                try:
                    portal.ensure_alive()
                except Exception:  # noqa: BLE001
                    log.exception("VNC portal check failed")
                cooldown = int(db.get_setting("dzen_cooldown_until", "0") or 0)
                in_cooldown = cooldown > time.time()
                active_projects = db.projects(only_active=True)

                try:
                    _prefetch_batch(llm, db, settings, active_projects, now)
                except (SessionExpired, NoChannel):
                    raise
                except Exception:  # noqa: BLE001
                    log.exception("prefetch batch failed")
                    db.log_event("Prefetch batch failed", kind="tick", level="error")

                # One browser, one queue: the gate is read before anything
                # touches the page, and at most one article is submitted per tick.
                try:
                    gate_blocks = publish_queue.resolve_pending(db, client, tg, publisher_id, portal)
                    if db.get_setting(CSRF_ALERT_KEY, ""):
                        db.set_setting(CSRF_ALERT_KEY, "")
                        log.info("Dzen accepts the csrf token again")
                        tg.safe_send("✅ Дзен снова принимает запросы, автопилот продолжает.")
                except (SessionExpired, NoChannel):
                    raise
                except CsrfStale as exc:
                    # One Telegram message per incident, not one every tick.
                    if not db.get_setting(CSRF_ALERT_KEY, ""):
                        db.set_setting(CSRF_ALERT_KEY, str(int(time.time())))
                        log.warning("Dzen rejects the csrf token even after a refresh: %s", exc)
                        tg.safe_send("🔐 Дзен не принимает запросы даже после обновления токена — "
                                     "похоже, нужен вход в Дзен.\n" + portal.message())
                    gate_blocks = publish_queue.gate_get(db) is not None
                except Exception:  # noqa: BLE001
                    log.exception("pending publication check failed")
                    gate_blocks = publish_queue.gate_get(db) is not None
                browser_free = not gate_blocks and not in_cooldown

                if browser_free and time.time() - last_review_check > REVIEW_CHECK_SECONDS:
                    last_review_check = time.time()
                    try:
                        publish_queue.check_in_review(db, client, tg, publisher_id)
                    except (SessionExpired, NoChannel):
                        raise
                    except Exception:  # noqa: BLE001
                        log.exception("in-review check failed")

                if browser_free and settings.publish_mode != "off" and publish_queue.publish_due(db):
                    # "publish now" override (settings key, a unix time): ignores the
                    # daily window, but quotas, gaps and the captcha gate still apply
                    override = time.time() < float(db.get_setting("dzen_publish_now_until", "0") or 0)
                    fraction = 1.0 if override else _today_window(settings, now)
                    candidates = []
                    for project in active_projects:
                        done = _published_today(db, project["id"], settings, now)
                        quota = project["daily_quota"]
                        if done < quota * fraction and done < quota and db.ready_articles(project["id"]):
                            candidates.append({"project": project, "published_today": done, "quota": quota})
                    project = publish_queue.pick_project(candidates)
                    if project:
                        try:
                            _publish_one(db, settings, tg, client, publisher_id, project, portal)
                        except (SessionExpired, NoChannel):
                            raise
                        except Exception:  # noqa: BLE001
                            log.exception("publish tick failed for project %s", project.get("slug"))
                        finally:
                            publish_queue.schedule_next_publish(db)
                    else:
                        # Nothing may go right now (window closed / quotas met).
                        # Leaving the due time in the past starved the draft
                        # sweep, which waits for a gap before the next publish.
                        db.set_setting(publish_queue.NEXT_PUBLISH_KEY, str(int(time.time()) + 300))

                # Draft cleanup shares the same tab: only while nothing waits on
                # a human and the next article isn't about to go.
                next_at = float(db.get_setting(publish_queue.NEXT_PUBLISH_KEY, "0") or 0)
                if (not in_cooldown and time.time() >= next_sweep_at and publish_queue.gate_get(db) is None
                        and (next_at - time.time() > 120 or settings.publish_mode == "off")):
                    try:
                        # dzen_sweep_all_until (unix time): one-off "clear every draft"
                        # window the owner asked for; otherwise only pipeline orphans
                        everything = time.time() < float(db.get_setting("dzen_sweep_all_until", "0") or 0)
                        swept = draft_cleanup.sweep_orphan_drafts(db, client, publisher_id,
                                                                  max_deletes=DRAFT_SWEEP_MAX_PER_TICK,
                                                                  everything=everything)
                        if swept:
                            log.info("draft sweep: deleted %s orphaned drafts", swept)
                        else:
                            next_sweep_at = time.time() + DRAFT_SWEEP_IDLE_SECONDS
                    except CaptchaRequired:
                        db.set_setting("dzen_cooldown_until", str(int(time.time()) + CAPTCHA_COOLDOWN_SECONDS))
                        tg.safe_send("⏸ Дзен показал капчу во время чистки черновиков — всё на паузе на час.")
                    except Exception:  # noqa: BLE001
                        log.exception("draft sweep failed")

                db.release_stale_claims()

                if time.time() - last_stats_refresh > STATS_REFRESH_SECONDS:
                    _refresh_stats(db, client, publisher_id)
                    last_stats_refresh = time.time()

                local_now = now.astimezone(settings.tz)
                if local_now.hour == settings.report_hour:
                    try:
                        reports.build_and_send(db, tg, settings, now=local_now)
                    except Exception:  # noqa: BLE001
                        log.exception("daily report failed")

                time.sleep(TICK_SECONDS)
    finally:
        portal.stop()


def _refresh_stats(db: Database, client: DzenClient, publisher_id: str) -> None:
    published = db.all_published()
    ids = [a["dzen_publication_id"] for a in published if a.get("dzen_publication_id")]
    if not ids:
        return
    try:
        stats = client.publication_stats(publisher_id, ids)
    except Exception:  # noqa: BLE001
        log.exception("stats refresh failed")
        return
    for a in published:
        s = stats.get(a["dzen_publication_id"])
        if s:
            db.upsert_metric(a["id"], s["views"], s["likes"], s["comments"], s["shares"])


def main() -> None:
    settings = default_settings
    settings.ensure_dirs()
    db = Database(settings.db_path)
    seed_projects(db, settings)
    db.log_event("autopilot starting", kind="startup")

    env_path = Path(os.getenv("DZEN_AUTOPILOT_ENV", "/etc/dzen-autopilot.env"))
    tg = wait_for_telegram(settings, db, env_path)
    llm = wait_for_llm(settings, db, tg)
    tg.safe_send(f"🧠 LLM подключён: {llm.provider}/{llm.model}")

    while True:
        try:
            publisher_id = login_portal.ensure_login(settings, db, tg)
        except Exception:  # noqa: BLE001
            log.exception("login portal crashed, retrying in 20s")
            db.log_event("login portal crashed, retrying", kind="crash", level="error")
            tg.safe_send("⚠️ Окно входа в Дзен упало с ошибкой, открываю заново через 20 секунд.")
            time.sleep(20)
            continue
        try:
            run_forever(settings, db, tg, llm, publisher_id)
        except (SessionExpired, NoChannel) as exc:
            log.warning("Dzen session needs re-authentication: %s", exc)
            db.set_setting("dzen_login_complete", "0")
            tg.safe_send("🔐 Сессия Дзена слетела — открываю окно входа заново.")
            continue
        except Exception:  # noqa: BLE001
            log.exception("run_forever crashed, restarting in 30s")
            db.log_event("run_forever crashed, restarting", kind="crash", level="error")
            tg.safe_send("⚠️ Внутренняя ошибка, перезапускаю цикл через 30 секунд.")
            time.sleep(30)


if __name__ == "__main__":
    main()
