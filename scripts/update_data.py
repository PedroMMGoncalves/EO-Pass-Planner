"""Fetch external data for the static site and commit-ready JSON.

Run by .github/workflows/update-data.yml every 6 h; can also be run locally.

Inputs:  data/catalogue.json (NORAD ids, expected CelesTrak OBJECT_NAME).
Outputs: data/tles.json        {norad: {name, line1, line2, epoch, source, fetched}}
                                or, for catalogue numbers above 99 999 (no legacy TLE
                                exists), {norad: {name, omm, epoch, source, fetched}} where
                                `omm` is CelesTrak's OMM JSON record (CCSDS mean elements)
         data/tle_history/YYYY-MM-DD.json.gz  {norad: [{line1, line2, epoch} | {omm, epoch}, ...]}
         data/meta.json        last update, per-source status, stale TLEs
         --changes-file PATH   one line per change (used as the commit message)
Exit code: 0 OK; 1 if any hard error: name mismatch, checksum failure, a
satellite without previous elements that cannot be fetched, or a fetch failing
for PERSISTENT_FAILURE_H or longer. Good data is still written before exiting 1.

Rules:
- Never overwrite good data with an empty or failed fetch: a failed satellite
  keeps its previous TLE.
- Files are only rewritten when their content changes, and gzip is written
  with mtime=0, so an unchanged run produces no git diff.
- A NORAD/OBJECT_NAME mismatch is a hard error and that TLE is not written.
- CelesTrak outages are usually short. A satellite whose fetch fails keeps its
  previous elements and is reported as a warning; it becomes an error only when
  the failure persists for PERSISTENT_FAILURE_H (first failure time kept in
  meta.json, sources.celestrak.failing_since). Failed satellites are retried
  once after RETRY_PAUSE_S, and after BREAKER consecutive failures a pass stops
  querying CelesTrak, so an outage cannot hold the job until its timeout.
- Catalogue numbers above 99 999 do not fit the 5-digit TLE field. CelesTrak
  serves them only as OMM (JSON); those are stored as OMM and propagated with
  satellite.js json2satrec (same SGP4 mean elements).

Limitations:
- ESA Sentinel-1/-2 acquisition plans are converted by scripts/esa_plans.py
  (see its docstring); plan failures are reported in meta.json and never
  remove existing plan files. Plan errors do not change the exit code.
- CelesTrak is the single TLE source. Its GP data can lag after manoeuvres.
- History keeps every distinct epoch seen per day; days with no run have no file.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

import esa_plans
import orbit_watch

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
HISTORY = DATA / "tle_history"
CELESTRAK = "https://celestrak.org/NORAD/elements/gp.php"
USER_AGENT = "EO-Pass-Planner data updater (https://github.com/PedroMMGoncalves/EO-Pass-Planner)"
HISTORY_DAYS = 400
STALE_DAYS = 7
REQUEST_PAUSE_S = 1.0
TIMEOUT_S = (10, 20)          # connect, read (s)
ATTEMPTS = 2                  # per request within one pass
BREAKER = 3                   # consecutive failed satellites that end a pass
RETRY_PAUSE_S = 60            # before the second pass over failed satellites
PERSISTENT_FAILURE_H = 24     # a fetch failing for this long is an error


# ---------- pure helpers (unit tested) ----------

def tle_checksum_ok(line: str) -> bool:
    """Modulo-10 checksum of a TLE line: digits count their value, '-' counts 1."""
    if len(line) < 69 or not line[68].isdigit():
        return False
    total = sum(int(c) if c.isdigit() else (1 if c == "-" else 0) for c in line[:68])
    return total % 10 == int(line[68])


def epoch_from_line1(line1: str) -> dt.datetime:
    """TLE epoch (columns 19-32, YYDDD.DDDDDDDD) as an aware UTC datetime."""
    yy = int(line1[18:20])
    year = 2000 + yy if yy < 57 else 1900 + yy
    doy = float(line1[20:32])
    return dt.datetime(year, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(days=doy - 1)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z"


def parse_tle_text(text: str) -> list[tuple[str, str, str]]:
    """Parse CelesTrak FORMAT=TLE (3-line) text into (name, line1, line2) tuples."""
    lines = [ln.rstrip() for ln in text.strip().splitlines() if ln.strip()]
    out = []
    i = 0
    while i + 2 < len(lines):
        name, l1, l2 = lines[i], lines[i + 1], lines[i + 2]
        if l1.startswith("1 ") and l2.startswith("2 "):
            out.append((name.strip(), l1, l2))
            i += 3
        else:
            i += 1
    return out


def validate_tle(name: str, l1: str, l2: str, norad: int, expected_name: str) -> list[str]:
    """Return a list of hard errors for one TLE (empty if valid)."""
    errs = []
    if not tle_checksum_ok(l1):
        errs.append(f"{norad}: line 1 checksum failed")
    if not tle_checksum_ok(l2):
        errs.append(f"{norad}: line 2 checksum failed")
    if l1[2:7].strip() != str(norad) or l2[2:7].strip() != str(norad):
        errs.append(f"{norad}: catalogue number in TLE lines does not match")
    if name != expected_name:
        errs.append(f"{norad}: CelesTrak OBJECT_NAME is '{name}', catalogue expects '{expected_name}'")
    return errs


OMM_FIELDS = ("OBJECT_NAME", "OBJECT_ID", "EPOCH", "MEAN_MOTION", "ECCENTRICITY", "INCLINATION",
              "RA_OF_ASC_NODE", "ARG_OF_PERICENTER", "MEAN_ANOMALY", "NORAD_CAT_ID", "BSTAR",
              "MEAN_MOTION_DOT", "MEAN_MOTION_DDOT")


def validate_omm(omm: dict, norad: int, expected_name: str) -> list[str]:
    """Return a list of hard errors for one OMM record (empty if valid)."""
    errs = [f"{norad}: OMM lacks {k}" for k in OMM_FIELDS if k not in omm]
    if errs:
        return errs
    if int(omm["NORAD_CAT_ID"]) != norad:
        errs.append(f"{norad}: OMM catalogue number is {omm['NORAD_CAT_ID']}")
    if omm["OBJECT_NAME"] != expected_name:
        errs.append(f"{norad}: CelesTrak OBJECT_NAME is '{omm['OBJECT_NAME']}', catalogue expects '{expected_name}'")
    try:
        mm = float(omm["MEAN_MOTION"]); ecc = float(omm["ECCENTRICITY"])
        if not (0.5 < mm < 20 and 0 <= ecc < 1):
            errs.append(f"{norad}: OMM elements out of range (mean motion {mm}, eccentricity {ecc})")
        dt.datetime.fromisoformat(omm["EPOCH"])
    except (TypeError, ValueError) as exc:
        errs.append(f"{norad}: OMM value error: {exc}")
    return errs


def omm_epoch(omm: dict) -> dt.datetime:
    return dt.datetime.fromisoformat(omm["EPOCH"]).replace(tzinfo=dt.timezone.utc)


def merge_history(day: dict, tles: dict) -> dict:
    """Add each element set to a day's history if its epoch is not already present."""
    out = {k: list(v) for k, v in day.items()}
    for norad, t in tles.items():
        rec = ({"omm": t["omm"], "epoch": t["epoch"]} if "omm" in t
               else {"line1": t["line1"], "line2": t["line2"], "epoch": t["epoch"]})
        lst = out.setdefault(norad, [])
        if all(r["epoch"] != rec["epoch"] for r in lst):
            lst.append(rec)
            lst.sort(key=lambda r: r["epoch"])
    return dict(sorted(out.items(), key=lambda kv: int(kv[0])))


# ---------- I/O ----------

def dump_json(obj) -> str:
    return json.dumps(obj, indent=1, ensure_ascii=False, sort_keys=False) + "\n"


def write_if_changed(path: Path, text: str) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return True


def write_gz_if_changed(path: Path, obj) -> bool:
    raw = json.dumps(obj, separators=(",", ":")).encode()
    data = gzip.compress(raw, mtime=0)
    if path.exists() and path.read_bytes() == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return True


class FetchFailed(RuntimeError):
    """CelesTrak did not deliver a usable record (network, HTTP or format)."""


def get(session: requests.Session, params: dict, attempts: int = ATTEMPTS) -> str:
    """GET from CelesTrak. Client errors other than 429 are not retried."""
    last = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(REQUEST_PAUSE_S * 2 ** attempt)
        try:
            r = session.get(CELESTRAK, params=params, timeout=TIMEOUT_S)
        except requests.RequestException as exc:
            last = type(exc).__name__
            continue
        if r.status_code == 200:
            return r.text
        last = f"HTTP {r.status_code}"
        if 400 <= r.status_code < 500 and r.status_code != 429:
            break
    raise FetchFailed(last or "unknown error")


def fetch_one(session: requests.Session, norad: int, expected: str, now: dt.datetime) -> tuple[dict | None, list[str]]:
    """Fetch and validate one satellite: (entry, []) or (None, hard errors).

    Raises FetchFailed when no usable record arrives. Catalogue numbers above
    99 999 are fetched as OMM (JSON), the others as 3-line TLE.
    """
    if norad > 99999:
        try:
            data = json.loads(get(session, {"CATNR": norad, "FORMAT": "JSON"}))
        except ValueError as exc:
            raise FetchFailed(f"invalid JSON ({exc})") from exc
        if not isinstance(data, list) or len(data) != 1:
            raise FetchFailed(f"expected 1 OMM record, got {len(data) if isinstance(data, list) else type(data).__name__}")
        omm = data[0]
        errs = validate_omm(omm, norad, expected)
        if errs:
            return None, errs
        return {"name": omm["OBJECT_NAME"], "omm": omm, "epoch": iso(omm_epoch(omm)),
                "source": "celestrak-omm", "fetched": iso(now)}, []
    text = get(session, {"CATNR": norad, "FORMAT": "TLE"})
    parsed = parse_tle_text(text)
    if len(parsed) != 1:
        raise FetchFailed(f"expected 1 TLE, got {len(parsed)}: {text.strip()[:80]!r}")
    name, l1, l2 = parsed[0]
    errs = validate_tle(name, l1, l2, norad, expected)
    if errs:
        return None, errs
    return {"name": name, "line1": l1, "line2": l2, "epoch": iso(epoch_from_line1(l1)),
            "source": "celestrak", "fetched": iso(now)}, []


def same_elements(a: dict | None, b: dict) -> bool:
    if not a:
        return False
    if "omm" in b:
        return a.get("omm") == b["omm"]
    return a.get("line1") == b["line1"] and a.get("line2") == b["line2"]


def parse_iso(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


@dataclass
class TleFetch:
    tles: dict
    changes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)    # hard: exit code 1
    warnings: list[str] = field(default_factory=list)  # previous elements kept
    failing_since: dict[str, str] = field(default_factory=dict)
    unavailable: bool = False  # CelesTrak stopped answering in the last pass


def fetch_tles(catalogue: dict, old: dict, now: dt.datetime, failing_since: dict | None = None,
               session: requests.Session | None = None) -> TleFetch:
    """Fetch every active catalogue satellite. Failed satellites keep their old entry."""
    if session is None:
        session = requests.Session()
        session.headers["User-Agent"] = USER_AGENT
    res = TleFetch(tles=dict(old))

    wanted: dict[int, str] = {}
    for e in catalogue["entries"]:
        if e.get("status") == "inactive":
            continue
        norad = e.get("norad_id")
        if not isinstance(norad, int):
            if e.get("cospar_id"):
                res.errors.append(f"{e['id']}: no NORAD id; resolve from COSPAR {e['cospar_id']} "
                                  f"({CELESTRAK}?INTDES={e['cospar_id']}&FORMAT=JSON) and add it to the catalogue")
            continue
        wanted[norad] = e["object_name"]

    def run_pass(norads: list[int]) -> dict[int, str]:
        """One pass; returns {norad: reason} for satellites without a usable record."""
        failed: dict[int, str] = {}
        streak = 0
        res.unavailable = False
        for i, norad in enumerate(norads):
            if streak >= BREAKER:
                res.unavailable = True
                for n in norads[i:]:
                    failed[n] = f"not queried after {BREAKER} consecutive failures"
                break
            try:
                entry, errs = fetch_one(session, norad, wanted[norad], now)
            except FetchFailed as exc:
                failed[norad] = str(exc)
                streak += 1
                continue
            except Exception as exc:  # noqa: BLE001 - every failure is reported, none is fatal here
                failed[norad] = f"{type(exc).__name__}: {exc}"
                streak += 1
                continue
            finally:
                time.sleep(REQUEST_PAUSE_S)
            streak = 0
            if errs:
                res.errors.extend(errs)
                continue
            key = str(norad)
            if not same_elements(old.get(key), entry):
                res.tles[key] = entry
                kind = "OMM" if "omm" in entry else "TLE"
                res.changes.append(f"{kind} {entry['name']} ({norad}) epoch {entry['epoch']}")
        return failed

    failed = run_pass(sorted(wanted))
    if failed:
        time.sleep(RETRY_PAUSE_S)
        failed = run_pass(sorted(failed))

    previous = failing_since or {}
    for norad, reason in sorted(failed.items()):
        key = str(norad)
        since = previous.get(key, iso(now))
        res.failing_since[key] = since
        prev = old.get(key)
        hours = (now - parse_iso(since)).total_seconds() / 3600
        if prev is None:
            res.errors.append(f"{norad}: fetch failed and no previous elements exist: {reason}")
        elif hours >= PERSISTENT_FAILURE_H:
            res.errors.append(f"{norad}: fetch failing since {since}: {reason}")
        else:
            res.warnings.append(f"{norad}: fetch failed ({reason}); previous elements kept, epoch {prev['epoch']}")
    res.tles = dict(sorted(res.tles.items(), key=lambda kv: int(kv[0])))
    return res


def prune_history(today: dt.date) -> list[str]:
    removed = []
    cutoff = today - dt.timedelta(days=HISTORY_DAYS)
    for f in sorted(HISTORY.glob("*.json.gz")):
        try:
            d = dt.date.fromisoformat(f.name[:10])
        except ValueError:
            continue
        if d < cutoff:
            f.unlink()
            removed.append(f"pruned history {f.name}")
    return removed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--changes-file", type=Path, help="write the list of changes here")
    args = ap.parse_args(argv)

    now = dt.datetime.now(dt.timezone.utc)
    catalogue = json.loads((DATA / "catalogue.json").read_text(encoding="utf-8"))
    tles_path = DATA / "tles.json"
    old = json.loads(tles_path.read_text(encoding="utf-8")) if tles_path.exists() else {}
    meta_path = DATA / "meta.json"
    meta_old = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    failing_old = meta_old.get("sources", {}).get("celestrak", {}).get("failing_since", {})

    fetched = fetch_tles(catalogue, old, now, failing_old)
    tles, changes, errors, warnings = fetched.tles, fetched.changes, fetched.errors, fetched.warnings
    write_if_changed(tles_path, dump_json(tles))

    day_path = HISTORY / f"{now.date().isoformat()}.json.gz"
    day = json.loads(gzip.decompress(day_path.read_bytes())) if day_path.exists() else {}
    if write_gz_if_changed(day_path, merge_history(day, tles)):
        changes.append(f"history {day_path.name}")
    changes += prune_history(now.date())

    plan_session = requests.Session()
    plan_session.headers["User-Agent"] = USER_AGENT
    plan_changes, plan_errors = esa_plans.update_plans(plan_session, DATA, now)
    changes += plan_changes

    # Probable manoeuvres from the element-set archive.
    if write_if_changed(DATA / "manoeuvres.json", dump_json(orbit_watch.manoeuvres_from_history(HISTORY))):
        changes.append("manoeuvres.json")
    alerts = orbit_watch.catalogue_alerts(catalogue, tles, now)

    # Commercial constellations (members change; failures keep the old file).
    if fetched.unavailable:
        members, member_errors = {}, ["not queried: CelesTrak stopped answering during this run; previous members kept"]
    else:
        members, member_errors = orbit_watch.constellation_members(plan_session, catalogue, now)
    if members:
        old_members = {}
        cpath = DATA / "tles_constellations.json"
        if cpath.exists():
            old_members = json.loads(cpath.read_text(encoding="utf-8"))
        merged = {**old_members, **members}
        if write_if_changed(cpath, json.dumps(merged, separators=(",", ":")) + "\n"):
            counts = ", ".join(f"{k} {len(v['members'])}" for k, v in members.items())
            changes.append(f"constellations: {counts}")

    stale = sorted(
        (int(k) for k, t in tles.items()
         if (now - dt.datetime.fromisoformat(t["epoch"].replace("Z", "+00:00"))).days > STALE_DAYS)
    )
    sources = {
        "celestrak": {"ok": not errors, "errors": errors, "warnings": warnings,
                      "failing_since": fetched.failing_since},
        "esa_plans": {"ok": not plan_errors, "errors": plan_errors},
        "constellations": {"ok": not member_errors, "errors": member_errors},
    }
    if changes or sources != meta_old.get("sources") or stale != meta_old.get("stale_tles") or alerts != meta_old.get("catalogue_alerts"):
        meta = {
            "updated_utc": iso(now) if changes else meta_old.get("updated_utc", iso(now)),
            "catalogue_version": catalogue.get("version"),
            "tle_count": len(tles),
            "stale_tles": stale,
            "catalogue_alerts": alerts,
            "sources": sources,
        }
        if write_if_changed(meta_path, dump_json(meta)) and not changes:
            changes.append("meta.json: source status changed")

    for e in errors:
        print(f"ERROR: {e}", file=sys.stderr)
    for w in warnings:
        print(f"warning (CelesTrak): {w}", file=sys.stderr)
    for c in changes:
        print(c)
    if args.changes_file:
        args.changes_file.write_text("\n".join(changes) + ("\n" if changes else ""), encoding="utf-8")
    for e in plan_errors:
        print(f"warning (ESA plans): {e}", file=sys.stderr)
    for a in alerts:
        print(f"catalogue alert: {a['id']} {a['kind']} {a['detail']}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
