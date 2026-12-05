"""
The work itself (backup, place, repost, change a price, delete), a queue that
does it one at a time, and a scheduler that fills the queue on its own.

Everything towards the site that changes something goes through the queue. A
clicked job first waits a random while, so clicks never arrive as a burst;
automatic reposts are spaced further apart. The queue is kept on disk, so a
job that was waiting is still there after a restart.
"""
import itertools
import random
import threading
import time
from datetime import datetime

import notify
import store
from mp_api import AuthError, MarktplaatsError
from store import log

client = None                # set by app.py

KINDS = {"backup": "Backup", "repost": "Herplaatsen", "repost_adjust": "Herplaatsen + aanpassen",
         "auto_repost": "Automatisch herplaatsen", "price": "Prijs aanpassen",
         "place": "Plaatsen uit backup", "draft": "Plaatsen uit concept", "delete": "Verwijderen"}
HOLD = {"repost", "repost_adjust", "price", "place", "draft"}     # kinds that wait before they run; deleting is immediate
RESTART_GRACE = 30                            # a restored job runs no sooner than this after the start
CHECK_INTERVAL = 3600                         # how often the scheduler looks at the ads
TICK = 20

_jobs = {}
_ids = itertools.count(1)
_lock = threading.Lock()
_wake = threading.Event()


# ---- the work ------------------------------------------------------------

def do_backup(item_id):
    meta = store.save_backup(client, client.read_ad(item_id))
    note = " (onvolledig: niet meer te wijzigen op de site)" if meta["partial"] else ""
    log(f"Backup van {item_id} '{meta['title']}': {len(meta['photos'])} foto's{note}.")
    return meta


def euro(amount):
    return "€ " + f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def change_note(ad, price, min_bid):
    """'€ 75,00 → € 65,00', for the log, the history and Telegram."""
    if price is None:
        return None
    note = f"{euro((ad.get('price_cents') or 0) / 100)} → {euro(price)}"
    if min_bid is not None:
        note += f", bieden vanaf {euro(min_bid)}"
    return note


def do_place(item_id, price=None, min_bid=None):
    """New ad from the backup on disk, optionally at another price. Honors dry run."""
    ad = store.load_backup(item_id)
    if not ad:
        raise MarktplaatsError(f"Geen backup van {item_id}.")
    if price is not None and ad.get("price_type") not in ("FIXED", "MIN_BID"):
        raise MarktplaatsError("Deze advertentie heeft geen vraagprijs; de prijs aanpassen kan alleen bij een vraagprijs.")
    dry = store.settings()["dry_run"]
    result = client.place(ad.get("form"), store.backup_photos(item_id), price=price, min_bid=min_bid, dry_run=dry)
    if dry:
        fields = dict(result["fields"])
        shown = f" voor {fields['price.value']}" if "price.value" in fields else ""
        log(f"PROEF: '{ad['title']}' zou geplaatst worden{shown} met {len(result['fields'])} velden; niets verstuurd.")
    elif result.get("confirmed_by") == "list":
        log(f"Geplaatst: '{ad['title']}' als {result['item_id']}. Er kwam geen antwoord op het plaatsen, "
            "maar de advertentie staat in je advertentielijst.")
    else:
        log(f"Geplaatst: '{ad['title']}' als {result['item_id']}.")
    return ad, result


def _backup_new(new_id):
    """
    So the live ad has a backup under its own number. The ad is already online
    at this point, so nothing here may turn a repost into a failure: what does
    not work now, the hourly automatic backup does later.
    """
    try:
        do_backup(new_id)
        return None
    except Exception as e:
        reason = e.args[0] if isinstance(e, (MarktplaatsError, AuthError)) and e.args else f"{type(e).__name__}: {e}"
        log(f"Backup van de nieuwe advertentie {new_id} lukte nog niet ({reason}); "
            "de automatische backup probeert het later opnieuw.")
        return "backup volgt later"


def do_repost(item_id, price=None, min_bid=None):
    """
    Backup, place the copy (at a new price if given), and only then delete the
    original. Whatever fails before the last step leaves the original untouched.
    """
    do_backup(item_id)
    ad, result = do_place(item_id, price, min_bid)
    note = change_note(ad, price, min_bid)
    if result.get("dry_run"):
        return "proef: voorbereid, niets verstuurd" + (f" ({note})" if note else "")
    new_id = result["item_id"]
    store.mark_reposted(item_id, new_id)
    store.record("herplaatst", ad["title"], item_id, new_id, note)
    if note:
        log(f"Nieuwe prijs voor '{ad['title']}': {note}.")
    warning = None
    try:
        client.delete(item_id)
        log(f"Oude advertentie {item_id} verwijderd.")
    except Exception as e:
        reason = e.args[0] if isinstance(e, (MarktplaatsError, AuthError)) and e.args else f"{type(e).__name__}: {e}"
        warning = f"nieuwe advertentie {new_id} staat online, maar de oude {item_id} is niet verwijderd: {reason}"
        log("LET OP: " + warning)
        notify.failed("Verwijderen van de oude advertentie", ad["title"], warning)
    later = _backup_new(new_id)
    try:
        notify.reposted(ad["title"], item_id, new_id, note)
    except Exception as e:
        log(f"Telegram-melding niet verstuurd: {type(e).__name__}")
    done = f"herplaatst als {new_id}" + (f" ({note})" if note else "") + (f"; {later}" if later else "")
    return warning or done


def do_restore(item_id):
    ad, result = do_place(item_id)
    if result.get("dry_run"):
        return "proef: voorbereid, niets verstuurd"
    store.mark_reposted(item_id, result["item_id"])
    store.record("geplaatst uit backup", ad["title"], item_id, result["item_id"])
    _backup_new(result["item_id"])
    return f"geplaatst als {result['item_id']}"


def do_price(item_id, price, min_bid=None):
    """Another price on the ad itself: it keeps its views, favourites and place in the list."""
    do_backup(item_id)                    # how it was, before anything changes
    ad = store.load_backup(item_id)
    note = change_note(ad, price, min_bid)
    dry = store.settings()["dry_run"]
    client.update_price(item_id, price, min_bid, dry_run=dry)
    if dry:
        log(f"PROEF: de prijs van '{ad['title']}' zou aangepast worden ({note}); niets verstuurd.")
        return f"proef: voorbereid, niets verstuurd ({note})"
    store.record("prijs aangepast", ad["title"], item_id, None, note)
    log(f"Prijs van '{ad['title']}' aangepast: {note}.")
    later = _backup_new(item_id)
    try:
        notify.price_changed(ad["title"], note)
    except Exception as e:
        log(f"Telegram-melding niet verstuurd: {type(e).__name__}")
    return f"prijs aangepast ({note})" + (f"; {later}" if later else "")


def do_place_draft(draft_id):
    """A concept goes online; it then has a backup like any other ad, and the concept itself is removed."""
    draft = store.load_draft(draft_id)
    if not draft:
        raise MarktplaatsError("Dit concept bestaat niet meer.")
    if not draft.get("price"):
        raise MarktplaatsError("Vul eerst een prijs in.")
    dry = store.settings()["dry_run"]
    result = client.place(None, store.draft_photos(draft_id), dry_run=dry, draft=draft)
    if dry:
        log(f"PROEF: concept '{draft['title']}' zou geplaatst worden met {len(result['fields'])} velden; niets verstuurd.")
        return "proef: voorbereid, niets verstuurd"
    new_id = result["item_id"]
    store.record("geplaatst uit concept", draft["title"], None, new_id)
    log(f"Concept '{draft['title']}' geplaatst als {new_id}.")
    later = _backup_new(new_id)
    store.delete_draft(draft_id)
    return f"geplaatst als {new_id}" + (f"; {later}" if later else "")


def has_backup(item_id):
    """A backup a repost can be made from: the form and at least one photo."""
    meta = store.read_meta(item_id) or {}
    return bool(meta.get("photos")) and not meta.get("partial")


def do_delete(item_id):
    """
    Delete, but never without a backup: if there is none yet, make it first.
    If that backup fails the ad stays online. A backup that can only be partial
    (the site no longer offers the ad for editing) is the best there is, and
    then the delete goes ahead.
    """
    made = None
    if not has_backup(item_id):
        try:
            made = do_backup(item_id)
        except (MarktplaatsError, AuthError) as e:
            raise MarktplaatsError(f"Geen backup te maken ({e.args[0]}); de advertentie is niet verwijderd.") from e
    note = ("backup gemaakt, " if made and not made["partial"] else
            "alleen een onvolledige backup mogelijk, " if made else "")
    if store.settings()["dry_run"]:
        log(f"PROEF: {item_id} zou verwijderd worden; niets verstuurd.")
        return note + "proef: niets verwijderd"
    client.delete(item_id)
    store.record("verwijderd", (store.read_meta(item_id) or {}).get("title") or item_id, item_id)
    log(f"Advertentie {item_id} verwijderd van {client.site_name}.")
    return note + "verwijderd"


_delete_lock = threading.Lock()


def delete_now(item_id, title=None):
    """
    Delete right away instead of through the queue. Refused while a job of this
    ad is running; jobs of this ad that are still waiting are cancelled, since
    they would act on an ad that is gone. Shows up in the queue as done/failed.
    """
    with _lock:
        if any(j["item_id"] == item_id and j["status"] == "bezig" for j in _jobs.values()):
            raise MarktplaatsError("Er loopt nu een opdracht voor deze advertentie; probeer het zo opnieuw.")
        job = {"id": next(_ids), "kind": "delete", "label": KINDS["delete"], "item_id": item_id,
               "title": title or (store.read_meta(item_id) or {}).get("title") or item_id,
               "status": "bezig", "message": "", "created": time.time(), "run_at": time.time(),
               "price": None, "min_bid": None}
        _jobs[job["id"]] = job
        _save()
    try:
        with _delete_lock:
            message = do_delete(item_id)
    except (MarktplaatsError, AuthError) as e:
        _fail(job, e.args[0], login=isinstance(e, AuthError))
        raise
    except Exception as e:
        _fail(job, f"onverwachte fout: {type(e).__name__}: {e}")
        raise MarktplaatsError(f"Verwijderen mislukt: {type(e).__name__}") from e
    _set(job, status="klaar", message=message, finished=time.time())
    if not message.endswith("proef: niets verwijderd"):
        with _lock:
            dropped = [j for j in _jobs.values() if j["item_id"] == item_id and j["status"] == "wacht"]
            for j in dropped:
                j.update(status="geannuleerd", message="advertentie is verwijderd")
            if dropped:
                _save()
        for j in dropped:
            log(f"Geannuleerd: {j['label'].lower()} van '{j['title']}' (advertentie is verwijderd).")
    return message


def _run(job):
    kind, item_id = job["kind"], job["item_id"]
    if kind == "backup":
        return f"{len(do_backup(item_id)['photos'])} foto's"
    if kind in ("repost", "repost_adjust", "auto_repost"):
        return do_repost(item_id, job.get("price"), job.get("min_bid"))
    if kind == "price":
        return do_price(item_id, job.get("price"), job.get("min_bid"))
    if kind == "place":
        return do_restore(item_id)
    if kind == "draft":
        return do_place_draft(item_id.removeprefix("concept:"))
    return do_delete(item_id)


# ---- the queue -----------------------------------------------------------

def _save():
    """Call with _lock held."""
    store.save_queue(sorted(_jobs.values(), key=lambda j: j["id"]))


def _set(job, **changes):
    with _lock:
        job.update(changes)
        _save()


def restore():
    """
    Pick the queue up where the previous run left it. What was waiting still
    waits. What was in the middle of changing something on the site is not
    run again (it might have gone through): it is reported, to be looked at.
    """
    global _ids
    now, waiting, cut_off = time.time(), 0, 0
    with _lock:
        for job in store.load_queue():
            if job.get("status") == "bezig":
                if job["kind"] == "backup":
                    job.update(status="wacht", run_at=now)
                else:
                    job.update(status="mislukt", finished=now,
                               message="onderbroken door een herstart; kijk op de site of het is uitgevoerd")
                    cut_off += 1
            if job.get("status") == "wacht":
                job["run_at"] = max(job.get("run_at") or 0, now + RESTART_GRACE)
                waiting += 1
            _jobs[job["id"]] = job
        _ids = itertools.count(max(_jobs, default=0) + 1)
        if _jobs:
            _save()
    if waiting or cut_off:
        log(f"Wachtrij hersteld na herstart: {waiting} wachtend" + (f", {cut_off} onderbroken (zie Wachtrij)." if cut_off else "."))


def _held_delay(s):
    """
    The random wait before a clicked write. The first of a batch only needs
    1-10 seconds: the full wait spaces writes apart, and there is no previous
    write to space it from.
    """
    delay = random.uniform(s["manual_delay_min"], s["manual_delay_max"])
    since = time.time() - s["manual_delay_max"]
    if not any(j["kind"] in HOLD and (j["status"] == "bezig" or j["run_at"] > since)
               for j in list(_jobs.values())):
        delay = min(delay, random.uniform(1, 10))
    return delay


def enqueue(kind, item_id, title=None, delay=None, price=None, min_bid=None):
    """Add a job, unless this ad already has one waiting or running."""
    with _lock:
        for job in _jobs.values():
            if job["item_id"] == item_id and job["status"] in ("wacht", "bezig"):
                return job
        if delay is None:
            s = store.settings()
            hold = kind in HOLD and not s["dry_run"]
            delay = _held_delay(s) if hold else 0
        job = {"id": next(_ids), "kind": kind, "label": KINDS[kind], "item_id": item_id,
               "title": title or (store.read_meta(item_id) or {}).get("title") or item_id,
               "status": "wacht", "message": "", "created": time.time(), "run_at": time.time() + delay,
               "price": price, "min_bid": min_bid}
        if price is not None:
            job["label"] += f" (nieuwe prijs {euro(price)})"
        _jobs[job["id"]] = job
        for old in sorted(_jobs)[:-100]:
            if _jobs[old]["status"] not in ("wacht", "bezig"):
                del _jobs[old]
        _save()
    _wake.set()
    return job


def enqueue_many(kind, items):
    """Several ads at once, one after the other: each waits its own random while after the one before."""
    s = store.settings()
    hold = kind in HOLD and not s["dry_run"]
    delay, queued = 0, []
    for item_id, title in items:
        if hold:
            delay += _held_delay(s)
        queued.append(enqueue(kind, item_id, title, delay=delay))
    return queued


def cancel(job_id):
    with _lock:
        job = _jobs.get(job_id)
        if not job or job["status"] != "wacht":
            return False
        job.update(status="geannuleerd", message="")
        _save()
    log(f"Geannuleerd: {job['label'].lower()} van '{job['title']}'.")
    return True


def jobs():
    with _lock:
        return sorted((dict(j) for j in _jobs.values()), key=lambda j: j["id"], reverse=True)


def busy_ids():
    with _lock:
        return {j["item_id"] for j in _jobs.values() if j["status"] in ("wacht", "bezig")}


def _next_job():
    with _lock:
        waiting = [j for j in _jobs.values() if j["status"] == "wacht"]
        due = [j for j in waiting if j["run_at"] <= time.time()]
        if due:
            job = min(due, key=lambda j: (j["run_at"], j["id"]))
            job["status"] = "bezig"
            _save()
            return job, 0
        return None, min((j["run_at"] - time.time() for j in waiting), default=TICK)


def _worker():
    while True:
        job, wait = _next_job()
        if not job:
            _wake.clear()
            _wake.wait(min(max(wait, 0.5), TICK))
            continue
        try:
            _set(job, message=_run(job), status="klaar", finished=time.time())
        except (MarktplaatsError, AuthError) as e:
            _fail(job, e.args[0], login=isinstance(e, AuthError))
        except Exception as e:                    # a bug must not kill the queue
            _fail(job, f"onverwachte fout: {type(e).__name__}: {e}")


def _fail(job, message, login=False):
    _set(job, status="mislukt", message=message, finished=time.time())
    log(f"FOUT: {job['label'].lower()} van '{job['title']}': {message}")
    if login:
        notify.login_problem(message)
    else:
        notify.failed(job["label"], job["title"], message)


# ---- the scheduler -------------------------------------------------------

def within_active_hours():
    lo, hi = (int(t[:2]) * 60 + int(t[3:]) for t in store.settings()["active_hours"].split("-"))
    now = datetime.now()
    mins = now.hour * 60 + now.minute
    return lo <= mins < hi if lo <= hi else (mins >= lo or mins < hi)


def age_days(item_id):
    placed = (store.read_meta(item_id) or {}).get("placed_at")
    if placed is None:                    # a backup from before meta.json kept the date
        placed = (store.load_backup(item_id) or {}).get("placed_at")
    return (time.time() - placed) / 86400 if placed else None


def skip_reason(raw, settings=None):
    """Why automatic reposting leaves this ad alone, or None if it is a candidate."""
    s = settings or store.settings()
    item_id = raw.get("itemId")
    if item_id in s["exclude"]:
        return "uitgesloten"
    if raw.get("status") != "ACTIVE":
        return "niet actief"
    if raw.get("reserved"):
        return "gereserveerd"
    if raw.get("highestBid"):
        return "heeft een bod"            # a repost would throw the bids away
    age = age_days(item_id)
    if age is None:
        return "nog geen backup"
    if age < s["min_age_days"]:
        return f"{age:.0f} dagen oud, grens is {s['min_age_days']}"
    return None


_proposed = set()            # (day, item) already shown as a dry-run candidate


def _auto_repost(listings):
    s = store.settings()
    budget = s["max_per_day"] - store.reposts_today()
    budget -= sum(1 for j in jobs() if j["kind"] == "auto_repost" and j["status"] in ("wacht", "bezig"))
    if budget <= 0:
        return
    picked = [r for r in listings if not skip_reason(r, s) and r["itemId"] not in busy_ids()]
    picked.sort(key=lambda r: age_days(r["itemId"]), reverse=True)
    delay = 0
    for raw in picked[:budget]:
        if s["dry_run"]:
            key = (time.strftime("%Y-%m-%d"), raw["itemId"])
            if key in _proposed:
                continue
            _proposed.add(key)
        enqueue("auto_repost", raw["itemId"], raw.get("title"), delay=delay)
        log(f"Automatisch herplaatsen ingepland: '{raw.get('title')}' ({age_days(raw['itemId']):.0f} dagen oud).")
        delay += random.uniform(s["auto_delay_min"], s["auto_delay_max"])


def _scan():
    s = store.settings()
    listings = client.listings()
    if s["auto_backup"]:
        # A backup without photos (made before the site had processed them) counts as missing.
        backed = {m["item_id"] for m in store.list_backups() if m.get("photos") and not m.get("partial")}
        for raw in listings:
            if raw.get("itemId") not in backed:
                enqueue("backup", raw["itemId"], raw.get("title"))
    store.prune_backups(s["backup_retention_days"], {r.get("itemId") for r in listings})
    if s["auto_repost"] and within_active_hours():
        _auto_repost(listings)


def _scheduler():
    """
    Wakes often, so a change in Settings takes effect soon, but only looks at
    the site once per CHECK_INTERVAL (or right after a relevant change).
    """
    last_scan, last_state, login_reported = 0.0, None, False
    time.sleep(10)
    while True:
        try:
            s = store.settings()
            state = (s["auto_backup"], s["auto_repost"], s["auto_repost"] and within_active_hours())
            if state != last_state:
                if s["auto_repost"]:
                    log(f"Automatisch herplaatsen aan: max {s['max_per_day']} per dag, vanaf {s['min_age_days']} dagen oud, "
                        f"tussen {s['active_hours']}" + ("" if state[2] else " (nu buiten die uren)") + ".")
                elif last_state and last_state[1]:
                    log("Automatisch herplaatsen uit.")
                last_state, last_scan = state, 0.0
            if (s["auto_backup"] or s["auto_repost"] or s["backup_retention_days"]) and \
                    time.time() - last_scan >= CHECK_INTERVAL and client.has_login():
                last_scan = time.time()
                _scan()
                login_reported = False
        except AuthError as e:
            if not login_reported:
                log(f"Planner: {e.args[0]}")
                notify.login_problem(e.args[0])
                login_reported = True
        except Exception as e:
            log(f"Planner: {type(e).__name__}: {e}")
        time.sleep(TICK)


def start():
    restore()
    threading.Thread(target=_worker, daemon=True, name="worker").start()
    threading.Thread(target=_scheduler, daemon=True, name="scheduler").start()
