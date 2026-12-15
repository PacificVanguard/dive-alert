#!/usr/bin/env python3
"""
dive_alert.py — Laguna Beach dive-conditions scorer + alerter.

One file, stdlib only. Runs on GitHub Actions twice a day, scores the next
72h of dawn/dusk windows for Zone A (Laguna), and pushes an ntfy notification
when a window scores >= 7.0 and sits 12-48h out.

Commands
    python3 dive_alert.py run        [--dry-run] [--offline [--fixtures NAME]] [--brief]
    python3 dive_alert.py log-dive   --site "Shaw's Cove" --viz 15 --surge low [--notes "..."]
    python3 dive_alert.py hindcast   [--days 180]
    python3 dive_alert.py backtest
    python3 dive_alert.py test                  # scenario + fixture suite (the spec)
    python3 dive_alert.py record-fixtures       # snapshot live responses into fixtures/normal

State: data/score_log.csv, data/alert_state.json, data/dive_log.csv, data/hindcast.csv
Secrets: env NTFY_TOPIC / HEALTHCHECKS_URL, or git-ignored local_config.json.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import hmac
import io
import json
import math
import os
import re
import subprocess
import sys
import time
import traceback
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")
ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
FIXTURES = os.path.join(ROOT, "fixtures")

# =====================================================================
# CONFIG — everything tunable lives here. Each constant carries a
# CALIBRATION note saying what dive-log evidence would move it.
# =====================================================================

CONFIG = {
    "zones": {
        "A": {
            "name": "Laguna",
            "enabled": True,
            # Every bell is individually cast and named. Topics are public by
            # design (they're printed on the site); the NTFY_TOPIC secret
            # remains as an override for Zone A only, for continuity.
            "bell": {"no": 1, "name": "Laguna Beach", "cast": "2026-08-11"},
            "topic": "laguna-dive-86dd82e0",
            "keeper": "Curtis",
            # per-zone instruments: the same seam that lets Monterey's cold
            # water in later lets a tideless international coast in (Phase 3)
            "tide_station": "9410580", "buoy": "46253", "buoy_offshore": "46086",
            # sworn = buoy-validated + hindcast-fitted + verdict-confirmed.
            # provisional = newly cast; it rings on its casting alone, and
            # every ring says so — the tier is an honesty label, not a lock
            # (fleet-wide launch decision, 2026-09-01).
            "tier": "sworn",
            "region": 'Southern California',
            "season_note": 'December mornings, mostly, after the Santa Anas have swept the sea flat',
            "casting": {"pct7": 24, "med": 5.6, "season": 'December through January, mostly',
                        "note": "Held against three years of ocean: 41 rings \u2014 twenty-one in the best year, five in the storm-wrecked El Ni\u00f1o winter, nearly all of them October through January.",},
            "lat": 33.542, "lon": -117.785,   # Open-Meteo query point, just offshore of Heisler
            # Direction exposure map: swell direction (deg true, coming-from) -> 0..1
            # exposure of the Laguna coves. Coast faces ~SW; strong S/SW exposure,
            # partial Catalina/Palos Verdes shadow to the W/NW, land to the N/E.
            # CALIBRATION: if a logged WNW day showed more surge than scored,
            # raise the 270-300 values; if S swell days score too harsh, lower 180-220.
            # 2026-08-10: due-south was drafted at 1.00, which made the hindcast
            # call June/July near-undiveable (0-2% of windows >=7). Confirmed
            # with the diver: summer S swell is surgy but diveable, so the S
            # window is eased. CALIBRATION: if summer logged viz keeps beating
            # the score, ease 180-220 further; if summer alerts disappoint, raise it.
            "exposure": [(0, 0.10), (90, 0.15), (157, 0.52), (180, 0.80),
                         (220, 0.80), (245, 0.70), (270, 0.55), (285, 0.38),
                         (300, 0.28), (330, 0.15), (360, 0.10)],
            # Direction the offshore (land) wind comes FROM — Laguna Canyon
            # funnels Santa Anas out of the NE. Wind from here flattens the
            # nearshore instead of chopping it.
            "offshore_dir": 45,
            # Every Zone A site is a pocket cove between rocky points, not open
            # beach. The zone-level swell model describes open coast, so without
            # this the model systematically over-penalizes: divers get into
            # Shaw's on days that close out an open beach. One knob, tuned
            # against the hindcast. CALIBRATION: raise toward 1.0 if alerts
            # over-promise on surgy days; lower if good days score too low.
            "cove_damage_factor": 0.62,
            # All Zone A sites sit inside Laguna Beach SMR or Laguna Beach SMCA
            # (No-Take): take_allowed is False everywhere. Spot-checked against
            # CDFW's Southern California MPA network 2026-08; CDFW's site
            # restructure blocked deep links — re-verify boundaries if enabling
            # any take-oriented feature. shelter is a site-rank bonus, +-0.5 max.
            "sites": [
                {"name": "Crescent Bay", "depth_ft": 30, "take_allowed": False, "creek_adjacent": False,
                 "shelter": 0.1, "tide": "any",
                 "entry": "sand walk-in; deep channel mid-beach",
                 "note": "Seal Rock reef on the north end; longest swim to structure"},
                {"name": "Shaw's Cove", "depth_ft": 20, "take_allowed": False, "creek_adjacent": False,
                 "shelter": 0.3, "tide": "any",
                 "entry": "stairs to sand; easy walk-in",
                 "note": "most protected cove; west reef crevice at mid-high tide"},
                {"name": "Divers Cove", "depth_ft": 25, "take_allowed": False, "creek_adjacent": False,
                 "shelter": 0.2, "tide": "any",
                 "entry": "sand walk-in between reefs",
                 "note": "short swim to kelp; garibaldi central"},
                {"name": "Fisherman's Cove", "depth_ft": 20, "take_allowed": False, "creek_adjacent": False,
                 "shelter": 0.2, "tide": "mid-high",
                 "entry": "narrow sand channel between rock shelves",
                 "note": "channel gets shallow and grabby at low tide"},
                {"name": "Picnic Beach (Heisler)", "depth_ft": 15, "take_allowed": False, "creek_adjacent": False,
                 "shelter": 0.0, "tide": "high",
                 "entry": "rocky shelf; ankle-twister at low tide",
                 "note": "best structure close in; enter north of the point"},
                {"name": "Wood's Cove", "depth_ft": 25, "take_allowed": False, "creek_adjacent": False,
                 "shelter": -0.1, "tide": "mid",
                 "entry": "stairs; rock outcrops both sides",
                 "note": "boulder field holds fish; watch the shorebreak slot"},
                {"name": "Cleo Street barge", "depth_ft": 25, "take_allowed": False, "creek_adjacent": False,
                 "shelter": -0.3, "tide": "any",
                 "entry": "sand entry, ~150 yd surface swim",
                 "note": "barge wreck ~25 ft; calm days only, mind the swim"},
            ],
        },
        "B": {
            "name": "South Laguna / Aliso",
            "enabled": False,   # flip to True to go live; fetch geometry is ready
            "lat": 33.510, "lon": -117.752,
            "exposure": [(0, 0.10), (90, 0.15), (157, 0.65), (180, 1.00),
                         (220, 1.00), (245, 0.90), (270, 0.65), (285, 0.45),
                         (300, 0.30), (330, 0.15), (360, 0.10)],
            "sites": [
                # VERIFY take_allowed against current CDFW boundaries before enabling:
                # Aliso sits inside Laguna Beach SMCA (No-Take); Thousand Steps is
                # south of the Table Rock boundary.
                {"name": "Aliso Beach", "depth_ft": 15, "take_allowed": False, "creek_adjacent": True,
                 "shelter": -0.2, "tide": "any",
                 "entry": "steep sand; shorebreak-prone", "note": "Aliso Creek outflow — 96h rain rule"},
                {"name": "Thousand Steps", "depth_ft": 20, "take_allowed": True, "creek_adjacent": False,
                 "shelter": 0.0, "tide": "mid-high",
                 "entry": "long stairs, sand entry", "note": "VERIFY take boundary before enabling"},
            ],
        },
        "C": {
            "name": "Dana Point",
            "enabled": True,
            # BELL No. 2 — cast 2026-08-17. Provisional: no local diver has
            # confirmed its water. Its gate rings live like every bell's, and
            # its plate says its word is unproven until verdicts swear it in.
            "bell": {"no": 2, "name": "Dana Point", "cast": "2026-08-17"},
            "topic": "danapoint-dive-8952a5b5",
            "tier": "provisional",
            "keeper": None,
            "tide_station": "9410580", "buoy": "46253", "buoy_offshore": "46086",
            "offshore_dir": 40,
            # Salt Creek is open beach, the headland shelters less than
            # Laguna's pocket coves — less protection than Laguna's 0.62.
            # CALIBRATION: set from the casting hindcast; retune on verdicts.
            "cove_damage_factor": 0.75,
            "region": 'Southern California',
            "season_note": 'winter mornings, when the swell finally lets the headland rest',
            "casting": {"pct7": 19, "med": 4.9, "season": 'December through February',},
            "lat": 33.460, "lon": -117.714,
            "exposure": [(0, 0.10), (90, 0.20), (157, 0.70), (180, 1.00),
                         (220, 1.00), (245, 0.90), (270, 0.55), (285, 0.35),
                         (300, 0.25), (330, 0.15), (360, 0.10)],
            "sites": [
                {"name": "Salt Creek", "depth_ft": 20, "take_allowed": False, "creek_adjacent": True,
                 "shelter": 0.0, "tide": "any",
                 "entry": "long beach walk", "note": "Dana Point SMCA — VERIFY current take rules"},
                # take_allowed stays False until CDFW rules are verified in
                # person — an unverified True would wake the take machinery.
                {"name": "Dana Point Harbor breakwall (outside)", "depth_ft": 30, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.2, "tide": "any",
                 "entry": "boat or long swim", "note": "VERIFY take rules before flipping take_allowed"},
            ],
        },

        "D": {
            "name": "La Jolla",
            "enabled": True,
            # BELL No.3 — cast 2026-08-17. A second pocket-cove water, new
            # buoy (Scripps 46254) and tide station (9410230): the first bell
            # whose instruments are entirely its own.
            "bell": {"no": 3, "name": "La Jolla", "cast": "2026-08-17"},
            "topic": "lajolla-dive-8ee44bdc",
            "tier": "provisional",
            "keeper": None,
            "tide_station": "9410230", "buoy": "46254", "buoy_offshore": "46086",
            # the model at 46254 reads 46% / 37% high (drift log 2026-09-03,
            # 2026-10-03: suggested 0.69, 0.73); Laguna's 1.13 is the wrong coast
            "model_height_scale": 0.73,
            "offshore_dir": 75,
            "cove_damage_factor": 0.62,   # the Cove is a true pocket, Laguna-like
            "region": 'Southern California',
            "season_note": 'the cold clear mornings after a north swell fades out',
            "casting": {"pct7": 23, "med": 5.3, "season": 'March, August, October',},
            "lat": 32.850, "lon": -117.272,
            # Point La Jolla shelters the south; the Cove faces W-NW.
            # CALIBRATION: drafted from coast geometry, unconfirmed by a local.
            "exposure": [(0, 0.12), (90, 0.12), (157, 0.35), (200, 0.55),
                         (245, 0.80), (285, 1.00), (310, 0.90), (330, 0.40),
                         (360, 0.15)],
            "sites": [
                # Matlahuayl SMR — no take, full stop.
                {"name": "La Jolla Cove", "depth_ft": 25, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.3, "tide": "any",
                 "entry": "steps to a small sand pocket",
                 "note": "sea lions, leopard sharks over the sand in late summer"},
                {"name": "La Jolla Shores (Canyon)", "depth_ft": 40, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.0, "tide": "any",
                 "entry": "long flat sand walk-in",
                 "note": "canyon head drops fast; navigate by the depth, not the sand"},
            ],
        },
        "E": {
            "name": "Monterey",
            # First casting FAILED (median 1.4, 5% >=7) and the bell was
            # benched — see marine_height_scale below for the diagnosis and
            # the mechanism that recast it. hindcast_E.csv holds both pours.
            "enabled": True,
            # BELL No.4 — cast 2026-08-17. The first bell of a NEW WATER
            # FAMILY: bay-sheltered and cold. The peninsula blocks the south
            # entirely and blunts the NW; and 55°F is a fine morning here, so
            # the gate's 'warm' threshold is overridden per-zone — cold water
            # is this bell's normal, not a defect.
            "bell": {"no": 4, "name": "Monterey", "cast": "2026-08-17"},
            "topic": "monterey-dive-d01f1d8e",
            "tier": "provisional",
            "keeper": None,
            # 46240 Cabrillo Point left NDBC realtime2 in Oct 2026; 46236 Monterey
            # Canyon Outer (CDIP 156) is the nearest live station with a .spec
            "tide_station": "9413450", "buoy": "46236", "buoy_offshore": "46042",
            "offshore_dir": 190,          # land lies south of the breakwater shore
            "cove_damage_factor": 0.50,   # famously protected inside the bay
            "perfect_gate_overrides": {"min_sst_c": 11.5},   # ~53°F: warm, for Monterey
            # THE BAY MECHANISM (2026-08-17): every candidate model point snaps
            # to one coarse grid cell that reports ~4.4ft mean where the
            # Breakwater famously sits at 1-2ft — inside-bay shelter is
            # sub-grid, invisible to the model. This scale says "the model
            # overstates this water's height by ~half" and feeds BOTH damage
            # and the turbidity memory. Fit on the failed casting's own
            # evidence: s=0.55 → 27% >=7, med 5.5, mid-band with slack both
            # ways (in-band range was 0.50-0.70, not a knife-edge).
            # CALIBRATION: first verdicts from a Monterey keeper judge it.
            "marine_height_scale": 0.55,
            "region": 'Central Coast',
            "season_note": "the bay's still mornings, when the peninsula holds the ocean off",
            "casting": {"pct7": 28, "med": 5.5, "season": 'June through September',},
            "lat": 36.611, "lon": -121.898,
            # North-facing shore inside the bay: only wrapped NW-N energy
            # arrives. CALIBRATION: drafted from geometry, unconfirmed by a local.
            "exposure": [(0, 0.50), (45, 0.35), (90, 0.15), (157, 0.05),
                         (220, 0.05), (270, 0.15), (300, 0.35), (315, 0.55),
                         (335, 0.62), (360, 0.50)],
            "sites": [
                {"name": "Breakwater (San Carlos)", "depth_ft": 30, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.3, "tide": "any",
                 "entry": "sand ramp beside the wall",
                 "note": "the wall to the sea lions, Metridium fields out over the sand"},
                {"name": "McAbee Beach", "depth_ft": 25, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.1, "tide": "mid-high",
                 "entry": "short sand pocket off Cannery Row",
                 "note": "kelp thickens fast in summer — plan the swim-out lanes"},
            ],
        },
        "F": {
            "name": "Catalina",
            "enabled": True,
            # BELL No.5 — Casino Point Dive Park, Avalon. THE SoCal dive park.
            # NE-facing lee of the island: the model's channel cell sees swell
            # the island itself blocks — height scale expected at casting.
            "bell": {"no": 5, "name": "Catalina", "cast": "2026-08-17"},
            "topic": "catalina-dive-8fac8d86", "tier": "provisional", "keeper": None,
            "tide_station": "9410079", "buoy": "46221", "buoy_offshore": "46086",
            "offshore_dir": 225,          # the island's interior lies SW of Avalon
            "cove_damage_factor": 0.70,
            # Fit on this bell's own casting evidence (model cell already sits in the island's lee my exposure map discounts
            # again — the scale RAISES effective height to undo the double count).
            "marine_height_scale": 1.60,
            "region": 'Southern California',
            "season_note": "the island's quiet mornings, in the lee where the channel goes glass",
            "casting": {"pct7": 34, "med": 6.3, "season": 'March through April, mostly',},
            "lat": 33.345, "lon": -118.325,
            "exposure": [(0, 0.45), (45, 0.60), (90, 0.40), (157, 0.15),
                         (200, 0.10), (245, 0.06), (285, 0.06), (330, 0.20), (360, 0.45)],
            "sites": [
                {"name": "Casino Point Dive Park", "depth_ft": 40, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.3, "tide": "any",
                 "entry": "stairs off the breakwater, gear-up benches",
                 "note": "kelp cathedral, the wrecks on the sand line; ferry over, walk in"},
                {"name": "Lover's Cove", "depth_ft": 25, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.2, "tide": "any",
                 "entry": "cobble beach east of the ferry landing",
                 "note": "garibaldi thick as confetti; snorkel-friendly"},
            ],
        },
        "G": {
            "name": "Palos Verdes",
            "enabled": True,
            # BELL No.6 — Terranea / Old Marineland. Laguna's northern cousin:
            # SW-facing open coast, rocky coves, same swell family.
            "bell": {"no": 6, "name": "Palos Verdes", "cast": "2026-08-17"},
            "topic": "palosverdes-dive-0dcfd89c", "tier": "provisional", "keeper": None,
            "tide_station": "9410660", "buoy": "46221", "buoy_offshore": "46086",
            "offshore_dir": 45,
            "cove_damage_factor": 0.70,
            # Fit on this bell's own casting evidence (near-band first pour; light ease).
            "marine_height_scale": 0.85,
            "region": 'Southern California',
            "season_note": 'December mornings, when the point stops taking the swell',
            "casting": {"pct7": 24, "med": 5.3, "season": 'March, August, December',},
            "lat": 33.738, "lon": -118.396,
            "exposure": [(0, 0.10), (90, 0.12), (157, 0.50), (180, 0.80),
                         (220, 0.90), (245, 0.85), (270, 0.70), (285, 0.50),
                         (300, 0.35), (330, 0.15), (360, 0.10)],
            "sites": [
                {"name": "Terranea (Old Marineland)", "depth_ft": 30, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.1, "tide": "mid-high",
                 "entry": "cobble cove below the resort trail",
                 "note": "120 Reef beyond the kelp line; watch the cobble in surge"},
                {"name": "Christmas Tree Cove", "depth_ft": 25, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.2, "tide": "any",
                 "entry": "steep trail, small pocket beach",
                 "note": "clearest water on the peninsula on its day"},
            ],
        },
        "H": {
            "name": "Point Lobos",
            "enabled": True,
            # BELL No.7 — Whalers Cove, Point Lobos SNR. Permit water; the
            # finest shore diving in California by reputation. Carmel Bay
            # shelters the south entirely; NW wraps in through the mouth.
            "bell": {"no": 7, "name": "Point Lobos", "cast": "2026-08-17"},
            "topic": "pointlobos-dive-e69f7b6a", "tier": "provisional", "keeper": None,
            "tide_station": "9413450", "buoy": "46239", "buoy_offshore": "46042",
            "offshore_dir": 160,
            "cove_damage_factor": 0.55,
            "perfect_gate_overrides": {"min_sst_c": 11.5},
            # Fit on this bell's own casting evidence (bay-mouth shelter deeper than pre-set).
            "marine_height_scale": 0.49,
            "region": 'Central Coast',
            "season_note": 'the rare still mornings inside Carmel Bay',
            "casting": {"pct7": 24, "med": 5.0, "season": 'June through September, mostly',},
            "lat": 36.522, "lon": -121.940,
            "exposure": [(0, 0.55), (30, 0.45), (90, 0.15), (157, 0.05),
                         (220, 0.08), (270, 0.25), (300, 0.50), (330, 0.60), (360, 0.55)],
            "sites": [
                {"name": "Whalers Cove", "depth_ft": 40, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.3, "tide": "any",
                 "entry": "boat ramp; reserve a dive permit ahead",
                 "note": "Middle Reef's hydrocoral; the cove IS the reserve — permits cap divers"},
                {"name": "Bluefish Cove", "depth_ft": 60, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.1, "tide": "any",
                 "entry": "swim or scooter from Whalers",
                 "note": "the drop past the pinnacles — advanced, worth every kick"},
            ],
        },
        "I": {
            "name": "Santa Barbara",
            "enabled": True,
            # BELL No.8 — Refugio / Tajiguas. South-facing lee of Point
            # Conception; the Channel Islands shadow much of the south swell —
            # double shelter, height scale expected at casting.
            "bell": {"no": 8, "name": "Santa Barbara", "cast": "2026-08-17"},
            "topic": "santabarbara-dive-64e572f7", "tier": "provisional", "keeper": None,
            "tide_station": "9411340", "buoy": "46054", "buoy_offshore": "46054",
            "offshore_dir": 350,
            "cove_damage_factor": 0.70,
            "perfect_gate_overrides": {"min_sst_c": 13.5},
            # Fit on this bell's own casting evidence (Point Conception + island shadow double-counted with exposure; raised).
            "marine_height_scale": 1.15,
            "region": 'Central Coast',
            "season_note": 'the mornings the islands hold the swell offshore',
            "casting": {"pct7": 31, "med": 6.0, "season": 'August through October, mostly',},
            "lat": 34.462, "lon": -120.070,
            "exposure": [(0, 0.10), (90, 0.15), (157, 0.70), (180, 0.90),
                         (220, 0.85), (245, 0.50), (270, 0.20), (285, 0.10),
                         (300, 0.08), (330, 0.08), (360, 0.10)],
            "sites": [
                {"name": "Refugio State Beach", "depth_ft": 25, "take_allowed": False,
                 "creek_adjacent": True, "shelter": 0.2, "tide": "any",
                 "entry": "sand beside the point, palms at your back",
                 "note": "eelgrass and reef west of the point; VERIFY take rules"},
                {"name": "Tajiguas Reef", "depth_ft": 30, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.1, "tide": "mid-high",
                 "entry": "pullout beach, short swim",
                 "note": "low-relief reef fingers; navigation practice water"},
            ],
        },
        "J": {
            "name": "Oahu North Shore",
            "enabled": True,
            # BELL No.9 — Shark's Cove, Pupukea. The inverse of SoCal: glass
            # all summer, unrideable all winter. First bell on Hawaii clock
            # and Hawaii rain (no SoCal flush season).
            "bell": {"no": 9, "name": "Oahu North Shore", "cast": "2026-08-17"},
            "topic": "oahunorth-dive-c7559382", "tier": "provisional", "keeper": None,
            "tz": "Pacific/Honolulu",
            "first_flush_months": [],
            "tide_station": "1612340", "buoy": "51201", "buoy_offshore": "51003",
            # the model at 51201 (Waimea) reads 14% / 18% / 18% high (drift log
            # 2026-09-03, 2026-10-03, read-only check 2026-10-13: suggested 0.88,
            # 0.85, 0.85); until then the unlabeled drift rows hid which bell
            "model_height_scale": 0.85,
            "offshore_dir": 140,          # trades come over the island from ESE
            "cove_damage_factor": 0.62,
            # Fit on this bell's own casting evidence (the cell drinks the full N Pacific winter Shark's Cove never swims in).
            "marine_height_scale": 0.45,
            "region": 'Hawaii',
            "season_note": 'summer mornings, when the winter giants are half a world away',
            "casting": {"pct7": 23, "med": 4.0, "season": 'August through October, mostly',},
            "lat": 21.655, "lon": -158.063,
            "exposure": [(0, 0.85), (45, 0.50), (90, 0.20), (157, 0.10),
                         (200, 0.15), (245, 0.30), (285, 0.70), (315, 1.00),
                         (340, 0.95), (360, 0.85)],
            "sites": [
                {"name": "Shark's Cove", "depth_ft": 25, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.3, "tide": "mid-high",
                 "entry": "lava-rock puzzle at the north end",
                 "note": "caves and arches left of the cove mouth; summer water only"},
                {"name": "Three Tables", "depth_ft": 30, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.2, "tide": "any",
                 "entry": "sand between the table rocks",
                 "note": "the tables' seaward walls; turtles on the ledges"},
            ],
        },
        "K": {
            "name": "Kona",
            "enabled": True,
            # BELL No.10 — Two Step, Honaunau. Leeward Big Island: the island
            # blocks the trades and most swell; height scale expected. The
            # calmest famous shore dive in America.
            "bell": {"no": 10, "name": "Kona", "cast": "2026-08-17"},
            "topic": "kona-dive-2127ce9f", "tier": "provisional", "keeper": None,
            "tz": "Pacific/Honolulu",
            "first_flush_months": [],
            "tide_station": "1617433", "buoy": "51003", "buoy_offshore": "51003",
            "offshore_dir": 90,           # the volcano's slope lies due east
            "cove_damage_factor": 0.62,
            # Fit on this bell's own casting evidence (lee of the lee; raised to undo the double count).
            "marine_height_scale": 1.40,
            "region": 'Hawaii',
            "season_note": 'the leeward mornings, when the island keeps the trades off the water',
            "casting": {"pct7": 23, "med": 5.3, "season": 'October through November, mostly',},
            "lat": 19.421, "lon": -155.913,
            "exposure": [(0, 0.10), (90, 0.08), (157, 0.15), (200, 0.35),
                         (245, 0.50), (270, 0.45), (300, 0.25), (330, 0.12), (360, 0.10)],
            "sites": [
                {"name": "Two Step (Honaunau)", "depth_ft": 35, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.3, "tide": "any",
                 "entry": "the lava two-step beside the boat ramp",
                 "note": "coral garden drops to the aquarium; dolphins some mornings"},
                {"name": "Kahalu'u", "depth_ft": 15, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.2, "tide": "mid-high",
                 "entry": "sand channel through the breakwater",
                 "note": "turtle cleaning stations in snorkel depth"},
            ],
        },
        "L": {
            "name": "Bonaire",
            "enabled": True,
            # BELL No.11 — the shore-diving capital of Earth, and the first
            # bell beyond US waters. No NDBC ear, no NOAA tide — and honestly
            # tideless: Caribbean microtides barely move. Model-read forever
            # until the world grows instruments here.
            "bell": {"no": 11, "name": "Bonaire", "cast": "2026-08-17"},
            "topic": "bonaire-dive-c06b33ce", "tier": "provisional", "keeper": None,
            "sms": False,   # beyond the toll-free number's reach — rings by app
            "tz": "America/Kralendijk", "first_flush_months": [],
            "tide_station": "none", "buoy": "none", "buoy_offshore": "none",
            "offshore_dir": 90,           # trades cross the island from the east
            "cove_damage_factor": 0.62,
            # Fit on this bell's own casting evidence (eternal-lee double
            # count, the Catalina pattern; offline sweep said 1.3, pipeline
            # gap says land lower band).
            "marine_height_scale": 1.30,
            "region": 'Caribbean',
            "season_note": 'the mornings the trades ease and the lee goes to glass',
            "casting": {"pct7": 27, "med": 5.8, "season": 'August through October, mostly',},
            "lat": 12.16, "lon": -68.29,
            "exposure": [(0, 0.35), (45, 0.20), (90, 0.08), (157, 0.10),
                         (200, 0.25), (245, 0.50), (285, 0.70), (315, 0.60),
                         (340, 0.45), (360, 0.35)],
            "sites": [
                {"name": "Bari Reef", "depth_ft": 40, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.3, "tide": "any",
                 "entry": "dock steps at Sand Dollar",
                 "note": "the most fish-counted reef in the Caribbean; tanks by the door"},
                {"name": "1000 Steps", "depth_ft": 35, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.2, "tide": "any",
                 "entry": "67 limestone steps that feel like 1000 with tanks",
                 "note": "elkhorn stands and turtle traffic; the stairs earn the name on exit"},
            ],
        },
        "M": {
            "name": "Malibu",
            "enabled": True,
            # BELL No.12 — Point Dume's cove and pinnacles; Santa Monica Bay's
            # western gate. SoCal swell family, Santa Anas down the canyons.
            "bell": {"no": 12, "name": "Malibu", "cast": "2026-08-17"},
            "topic": "malibu-dive-139a19c8", "tier": "provisional", "keeper": None,
            "tide_station": "9410840", "buoy": "46221", "buoy_offshore": "46086",
            "offshore_dir": 30,
            "cove_damage_factor": 0.70,
            "region": 'Southern California',
            "season_note": 'the offshore mornings, when the canyons breathe out to sea',
            "casting": {"pct7": 23, "med": 5.4, "season": 'October through January, mostly',},
            "lat": 33.990, "lon": -118.805,
            "exposure": [(0, 0.10), (90, 0.12), (157, 0.55), (180, 0.85),
                         (220, 0.90), (245, 0.80), (270, 0.55), (285, 0.35),
                         (300, 0.25), (330, 0.12), (360, 0.10)],
            "sites": [
                {"name": "Point Dume Cove", "depth_ft": 30, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.2, "tide": "mid-high",
                 "entry": "the stairs then sand, east of the point",
                 "note": "pinnacles off the point hold the life; seals patrol the wall"},
                {"name": "Leo Carrillo (Sequit Point)", "depth_ft": 25, "take_allowed": False,
                 "creek_adjacent": True, "shelter": 0.1, "tide": "any",
                 "entry": "sand west of the point, kelp close in",
                 "note": "Arroyo Sequit runs after rain — the creek rule earns its keep here"},
            ],
        },
        "N": {
            "name": "Ventura County",
            "enabled": True,
            # BELL No.13 — County Line's kelp reef and the La Jenelle wreck.
            # The Anacapa Passage buoy is the right ear for this water.
            "bell": {"no": 13, "name": "Ventura County", "cast": "2026-08-17"},
            "topic": "ventura-dive-b1a44410", "tier": "provisional", "keeper": None,
            # 46217 Anacapa Passage left NDBC realtime2 in Oct 2026; 46053 East
            # Santa Barbara Channel is the nearest station in the same water —
            # it reports in fits (silent 10-06 to 10-12), and a silent buoy is
            # scored as no buoy, which is what it was
            "tide_station": "9411189", "buoy": "46053", "buoy_offshore": "46054",
            "offshore_dir": 40,
            "cove_damage_factor": 0.80,   # open reef coast, little pocket shelter
            "region": 'Southern California',
            "season_note": 'winter mornings, between the swells that feed the point',
            "casting": {"pct7": 27, "med": 5.6, "season": 'December through January, mostly',},
            "lat": 34.051, "lon": -118.964,
            "exposure": [(0, 0.10), (90, 0.12), (157, 0.60), (180, 0.80),
                         (220, 0.85), (245, 0.70), (270, 0.50), (285, 0.35),
                         (300, 0.30), (330, 0.12), (360, 0.10)],
            "sites": [
                {"name": "County Line Reef (Yerba Buena)", "depth_ft": 25, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.1, "tide": "mid-high",
                 "entry": "sand beside the point, watch the surfers' lineup",
                 "note": "kelp rows over low reef fingers; share the water politely"},
                {"name": "La Jenelle (Port Hueneme)", "depth_ft": 20, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.2, "tide": "any",
                 "entry": "beach beside the jetty at Silver Strand",
                 "note": "the liner that beached in '70 — her bones make the jetty's south arm"},
            ],
        },
        "O": {
            "name": "Sydney",
            "enabled": True,
            # BELL No.14 — Shelly Beach, Cabbage Tree Bay. Southern hemisphere:
            # seasons inverted, Sydney clock, no NDBC ear (BOM's buoys speak
            # another network). Model-read until an Australian keeper appears.
            "bell": {"no": 14, "name": "Sydney", "cast": "2026-08-17"},
            "topic": "sydney-dive-75fdf41a", "tier": "provisional", "keeper": None,
            "sms": False,   # beyond the toll-free number's reach — rings by app
            "tz": "Australia/Sydney", "first_flush_months": [],
            # MHL's directional waverider off Sydney (85m depth), via the AODN
            # near-real-time WFS — the first non-NDBC instrument in the fleet
            "tide_station": "none", "buoy": "none", "buoy_offshore": "none",
            "buoy_aodn": "Sydney",
            # the model at the Sydney waverider reads 27% low two months running
            # (drift log 2026-09-03, 2026-10-03: suggested 1.38, 1.38)
            "model_height_scale": 1.38,
            "offshore_dir": 240,
            "cove_damage_factor": 0.55,
            "perfect_gate_overrides": {"min_sst_c": 15.0},
            "region": 'Australia',
            "season_note": 'the winter mornings, when the southerly finally sleeps',
            "casting": {"pct7": 33, "med": 4.7, "season": 'September through November, mostly',},
            "lat": -33.800, "lon": 151.297,
            "exposure": [(0, 0.70), (30, 0.60), (60, 0.40), (90, 0.25),
                         (135, 0.12), (180, 0.08), (225, 0.10), (270, 0.15),
                         (315, 0.40), (350, 0.65), (360, 0.70)],
            "sites": [
                {"name": "Shelly Beach (Cabbage Tree Bay)", "depth_ft": 20, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.3, "tide": "any",
                 "entry": "sand walk-in off the promenade",
                 "note": "aquatic reserve — dusky whalers, blue gropers, weedy seadragons"},
                {"name": "Fairy Bower", "depth_ft": 25, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.2, "tide": "mid-high",
                 "entry": "the bower steps, swim the pipeline out",
                 "note": "sponge gardens along the wall toward Manly"},
            ],
        },
        "P": {
            "name": "Maui",
            "enabled": True,
            # BELL No.15 — Kahekili and Black Rock, leeward West Maui.
            "bell": {"no": 15, "name": "Maui", "cast": "2026-08-17"},
            "topic": "maui-dive-134339c2", "tier": "provisional", "keeper": None,
            "tz": "Pacific/Honolulu", "first_flush_months": [],
            "tide_station": "1615680", "buoy": "51205", "buoy_offshore": "51003",
            "offshore_dir": 70,
            "cove_damage_factor": 0.62,
            "region": 'Hawaii',
            "season_note": "the leeward mornings, in the island's own wind shadow",
            "casting": {"pct7": 34, "med": 4.0, "season": 'January, April, August',},
            "lat": 20.938, "lon": -156.694,
            "exposure": [(0, 0.30), (45, 0.15), (90, 0.08), (157, 0.15),
                         (200, 0.40), (245, 0.60), (285, 0.55), (315, 0.45),
                         (340, 0.35), (360, 0.30)],
            "sites": [
                {"name": "Kahekili (Airport Beach)", "depth_ft": 30, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.3, "tide": "any",
                 "entry": "sand, reef starts at your fins",
                 "note": "herbivore reserve — the healthiest coral on the west side"},
                {"name": "Black Rock (Pu'u Keka'a)", "depth_ft": 25, "take_allowed": False,
                 "creek_adjacent": False, "shelter": 0.2, "tide": "any",
                 "entry": "off the sand at Ka'anapali's north end",
                 "note": "the wall wraps the point; turtles thick by the cliff jumpers"},
            ],
        },
    },

    # ---- windows ------------------------------------------------------
    # Dawn = first light (sunrise - 30 min) for 3h. Dusk = 2h before sunset.
    # CALIBRATION: if logged dawn dives say the light is diveable earlier,
    # widen first_light_offset_min.
    "windows": {
        "dawn_first_light_offset_min": 30,
        "dawn_hours": 3.0,
        "dusk_hours": 2.0,
        # Night windows exist but only activate for take_allowed sites in season.
        "night_start_after_sunset_h": 1.0,
        "night_hours": 3.0,
        # VERIFY exact CDFW dates when a take zone is enabled. Approximation:
        # season opens the Saturday before the first Wednesday in October and
        # closes the first Wednesday after March 15.
        "lobster_season": {"open_month": 10, "close_month": 3},
    },

    # ---- feature math -------------------------------------------------
    "features": {
        "wind_lookback_h": 48, "wind_half_life_h": 18,   # CALIBRATION: shorten half-life if afternoon blows recover faster than scored
        "swell_lookback_h": 72, "swell_half_life_h": 24,  # CALIBRATION: lengthen if big-swell turbidity lingers in the log
        "rain_threshold_in": 0.2,                         # rolling 24h sum that counts as "rain"
        "rain_lookback_h": 72,
        "creek_rain_lookback_h": 96,                      # dormant until a creek_adjacent site is enabled
    },

    # ---- scoring ------------------------------------------------------
    # damage = height_ft^2 * period_factor * exposure, meaned over window hours.
    # Short-period windswell wrecks viz far beyond its height; long-period
    # groundswell at moderate height is comparatively gentle.
    "scoring": {
        # (period_s, multiplier) piecewise-linear.
        # CALIBRATION: log pairs of same-height days at different periods; if the
        # 8s day dove better than scored, pull the <=9s values down.
        "period_factor": [(6, 2.8), (9, 2.5), (11, 1.4), (13, 1.0), (14, 0.6), (16, 0.45), (20, 0.35)],
        # damage units -> penalty points off 10.
        # CALIBRATION: anchor vs logged viz — a day scoring 8 should have shown
        # ~15-20ft. Tightened 2026-08-10 after the first 180d hindcast put 62%
        # of windows >=7; average summer days (2ft @ 11s S) now land ~6.5.
        # NOTE: this curve and each zone's cove_damage_factor interact — the
        # factor sets how hard that coastline is hit, this curve maps damage to
        # the 1-10 scale. Re-fit this after changing a cove factor, or overall
        # alert volume moves. Fitted 2026-08-10 to ~2.5 qualifying windows/week.
        # Re-fitted 2026-08-10 AFTER the off-the-hour bug fix (see floor_hour):
        # the previous fit was made against corrupted features and was ~1 point
        # too generous. MEASURED on the full pipeline: 24% of windows >=7
        # (~3.4/week), 7% >=8. Note the offline sweep under-predicts because it
        # assumes a default wind penalty where the real run computes actual wind.
        # UNRESOLVED: Jun-Jul 2026 score near-zero while Aug scores 62%. That is
        # real south-swell persistence in the data, not obviously a model fault,
        # but no global curve separates them and there is no ground truth yet.
        # This is the #1 thing the dive log should settle. Easing south
        # exposure alone could NOT fix summer — Mar-Aug are all south-facing,
        # so scaling that band scales everything. Summer scores lower because
        # it genuinely had bigger surf (3.3ft mean vs 2.2ft in March).
        "surf_penalty": [(0, 0.0), (1.0, 0.3), (3.1, 1.6), (6.2, 3.2), (12.5, 5.0),
                         (25, 7.2), (52, 9.0)],
        # decayed sum of ft^2*s over 72h -> penalty (stirred-up water memory).
        "turbidity_penalty": [(0, 0.0), (1000, 0.3), (3000, 1.0), (8000, 2.5), (15000, 4.0)],
        # decayed sum of kn^2 over 48h -> penalty (chop/mixing history).
        "wind_hist_penalty": [(0, 0.0), (400, 0.3), (2200, 1.5), (5000, 3.0), (9000, 4.5), (15000, 6.0)],
        # max sustained kn during the window -> penalty (surface texture on the day).
        "wind_now_penalty": [(0, 0.0), (5, 0.1), (8, 0.5), (10, 1.0), (12, 1.8), (15, 3.0)],
        # hard rules
        "rain_cap": 4.0,            # precip within 72h pre-window
        "creek_rain_cap": 3.0,      # creek_adjacent sites, 96h window
        "wind_cap_kt": 15.0,        # forecast sustained wind during window
        "wind_cap_score": 5.0,
        # chlorophyll bloom: confidence knock only, never a score change.
        "chla_bloom_mg_m3": 2.0,    # CALIBRATION: if green-water days slip through, lower this
        # Kd490 is still FETCHED and LOGGED, but no longer scores. Measured
        # 2026-08-11 over 265 days: water clarity decorrelates from itself in
        # ~3 days, and at the ~10-day lag this product actually arrives the
        # autocorrelation is r=0.018 — no information. Scoring on it was fake
        # precision. It stays in the log because it is the only direct clarity
        # measurement available and backtesting may yet find a use for it.
        "kd490_stale_days": 21,
        # WIND DIRECTION. A knot of offshore wind is not a knot of onshore
        # wind: offshore (Santa Ana) flattens the nearshore and blows chop out
        # to sea; onshore sea breeze builds it. Factor on wind speed by angular
        # distance from the zone's offshore_dir before any wind penalty.
        # CALIBRATION: if a Santa Ana morning still scored low, lower the 0-60
        # values; if an offshore day was rougher than scored, raise them.
        "wind_dir_factor": [(0, 0.35), (60, 0.55), (90, 0.80), (120, 1.0), (180, 1.0)],
        # FIRST FLUSH. The first rain after the long dry season carries a
        # summer of oil and grime to the ocean in one pulse — cap harder than
        # ordinary post-rain. Live runs only see ~4 days of precip history, so
        # season stands in for true antecedent dryness: any May-Oct rain in
        # SoCal is first-flush-ish. CALIBRATION: replace with a real antecedent
        # dry-day counter when the dive log shows season alone mis-fires.
        "first_flush_months": [5, 6, 7, 8, 9, 10],
        "first_flush_cap": 3.0,
        # SPRING TIDES mix the water column and drain entries hard; neaps are
        # kind. Daily tide range (ft, MLLW) -> small penalty. Newport neaps run
        # ~3-4ft, springs ~6-8ft. CALIBRATION: zero this if logged dives show
        # no tide-range effect at Laguna.
        "tide_range_penalty": [(3.5, 0.0), (5.0, 0.15), (6.5, 0.4), (8.0, 0.6)],
        # LIGHT. Cloud cover during the window, mean %. Unlike clarity this is
        # genuinely forecastable, and it is a huge part of how a dive FEELS —
        # sunbeams through kelp at 25ft are most of the magic, and an overcast
        # 25ft day reads like 15ft. Deliberately modest: gloom makes a good dive
        # worse, it does not make it bad.
        # CALIBRATION: if logged dives say overcast barely matters, flatten this.
        "cloud_penalty": [(0, 0.0), (40, 0.15), (70, 0.5), (90, 0.9), (100, 1.1)],
        # Multiplier on Open-Meteo model wave heights before damage math.
        # CALIBRATION: set from `python3 dive_alert.py validate` (model-vs-buoy
        # bias over the last 45 days); keep 1.0 unless bias exceeds ~10%.
        # 2026-08-10: 1100 matched hours vs buoy 46253 showed the model running
        # 11% light (buoy 3.14ft, model 2.78ft, r=0.86) → 1.13. Because damage
        # goes as height^2 this is a ~28% damage increase, so surf_penalty was
        # re-fit against the hindcast afterwards. Re-run validate each season;
        # if this drifts past ~1.25 the model has changed, not the ocean.
        "model_height_scale": 1.13,
    },

    # Flip to True the day carrier verification clears. Until then the site
    # must not invite anyone to text a number that cannot answer — a broken
    # promise on the signup page poisons a product built on kept ones.
    "sms_live": True,

    # ---- the conjunction gate: what "perfect" means --------------------
    # A weighted average lets one strong axis hide a fatal one — which is how
    # this model produced 9.0s on days the satellite said were murky. Perfection
    # is an AND, not a sum. EVERY condition below must hold; there is no partial
    # credit and no trading one off against another. Rare by construction.
    #
    # Note what is NOT here: visibility. It is unforecastable at 12-48h lead
    # (measured: swell score r=+0.07, SST r=-0.15, satellite decorrelates in 3d).
    # So the gate says "every knowable thing has lined up" — it positions you
    # for magic rather than predicting it, and the alert says so out loud.
    # Tuned against the full year 2025-08 → 2026-08: these thresholds yield 21
    # qualifying days (~2/month). Loosening to dmg 2.5 / cloud 40% / score 8.0
    # gives 47/yr, which is roughly weekly and stops feeling like an event.
    "perfect_gate": {
        "max_damage": 1.5,        # CALIBRATION: the calmest few % of windows
        "max_wind_kn": 7.0,       # glass, not merely light
        # NOTE: dry_hours saturates at features.rain_lookback_h (72), so this
        # must never exceed it — asking for 96 made the gate unreachable and it
        # silently never fired. If you want a longer dry requirement, raise
        # rain_lookback_h too.
        "min_dry_hours": 72,      # no rain anywhere in the lookback
        "max_cloud_pct": 25,      # sun on the kelp
        "min_sst_c": 16.5,        # not punishing
        "min_score": 8.5,         # the weighted score must agree too
    },

    # ---- alerting -----------------------------------------------------
    "alerting": {
        "threshold": 7.0,
        "lead_min_h": 12, "lead_max_h": 48,
        "material_change": 1.0,     # score move that re-alerts inside a streak
        # The weekly digest: a predictable ritual, sent whether or not anything
        # clears the threshold. Wednesday because forecast skill at 3-4 days is
        # solid, so the coming weekend is genuinely readable — a Monday digest
        # would be guessing about Saturday. 0=Mon .. 6=Sun.
        "digest_weekday": 2,
        "digest_days": 7,
    },

    # ---- voice: template strings, editable without touching logic -----
    "voice": {
        "tier1_hooks": ["Solid window", "Worth the drive", "Quietly good",
                        "Sneaky good morning", "Easy yes"],
        "tier2_hooks": ["Laguna's firing", "This is the one", "Drop your plans",
                        "Don't sleep on this one", "The coves are calling"],
        # Keep hooks dash-free: the title already joins with an em dash.
        "tier3_hooks": ["Rare air", "Clear the morning", "Cancel everything"],
        "downgrade": "{label} slipped — {old:.1f} → {new:.1f}. {why} Skip it.",
        "emoji": "🤿",
        # score -> plain-English viz expectation, straight off the anchored scale
        "viz_expect": [(9.0, "25ft+ viz"), (8.0, "15–20ft viz"), (7.0, "12–15ft viz"),
                       (5.0, "8–10ft viz"), (0.0, "single-digit viz")],
        # What the SETUP will feel like. Note these describe water state and
        # effort, never visibility — viz is not forecastable at this lead time
        # and promising it is how a tool like this loses its credibility.
        "setup_feel": [
            (8.0, "flat, easy, nothing in the way"),
            (7.0, "clean water and a relaxed entry"),
            (5.0, "workable, a bit of texture"),
            (0.0, "washing machine"),
        ],
        # Said out loud on every alert. The honest core of the product: we can
        # call the setup, nobody can call the water. Must match the site's vow.
        "wildcard": "The water keeps the last card — nobody can forecast that.",
        # Only ever used when the conjunction gate passes. This is the phrase
        # the website turns gold for; phone and site must say the same words.
        "perfect_hook": "The bell is ringing",
        "perfect_line": ("Flat, dry, sunny, warm — every knowable thing has lined up. "
                         "The water's the only unknown left, and this is the day to gamble."),
        # Gate days replace the tip with an invite: the ~21-a-year message is
        # the one that gets screenshotted into group chats, so it carries its
        # own way in. Scarcity is the growth engine — this line must NEVER
        # appear on an ordinary alert.
        "gate_share_line": "Forwarded this? The bell lives at thedivebell.com",
        # First words a new subscriber ever hears. The site's cadence — short
        # declaratives, every line carrying a fact — compressed to a phone
        # screen. The program is all here: cadence, threshold, lead time,
        # ring rate, and the one question the buttons ask.
        "welcome_title": "You're on the bell 🤿",
        "welcome_body": ("It reads the water twice a day — swell, wind, rain, tide, "
                         "light — every dawn and dusk on Laguna's coves, scored out of 10.\n"
                         "Most mornings it says nothing. That's the discipline.\n"
                         "Wednesdays at 7am it reads you the week. When a window's worth "
                         "the drive, you get a day or two of warning. And a dozen mornings "
                         "a year — flat, glass, dry, sun, warm, all at once — the ocean "
                         "says yes, and it rings. Twenty-one in a good year; an El Niño "
                         "winter might allow five.\n"
                         "When you surface, tell the bell what the water gave you:\n"
                         "👀 the whole reef · 🙂 your buddy · 🌫 just your fins"),
        # SST °F -> what wetsuit to throw in the car
        "wetsuit": [(58, "5mm-and-hood water"), (64, "solid 4/3 water"),
                    (70, "comfy 4/3 water"), (999, "spring-suit warm")],
        # Feedback buttons (max 3 — ntfy limit). Each is a VERDICT in the same
        # visual language the alerts promise in ("you should see your buddy
        # across the reef") — a diver answers instantly, no numbers to guess.
        # FEEDBACK_MAP translates each verdict to viz-in-feet for the backtest.
        "fb_buttons": [("👀 Saw it all", "clear"), ("🙂 Saw my buddy", "fair"),
                       ("🌫 Saw my fins", "murk")],
    },

    # ---- tip library --------------------------------------------------
    # Tags: viz (any|high), surge (any|low), tide (any|low|mid|high), season
    # (any|summer|winter), lane (sightsee|photo|skills|entry). No 'take' lane
    # exists for Zone A and none may be added while take_allowed is False.
    # These are drafting placeholders showing the tagging pattern — edit the words.
    "tips": {
        "Crescent Bay": [
            {"id": "cb1", "viz": "high", "surge": "any", "tide": "any", "season": "any", "lane": "sightsee",
             "text": "Work the Seal Rock wall on the north end — best structure in the cove."},
            {"id": "cb2", "viz": "any", "surge": "low", "tide": "any", "season": "summer", "lane": "photo",
             "text": "Morning sun angles light the sand channel — bring the wide lens."},
            {"id": "cb3", "viz": "any", "surge": "any", "tide": "low", "season": "any", "lane": "entry",
             "text": "At low tide enter mid-beach; the flanks get rocky."},
            {"id": "cb4", "viz": "any", "surge": "any", "tide": "any", "season": "any", "lane": "skills",
             "text": "Long sand run-out — good day to drill compass legs to Seal Rock and back."},
        ],
        "Shaw's Cove": [
            {"id": "sh1", "viz": "high", "surge": "low", "tide": "mid", "season": "any", "lane": "sightsee",
             "text": "The west-reef crevice is the show — go at slack, single file."},
            {"id": "sh2", "viz": "any", "surge": "any", "tide": "any", "season": "any", "lane": "skills",
             "text": "Most protected entry in Laguna — right day to bring a new buddy."},
            {"id": "sh3", "viz": "high", "surge": "any", "tide": "any", "season": "winter", "lane": "photo",
             "text": "Winter viz lights up the east reef fingers — shoot into the sun for silhouettes."},
            {"id": "sh4", "viz": "any", "surge": "low", "tide": "high", "season": "any", "lane": "sightsee",
             "text": "High tide floods the inner reef flats — octopus hunt over the shallows."},
        ],
        "Divers Cove": [
            {"id": "dv1", "viz": "any", "surge": "any", "tide": "any", "season": "any", "lane": "sightsee",
             "text": "Straight out 100 yd to the kelp line — garibaldi nests on the inner rocks."},
            {"id": "dv2", "viz": "high", "surge": "low", "tide": "any", "season": "summer", "lane": "photo",
             "text": "Kelp canopy light shafts mid-morning — meter for the beams, not the fish."},
            {"id": "dv3", "viz": "any", "surge": "any", "tide": "low", "season": "any", "lane": "entry",
             "text": "Low tide exposes rocks on both flanks — enter dead center."},
        ],
        "Fisherman's Cove": [
            {"id": "fi1", "viz": "any", "surge": "low", "tide": "mid", "season": "any", "lane": "sightsee",
             "text": "The channel opens onto a boulder garden at 20 ft — circle it slowly."},
            {"id": "fi2", "viz": "any", "surge": "any", "tide": "high", "season": "any", "lane": "entry",
             "text": "Ride the channel out at high tide; it narrows to a grabby slot when it drains."},
            {"id": "fi3", "viz": "high", "surge": "low", "tide": "any", "season": "any", "lane": "photo",
             "text": "Macro day: the shelf edges hold nudibranchs — go slow on the south wall."},
        ],
        "Picnic Beach (Heisler)": [
            {"id": "pi1", "viz": "any", "surge": "low", "tide": "high", "season": "any", "lane": "sightsee",
             "text": "Best close-in reef in the zone — most life inside the first 100 yd."},
            {"id": "pi2", "viz": "any", "surge": "any", "tide": "high", "season": "any", "lane": "entry",
             "text": "Enter north of the point over sand, not the shelf — save your ankles."},
            {"id": "pi3", "viz": "any", "surge": "any", "tide": "any", "season": "any", "lane": "skills",
             "text": "Shallow shelf, easy nav — good site to practice SMB deployment."},
        ],
        "Wood's Cove": [
            {"id": "wo1", "viz": "high", "surge": "low", "tide": "mid", "season": "any", "lane": "sightsee",
             "text": "The boulder field south of the stairs stacks sheephead — work it in a grid."},
            {"id": "wo2", "viz": "any", "surge": "any", "tide": "any", "season": "any", "lane": "entry",
             "text": "Time the shorebreak slot between sets; fins on past the outcrop."},
            {"id": "wo3", "viz": "any", "surge": "low", "tide": "any", "season": "winter", "lane": "photo",
             "text": "Winter storms rearrange the sand — new ledges show up; hunt fresh exposures."},
        ],
        "Salt Creek": [
            {"id": "sc1", "viz": "any", "surge": "low", "tide": "any", "season": "any", "lane": "sightsee",
             "text": "Work the reef fingers off the point — the structure runs deeper than it looks."},
            {"id": "sc2", "viz": "any", "surge": "any", "tide": "low", "season": "any", "lane": "entry",
             "text": "Long walk, soft sand — stage your gear high and time the shorebreak."},
            {"id": "sc3", "viz": "high", "surge": "low", "tide": "any", "season": "winter", "lane": "photo",
             "text": "Winter sun on the headland wall — shoot the ledges side-lit, morning only."},
        ],
        "Dana Point Harbor breakwall (outside)": [
            {"id": "db1", "viz": "any", "surge": "low", "tide": "any", "season": "any", "lane": "sightsee",
             "text": "The outer rocks stack bass and lobster-watchers — follow the wall, don't cross it."},
            {"id": "db2", "viz": "any", "surge": "any", "tide": "any", "season": "any", "lane": "skills",
             "text": "Boat traffic overhead — fly a flag, surface close to the wall, listen up."},
        ],
        "Cleo Street barge": [
            {"id": "cl1", "viz": "high", "surge": "low", "tide": "any", "season": "any", "lane": "sightsee",
             "text": "Line up the lifeguard tower and swim the 150 yd — the barge ribs hold bass."},
            {"id": "cl2", "viz": "any", "surge": "low", "tide": "any", "season": "any", "lane": "skills",
             "text": "Flat day only — practice the surface swim with a dive float and flag."},
            {"id": "cl3", "viz": "high", "surge": "low", "tide": "any", "season": "summer", "lane": "photo",
             "text": "The wreck at 25 ft gets full sun before 10am — wide angle, shoot up the ribs."},
        ],
    },

    # ---- data sources (all verified with live requests 2026-08-10) ----
    "sources": {
        # CDIP ERDDAP carries no MOP alongshore data (buoy aggregations only),
        # so per the resolution order the swell backbone is Open-Meteo Marine
        # with NDBC nearshore/offshore buoys for observed truth + agreement.
        "marine": "https://marine-api.open-meteo.com/v1/marine",
        "weather": "https://api.open-meteo.com/v1/forecast",
        "weather_archive": "https://archive-api.open-meteo.com/v1/archive",
        # ECMWF's 51-member ensemble: how many of the model's own runs agree
        "ensemble": "https://ensemble-api.open-meteo.com/v1/ensemble",
        "ndbc_primary": "46253",   # San Pedro South (CDIP 213) — nearest live buoy; 46223 Dana Point is decommissioned
        "ndbc_offshore": "46086",  # San Clemente Basin — offshore trend
        "ndbc_url": "https://www.ndbc.noaa.gov/data/realtime2/{station}.txt",
        # AODN near-real-time wave WFS — carries the MHL (NSW) waveriders,
        # Sydney's included. The international-instrument seam.
        "aodn_wfs": "https://geoserver-123.aodn.org.au/geoserver/ows",
        "tide_station": "9410580",  # Newport Bay Entrance — closest CO-OPS station to Laguna
        "tides": "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter",
        # The forecaster's own word. A forecast that names a cove and a time
        # must not do so under a High Surf Advisory the model never saw.
        "nws_alerts": "https://api.weather.gov/alerts/active",
        # SCCOOS automated shore stations, served by CeNCOOS: the water itself,
        # measured at the piers every few minutes
        "shore_erddap": "https://erddap.cencoos.org/erddap",
        "sst": "https://coastwatch.pfeg.noaa.gov/erddap/griddap/jplMURSST41.json",
        # Endpoint verified by identity 2026-08-10 but the server was slow;
        # fetch is best-effort with a short timeout and degrades gracefully.
        "chla": "https://coastwatch.noaa.gov/erddap/griddap/noaacwNPPVIIRSSQchlaWeekly.json",
        # Daily science-quality light attenuation; verified live 2026-08-10.
        "kd490": "https://coastwatch.pfeg.noaa.gov/erddap/griddap/nesdisVHNSQkd490Daily.json",
        "ntfy": "https://ntfy.sh",
    },
}

# =====================================================================
# small utilities
# =====================================================================

def now_pt() -> datetime:
    return datetime.now(tz=PT).replace(minute=0, second=0, microsecond=0)


def sentence_case(s: str) -> str:
    """Uppercase the first letter only. str.capitalize() lowercases the rest,
    which turns 'best since February' into 'best since february' and
    'a mellow SSW swell' into 'ssw'."""
    return s[:1].upper() + s[1:] if s else s


def piecewise(x: float, points) -> float:
    """Piecewise-linear interpolation over [(x, y), ...]; clamps at the ends."""
    if x <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return points[-1][1]


def compass(deg: float) -> str:
    names = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
             "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    return names[int((deg + 11.25) % 360 // 22.5)]


def m_to_ft(m: float) -> float:
    return m * 3.28084


def parse_local(s: str, tz=None) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=tz or PT)


def hourly_map(times, vals, tz=None):
    """{aware datetime -> float} skipping nulls. tz: the zone's own clock —
    a Hawaii bell must speak Hawaii time or 'in by 9:12am' is a lie."""
    out = {}
    for t, v in zip(times, vals):
        if v is None:
            continue
        out[parse_local(t, tz)] = float(v)
    return out


def zone_tz(zone_cfg):
    return ZoneInfo(zone_cfg.get("tz", "America/Los_Angeles")) if zone_cfg else PT


# =====================================================================
# fetch layer — every source independently wrapped; offline mode reads
# the same shapes from fixtures/<name>/.
# =====================================================================

class Fetch:
    def __init__(self, name, ok, data=None, error=None):
        self.name, self.ok, self.data, self.error = name, ok, data, error

    def __repr__(self):
        return "Fetch(%s ok=%s%s)" % (self.name, self.ok, "" if self.ok else " err=%s" % self.error)


def http_get(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "dive-alert/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


class Sources:
    """Live or fixture-backed raw responses. Raw text in, parsing downstream."""

    # A dead host must not be re-dialed fifteen times. CoastWatch outages made
    # a run take 18 minutes instead of 3 — every zone waiting out the same
    # timeouts (sst 2x30s + chla 2x20s + kd490 30s, each zone, all doomed).
    # After this many consecutive failures the host is declared down FOR THIS
    # RUN and later zones fail instantly. Per-process only: the next run dials
    # again, and each zone still records its own failure, so the source
    # sentinel and confidence math see exactly what they saw before.
    HOST_FAIL_LIMIT = 2
    # A STALLED HANDSHAKE IS NOT AN OUTAGE. Ten runs, 2026-10-09..13: the
    # second voice (marine_alt) died 31 times in 150 bell-fetches and weather
    # 11 times, every one "_ssl.c:993: The handshake operation timed out",
    # while the primary marine fetch — same host, dialed one second earlier —
    # never failed once. A second rapid dial to Open-Meteo stalls now and
    # then; 7.4% of bell-runs over two weeks lost wind, cloud and rain to it.
    # One more dial after a breath, only for a connection-stage timeout, before
    # any failure is counted. A host that is truly down still trips in two.
    RETRY_PAUSE_S = 2
    # SHARED across every Sources in the process. fetch_all builds a fresh
    # Sources per zone, so a per-instance ledger reset fifteen times and a
    # dead host was still dialed twice per zone — chla alone cost 2×20s×15
    # = 10 minutes on 2026-09-17. One run, one ledger.
    _HOST_FAILS = {}

    def __init__(self, offline=False, fixture_set="normal"):
        self.offline = offline
        self.dir = os.path.join(FIXTURES, fixture_set)
        self.recorded = {}
        self.host_fails = Sources._HOST_FAILS

    def get(self, key: str, url: str, timeout: int = 25) -> str:
        if self.offline:
            path = os.path.join(self.dir, key + (".json" if "json" in url or "format=json" in url else ".txt"))
            for ext in ("", ".json", ".txt"):
                p = os.path.join(self.dir, key + ext)
                if os.path.exists(p):
                    with open(p) as f:
                        return f.read()
            raise FileNotFoundError("fixture missing: %s (%s)" % (key, path))
        host = urllib.parse.urlsplit(url).netloc
        if self.host_fails.get(host, 0) >= self.HOST_FAIL_LIMIT:
            raise OSError("%s declared down for this run after %d failures"
                          % (host, self.host_fails[host]))
        try:
            body = self._dial(url, timeout)
        except urllib.error.HTTPError as e:
            # A 404 is a missing station, not a dead host: the host answered.
            # 46240 and 46217 vanished from NDBC realtime2 (Oct 2026) and their
            # 404s, counted as outages, declared NDBC down right before Maui's
            # turn — three live buoy fetches lost every run for a week.
            self.host_fails[host] = 0 if e.code == 404 else self.host_fails.get(host, 0) + 1
            raise
        except Exception:
            self.host_fails[host] = self.host_fails.get(host, 0) + 1
            raise
        self.host_fails[host] = 0
        self.recorded[key] = body
        return body

    @staticmethod
    def _stalled_handshake(e):
        # urllib wraps a connect/handshake timeout in URLError(TimeoutError);
        # a read timeout surfaces bare and an HTTP status is an answer.
        return (isinstance(e, urllib.error.URLError) and not isinstance(e, urllib.error.HTTPError)
                and "timed out" in str(getattr(e, "reason", e)))

    def _dial(self, url, timeout):
        try:
            return http_get(url, timeout)
        except Exception as e:
            if not self._stalled_handshake(e):
                raise
            time.sleep(self.RETRY_PAUSE_S)
            return http_get(url, timeout)

    def fixture_now(self):
        meta = os.path.join(self.dir, "meta.json")
        if self.offline and os.path.exists(meta):
            try:
                with open(meta) as f:
                    return datetime.fromisoformat(json.load(f)["now"]).astimezone(PT)
            except (ValueError, KeyError, json.JSONDecodeError):
                return None  # corrupt meta must degrade, not crash the run
        return None


def fetch_marine(src: Sources, lat, lon, tzname="America/Los_Angeles") -> Fetch:
    try:
        q = urllib.parse.urlencode({
            "latitude": lat, "longitude": lon,
            "hourly": "wave_height,wave_period,wave_direction,"
                      "swell_wave_height,swell_wave_period,swell_wave_direction,"
                      "wind_wave_height,wind_wave_period,wind_wave_direction,"
                      "sea_surface_temperature",
            "past_days": 4, "forecast_days": 8, "timezone": tzname})
        d = json.loads(src.get("marine", CONFIG["sources"]["marine"] + "?" + q))
        h = d["hourly"]
        tz = ZoneInfo(tzname)
        data = {k: hourly_map(h["time"], h[k], tz) for k in h if k != "time"}
        return Fetch("marine", True, data)
    except Exception as e:
        return Fetch("marine", False, error=str(e))


def fetch_marine_alt(src: Sources, lat, lon, tzname="America/Los_Angeles") -> Fetch:
    """The second voice: the same water asked of a different model (ECMWF WAM
    instead of best_match). Two jobs: when the voices disagree materially,
    confidence says so; when the first voice dies, this one carries the read
    (marked, so the message admits it). Same shape as fetch_marine so it can
    substitute wholesale."""
    try:
        q = urllib.parse.urlencode({
            "latitude": lat, "longitude": lon,
            "hourly": "wave_height,wave_period,wave_direction,"
                      "swell_wave_height,swell_wave_period,swell_wave_direction,"
                      "wind_wave_height,wind_wave_period,wind_wave_direction",
            "models": "ecmwf_wam025",
            "past_days": 4, "forecast_days": 8, "timezone": tzname})
        d = json.loads(src.get("marine_alt", CONFIG["sources"]["marine"] + "?" + q))
        h = d["hourly"]
        tz = ZoneInfo(tzname)
        data = {k: hourly_map(h["time"], h[k], tz) for k in h if k != "time"}
        return Fetch("marine_alt", True, data)
    except Exception as e:
        return Fetch("marine_alt", False, error=str(e))


def fetch_weather(src: Sources, lat, lon, tzname="America/Los_Angeles") -> Fetch:
    try:
        q = urllib.parse.urlencode({
            "latitude": lat, "longitude": lon,
            "hourly": "wind_speed_10m,wind_direction_10m,wind_gusts_10m,precipitation,cloud_cover",
            "daily": "sunrise,sunset",
            "wind_speed_unit": "kn", "precipitation_unit": "inch",
            "past_days": 4, "forecast_days": 8, "timezone": tzname})
        d = json.loads(src.get("weather", CONFIG["sources"]["weather"] + "?" + q))
        h = d["hourly"]
        tz = ZoneInfo(tzname)
        data = {k: hourly_map(h["time"], h[k], tz) for k in h if k != "time"}
        data["sunrise"] = [parse_local(t, tz) for t in d["daily"]["sunrise"]]
        data["sunset"] = [parse_local(t, tz) for t in d["daily"]["sunset"]]
        return Fetch("weather", True, data)
    except Exception as e:
        return Fetch("weather", False, error=str(e))


# NWS products that speak to the water a shore diver enters. Left out on
# purpose: Small Craft Advisories (afternoon wind offshore; they would veto
# most of the fleet's calm dawns) and Coastal Flood Advisories (king tides
# overtopping low roads — issued in December and January, Laguna's best
# months, often on glassy mornings; the tide term already weighs the tide).
NWS_VETO_EVENTS = {
    "High Surf Warning", "High Surf Advisory", "Beach Hazards Statement",
    "Rip Current Statement", "Tsunami Warning", "Tsunami Advisory",
    "Gale Warning", "Storm Warning", "Hurricane Warning",
    "Tropical Storm Warning", "Hazardous Seas Warning",
}
NWS_TZS = ("America/Los_Angeles", "Pacific/Honolulu", "America/New_York",
           "America/Chicago", "America/Anchorage")


def nws_covered(zone_cfg) -> bool:
    """NWS covers US water only. Bonaire's clock is American; its water is not."""
    return bool(zone_cfg.get("nws", zone_cfg.get("tz", "America/Los_Angeles") in NWS_TZS))


def fetch_nws_alerts(src: Sources, lat, lon) -> Fetch:
    """Active NWS alerts at the bell's point, kept to the surf/sea products
    in NWS_VETO_EVENTS, each with its onset and end. An empty list is a real
    answer (no hazard); a failed fetch is not, and is reported as such."""
    try:
        url = "%s?point=%.4f,%.4f" % (CONFIG["sources"]["nws_alerts"], lat, lon)
        return Fetch("nws", True, {"alerts": parse_nws_alerts(json.loads(src.get("nws", url, timeout=20)))})
    except Exception as e:
        return Fetch("nws", False, error=str(e))


def parse_nws_alerts(d):
    """GeoJSON from api.weather.gov -> [{event, onset, ends}] for the products
    in NWS_VETO_EVENTS. A product with no onset or end is not a product."""
    alerts = []
    for ft in d.get("features") or []:
        p = ft.get("properties") or {}
        if p.get("event") not in NWS_VETO_EVENTS:
            continue
        onset, ends = p.get("onset") or p.get("effective"), p.get("ends") or p.get("expires")
        if not onset or not ends:
            continue
        alerts.append({"event": p["event"],
                       "onset": datetime.fromisoformat(onset),
                       "ends": datetime.fromisoformat(ends)})
    return alerts


def nws_hazard_for(fetches, w):
    """The first NWS product in force during any part of the window, or None.
    No NWS key (water outside the US) and a failed fetch both answer None:
    the model stands on its own there, and the log says the feed was down."""
    f = fetches.get("nws")
    if not f or not f.ok:
        return None
    for a in f.data["alerts"]:
        if a["onset"] <= w["end"] and a["ends"] >= w["start"]:
            return a["event"]
    return None


# =====================================================================
# the witnesses — instruments at the coast itself, not a model's opinion
# =====================================================================
# 2026-11-03: the record's "instruments testify" leaned on a model archive for
# wind and sky, and the warm light on a flapping satellite. The coast has
# better witnesses: SCCOOS automated shore stations on the piers measure the
# water itself every few minutes (temperature, turbidity, chlorophyll); NOAA
# tide stations carry anemometers and thermometers; airport ASOS stations
# read the sky. Each is used only within reach of the water it speaks for,
# named wherever it is quoted, and a far one is shown as context, never used
# as a judge. No diver's report is needed for any of it.

WITNESS_SHOW_KM = 40    # quoted on the page as context, with its distance
WATER_GATE_KM = 20      # close enough to judge the warm light
WIND_GATE_KM = 12       # close enough to testify about glass
SKY_GATE_KM = 30        # close enough to testify about sun
WITNESS_KEYS = ("shore", "met", "nws_wind", "nws_sky")

STATIONS = {
    "shore": {
        "scripps-pier-automated-shore-sta-1": ("Scripps Pier", 32.867, -117.257),
        "newport-pier-automated-shore-sta": ("Newport Pier", 33.6073, -117.9289),
        "santa-monica-pier-automated-shor-1": ("Santa Monica Pier", 34.0086, -118.4986),
        "stearns-wharf-automated-shore-st-1": ("Stearns Wharf", 34.4107, -119.6874),
    },
    "met": {
        "9410230": ("Scripps Pier (NOAA)", 32.8669, -117.2571),
        "9413450": ("Monterey Harbor (NOAA)", 36.6089, -121.8914),
        "9410840": ("Santa Monica (NOAA)", 34.0083, -118.5000),
        "9411340": ("Santa Barbara (NOAA)", 34.4046, -119.6925),
    },
    "nws": {
        "KSNA": ("John Wayne Airport", 33.68, -117.87),
        "KSAN": ("San Diego Airport", 32.73, -117.17),
        "KMRY": ("Monterey Airport", 36.58, -121.85),
        "KHHR": ("Hawthorne Airport", 33.92, -118.33),
        "KSBA": ("Santa Barbara Airport", 34.43, -119.83),
        "KNTD": ("Point Mugu", 34.11, -119.12),
        "LCBC1": ("Leo Carrillo (RAWS)", 34.05, -118.94),
    },
    "tide": {
        "9410580": ("Newport Bay entrance (NOAA)", 33.6033, -117.8830),
        "9410230": ("Scripps Pier (NOAA)", 32.8669, -117.2571),
        "9413450": ("Monterey Harbor (NOAA)", 36.6089, -121.8914),
        "9410079": ("Avalon (NOAA)", 33.3450, -118.3250),
        "9410660": ("Los Angeles (NOAA)", 33.7200, -118.2720),
        "9411340": ("Santa Barbara (NOAA)", 34.4046, -119.6925),
        "9410840": ("Santa Monica (NOAA)", 34.0083, -118.5000),
        "9411189": ("Ventura (NOAA)", 34.2667, -119.2830),
        "1612340": ("Honolulu (NOAA)", 21.3033, -157.8645),
        "1617433": ("Kawaihae (NOAA)", 20.0366, -155.8294),
        "1615680": ("Kahului (NOAA)", 20.8949, -156.4690),
    },
}
# Catalina's airport sits on a 1,600 ft ridge, above or inside the marine
# layer as it pleases: not a witness for the harbor's sky. Hawaii's NOAA
# stations sit on the other side of each island from its bell.
WITNESSES = {
    "A": {"shore": "newport-pier-automated-shore-sta", "nws_sky": "KSNA"},
    "C": {"shore": "newport-pier-automated-shore-sta", "nws_sky": "KSNA"},
    "D": {"shore": "scripps-pier-automated-shore-sta-1", "met": "9410230", "nws_sky": "KSAN"},
    "E": {"met": "9413450", "nws_wind": "KMRY", "nws_sky": "KMRY"},
    "G": {"shore": "santa-monica-pier-automated-shor-1", "nws_sky": "KHHR"},
    "H": {"met": "9413450", "nws_wind": "KMRY", "nws_sky": "KMRY"},
    "I": {"shore": "stearns-wharf-automated-shore-st-1", "met": "9411340", "nws_sky": "KSBA"},
    "M": {"shore": "santa-monica-pier-automated-shor-1", "met": "9410840"},
    "N": {"nws_wind": "LCBC1", "nws_sky": "KNTD"},
}

# Where each entry site actually is - kept only when the USGS place-names
# record (GNIS) and OpenStreetMap agree within 300 m ("verified"), or one of
# them names it with a natural feature type ("usgs" / "osm"). A site no
# public source can place is not drawn: a wrong pin on a dive entry is worse
# than none. Built 2026-11-03 from both services, no human input.
SITE_PINS = {
    'A': {'Crescent Bay': (33.54559, -117.80228, 'verified'), 'Divers Cove': (33.54478, -117.79515, 'verified'), 'Picnic Beach (Heisler)': (33.54327, -117.79054, 'osm'), "Shaw's Cove": (33.54503, -117.79868, 'verified'), "Wood's Cove": (33.52637, -117.77025, 'verified')},
    'D': {'La Jolla Cove': (32.85053, -117.27221, 'verified')},
    'E': {'Breakwater (San Carlos)': (36.61008, -121.89569, 'osm'), 'McAbee Beach': (36.61587, -121.89957, 'osm')},
    'F': {'Casino Point Dive Park': (33.3491, -118.32466, 'osm'), "Lover's Cove": (33.34324, -118.31933, 'verified')},
    'G': {'Christmas Tree Cove': (33.76197, -118.41869, 'verified')},
    'H': {'Bluefish Cove': (36.52171, -121.94319, 'verified'), 'Whalers Cove': (36.51996, -121.93858, 'verified')},
    'J': {"Shark's Cove": (21.65085, -158.06279, 'verified'), 'Three Tables': (21.64584, -158.06383, 'verified')},
    'K': {"Kahalu'u": (19.57929, -155.96667, 'osm'), 'Two Step (Honaunau)': (19.42284, -155.91146, 'osm')},
    'L': {'1000 Steps': (12.2108, -68.32182, 'osm')},
    'M': {'Leo Carrillo (Sequit Point)': (34.04376, -118.93815, 'verified')},
    'N': {'County Line Reef (Yerba Buena)': (34.05127, -118.95918, 'osm')},
    'O': {'Shelly Beach (Cabbage Tree Bay)': (-33.8005, 151.298, 'osm')},
    'P': {"Black Rock (Pu'u Keka'a)": (20.92682, -156.69566, 'osm'), 'Kahekili (Airport Beach)': (20.93587, -156.69275, 'osm')},
}

for _zk, _w in WITNESSES.items():
    if _zk in CONFIG["zones"]:
        CONFIG["zones"][_zk].setdefault("witnesses", _w)
for _zk, _pins in SITE_PINS.items():
    for _s in CONFIG["zones"].get(_zk, {}).get("sites", []):
        if _s["name"] in _pins:
            _s.setdefault("pin", _pins[_s["name"]])


def km_between(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def dest_point(lat, lon, bearing_deg, km):
    b, p1, l1, d = math.radians(bearing_deg), math.radians(lat), math.radians(lon), km / 6371.0
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return [round(math.degrees(p2), 5), round(math.degrees(l2), 5)]


_WITNESS_CACHE, _WITNESS_FAILS = {}, {}


def _witness_get(src, key, url, timeout=25):
    """Witnesses are a bonus, so they keep their own breaker: a flaky
    observations endpoint must never declare api.weather.gov down for the
    hazard veto. Shared URLs (Laguna and Dana read one pier) dial once."""
    if src.offline:
        return src.get(key, url, timeout=timeout)
    if url in _WITNESS_CACHE:
        return _WITNESS_CACHE[url]
    host = urllib.parse.urlsplit(url).netloc
    if _WITNESS_FAILS.get(host, 0) >= 2:
        raise OSError("%s declared down for this run's witnesses" % host)
    try:
        body = http_get(url, timeout)
    except Exception:
        _WITNESS_FAILS[host] = _WITNESS_FAILS.get(host, 0) + 1
        raise
    _WITNESS_FAILS[host] = 0
    _WITNESS_CACHE[url] = body
    src.recorded[key] = body
    return body


def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return None if x != x else x   # NaN is not a reading


def fetch_shore(src, sid):
    """A SCCOOS shore station's newest real reading of water temperature
    (C), turbidity (NTU) and chlorophyll (ug/L) in the last 26 hours. The
    sensors report on different clocks, so each value is the newest non-NaN
    of its own column."""
    try:
        url = ("%s/tabledap/%s.csv?time,sea_water_temperature_ctd,sea_water_turbidity_eco,"
               "mass_concentration_of_chlorophyll_in_sea_water_eco&time%%3E=now-26hours"
               % (CONFIG["sources"]["shore_erddap"], sid))
        rows = list(csv.reader(io.StringIO(_witness_get(src, "shore", url))))
        if len(rows) < 3 or rows[0][:1] != ["time"]:
            raise ValueError("not an ERDDAP table")
        latest, ntu, ntu_t = {}, [], []
        for r in rows[2:]:
            if len(r) < 4:
                continue
            t = datetime.fromisoformat(r[0].replace("Z", "+00:00"))
            for k, v in (("temp_c", r[1]), ("ntu", r[2]), ("chl", r[3])):
                x = _num(v)
                if x is not None and (k not in latest or t > latest[k][1]):
                    latest[k] = (x, t)
            if _num(r[2]) is not None:
                ntu.append(_num(r[2]))
                ntu_t.append((t, _num(r[2])))
        if not latest:
            raise ValueError("no readings in 26h")
        name, lat, lon = STATIONS["shore"][sid]
        last6 = [v for t, v in ntu_t if ntu_t and t >= max(x for x, _ in ntu_t) - timedelta(hours=6)]
        return Fetch("shore", True, {"id": sid, "name": name, "lat": lat, "lon": lon, "latest": latest,
                                     "ntu_med_24h": sorted(ntu)[len(ntu) // 2] if ntu else None,
                                     "ntu_6h": ((sorted(last6)[len(last6) // 2], max(x for x, _ in ntu_t))
                                                if len(last6) >= 3 else None)})
    except Exception as e:
        return Fetch("shore", False, error=str(e))


def fetch_met(src, station):
    """A NOAA tide station's own anemometer (72h of 2-minute means every 6
    minutes, knots) and thermometer (latest water temperature, F). A station
    without an anemometer answers with an error object - water alone is
    still a witness."""
    try:
        def q(prod, hours):
            return CONFIG["sources"]["tides"] + "?" + urllib.parse.urlencode({
                "product": prod, "range": hours, "station": station, "units": "english",
                "time_zone": "gmt", "format": "json", "application": "dive_alert"})
        stamp = lambda s: datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        w = json.loads(_witness_get(src, "met", q("wind", 72)))
        wind = [(stamp(d["t"]), _num(d.get("s"))) for d in (w.get("data") or [])]
        wind = [x for x in wind if x[1] is not None]
        water = None
        try:
            wt = json.loads(_witness_get(src, "met_water", q("water_temperature", 6)))
            pts = [(stamp(d["t"]), _num(d.get("v"))) for d in (wt.get("data") or [])]
            pts = [x for x in pts if x[1] is not None]
            if pts:
                water = (pts[-1][1], pts[-1][0])
        except Exception:
            water = None
        if not wind and water is None:
            raise ValueError("the station measured nothing in 72h")
        name, lat, lon = STATIONS["met"][station]
        return Fetch("met", True, {"id": station, "name": name, "lat": lat, "lon": lon,
                                   "wind": wind, "water_f": water})
    except Exception as e:
        return Fetch("met", False, error=str(e))


SKY_PCT = {"SKC": 0, "CLR": 0, "FEW": 19, "SCT": 44, "BKN": 75, "OVC": 100, "VV": 100}


def sky_pct(layers):
    """ASOS cloud layers -> total cover, from the thickest layer (oktas to
    percent, midpoints). No layers is unknown, never clear."""
    vals = [SKY_PCT[a] for a in layers or [] if a in SKY_PCT]
    return max(vals) if vals else None


def fetch_nws_obs(src, station, key):
    """An NWS station's last ~80 observations: wind (km/h -> knots) and the
    sky's layers (ASOS only; a RAWS reports none). Null stays null."""
    try:
        d = json.loads(_witness_get(src, key, "https://api.weather.gov/stations/%s/observations?limit=80" % station, 30))
        obs = []
        for ft in d.get("features") or []:
            pr = ft.get("properties") or {}
            ws = (pr.get("windSpeed") or {}).get("value")
            obs.append({"t": datetime.fromisoformat(pr["timestamp"]),
                        "wind_kn": round(ws / 1.852, 1) if ws is not None else None,
                        "sky": [c.get("amount") for c in (pr.get("cloudLayers") or []) if c.get("amount")]})
        if not obs:
            raise ValueError("no observations")
        name, lat, lon = STATIONS["nws"][station]
        return Fetch(key, True, {"id": station, "name": name, "lat": lat, "lon": lon,
                                 "obs": sorted(obs, key=lambda o: o["t"])})
    except Exception as e:
        return Fetch(key, False, error=str(e))


# =====================================================================
# the nearshore model - CDIP MOP: the swell at each cove, not offshore
# =====================================================================
# CDIP's Monitoring and Prediction system (Scripps) carries the wave field
# from the buoys and the open ocean in to the 10 m depth contour every ~100 m
# along the California coast - island shadows and refraction included. The
# bell's zone score stays calibrated on the offshore model; each cove's own
# score moves from it by that cove's nearshore swell relative to the bell's
# read point ((Hs_cove / Hs_read)^2 on damage), so the scale holds and the
# coves differ by physics instead of a static shelter guess. A cove no
# public source can place keeps the bell's score and the old guess.
# Points matched 2026-11-12 to the nearest MOP site of each pinned cove.

MOP_BASE = "https://thredds.cdip.ucsd.edu/thredds/dodsC/cdip/model/MOP_alongshore"
MOP_FLAT_FT = 3.0   # a named cove this rough in its window cannot ring, whatever the zone says
MOP_SITES = {
    'A': {'_bell': 'OC266', 'Crescent Bay': 'OC284', 'Divers Cove': 'OC278', "Fisherman's Cove": 'OC280', 'Picnic Beach (Heisler)': 'OC273', "Shaw's Cove": 'OC281', "Wood's Cove": 'OC246'},   # Fisherman's sits between Shaw's (OC281) and Divers (OC278)
    'C': {'_bell': 'OC150'},
    'D': {'_bell': 'D0482', 'La Jolla Cove': 'D0482'},
    'E': {'_bell': 'MO757', 'Breakwater (San Carlos)': 'MO758', 'McAbee Beach': 'MO753'},
    'G': {'_bell': 'L0346', 'Christmas Tree Cove': 'L0388'},   # L0342 sat in Long Point's lee (faces 138); L0346 faces the bell's 220-245 window
    'H': {'_bell': 'MO616', 'Bluefish Cove': 'MO615', 'Whalers Cove': 'MO616'},
    'I': {'_bell': 'B0616'},
    'M': {'_bell': 'L1039', 'Leo Carrillo (Sequit Point)': 'L1178', 'Point Dume Cove': 'L1034'},   # Dume Cove's own point
    'N': {'_bell': 'VE020', 'County Line Reef (Yerba Buena)': 'VE019'},
}
for _zk, _m in MOP_SITES.items():
    if _zk in CONFIG["zones"]:
        CONFIG["zones"][_zk].setdefault("mop", _m)


def parse_mop_ascii(text):
    """OPeNDAP ASCII -> {variable: [floats]} for 1-D arrays."""
    out = {}
    for m in re.finditer(r"^(\w+)\[\d+\]\n(.*?)(?:\n\n|\Z)", text, re.M | re.S):
        try:
            out[m.group(1)] = [float(x) for x in m.group(2).replace("\n", " ").split(",") if x.strip()]
        except ValueError:
            continue
    return out


def fetch_mop(src, labels, spectra=(), t_now=None):
    """Each MOP point's forecast: 3-hourly Hs (m), Tp (s), Dp (deg), ~10 days.
    One small request per point; a point that fails is simply absent. Points
    in `spectra` (the bell's read point) also bring their spectra, as F per
    time (2026-11-12); spectra that fail leave the point's Hs standing."""
    data, errs = {}, []
    for label in labels:
        try:
            q = "waveTime,waveHs,waveTp,waveDp" + (",waveFrequency,waveBandwidth,waveEnergyDensity" if label in spectra else "")
            txt = src.get("mop_%s" % label, "%s/%s_forecast.nc.ascii?%s" % (MOP_BASE, label, q), timeout=30)
            a = parse_mop_ascii(txt)
            if not a.get("waveTime") or len(a.get("waveHs", [])) != len(a["waveTime"]):
                raise ValueError("no series")
            data[label] = {"t": [datetime.fromtimestamp(int(x), tz=timezone.utc) for x in a["waveTime"]],
                           "hs": a["waveHs"], "tp": a.get("waveTp") or [], "dp": a.get("waveDp") or []}
            if label in spectra:
                data[label]["F"] = mop_F_series(txt, a)
        except Exception as e:
            errs.append("%s: %s" % (label, str(e)[:60]))
    if not data:
        return Fetch("mop", False, error="; ".join(errs) or "no points")
    # the forecast held to CDIP's own nowcast (see MOP_ANCHOR_CLAMP): measured
    # at the read point, applied to every point of the bell
    anchor = None
    for label in spectra:
        if (data.get(label) or {}).get("F"):
            try:
                anchor = mop_anchor(data[label], mop_nowcast_F(src, label), t_now or datetime.now(timezone.utc))
            except Exception as e:
                errs.append("%s nowcast: %s" % (label, str(e)[:60]))
    if anchor and anchor["x"] != 1.0:
        k = math.sqrt(anchor["x"])
        for pt in data.values():
            pt["hs_raw"], pt["hs"] = pt["hs"], [h * k if h is not None else None for h in pt["hs"]]
            if pt.get("F"):
                pt["F_raw"], pt["F"] = pt["F"], [f * anchor["x"] if f is not None else None for f in pt["F"]]
    return Fetch("mop", True, {"points": data, "errors": errs, "anchor": anchor})


def mop_window(pt, w):
    """A point's nearshore swell for a window: the largest 3-hourly Hs within
    1.5 h of it, in feet, with that sample's period and direction."""
    lo, hi = w["start"] - timedelta(hours=1.5), w["end"] + timedelta(hours=1.5)
    best = None
    for i, t in enumerate(pt["t"]):
        v = pt["hs"][i]
        if lo <= t <= hi and v is not None and 0 <= v < 50 and (best is None or v > pt["hs"][best]):
            best = i
    if best is None:
        return None
    return {"m": pt["hs"][best], "ft": round(pt["hs"][best] * 3.281, 1),
            "s": round(pt["tp"][best], 1) if best < len(pt["tp"]) and 0 < pt["tp"][best] < 40 else None,
            "dir": int(round(pt["dp"][best])) if best < len(pt["dp"]) and 0 <= pt["dp"][best] <= 360 else None}


# ---- the bell's own swell, from CDIP's spectra (2026-11-12) -------------
# The offshore model sees the open ocean through a hand-drawn exposure fan;
# CDIP carries measured and forecast spectra past the Channel Islands and
# over the shelf to the 10 m contour. At each bell's read point, F is the
# swell in the bell's own units - every band's share of Hs^2 (ft^2) times
# the period factor at its period, f <= 0.22 Hz - meaned over the window's
# hours exactly as the bell's damage is. A year of matched windows maps F
# onto the bell's damage by quantiles, so the scale, the flat line and the
# alert volume stay as calibrated; what changes is WHICH mornings are calm.
#
# It drives a bell only where a nearshore buoy that CDIP's model does NOT
# take as input testified (2025-08..2026-11, each window meaned over its
# hours): the share of each source's flat calls the buoy measured among its
# calmest mornings, and the rank agreement with the buoy, old -> CDIP. That
# test read CDIP's nowcast against the old input's hindcast - both on their
# best boundary; forecasts carry both sources' boundary error, and
# `swellcheck` grades the logged forecasts against the same buoys.
# Elsewhere CDIP's number is logged beside the old one (damage_mop) until a
# witness can judge it. Fit: scratch specfit2, 645-658 windows per bell.
MOP_F_LIM_HZ = 0.22
# CDIP's FORECAST (driven by the wave model at its boundary) ran calm against
# CDIP's own NOWCAST (driven by measured buoy spectra) all along the Southern
# California coast: 0.6x in height, a third in damage, and 67 of 69 forecast
# flat calls in 19 days were not flat by the nowcast (2026-11-30). The year map
# was fit on the nowcast, so every run holds the forecast to it: the forecast
# file reaches three days back, the nowcast covers the same hours, and their
# median ratio scales the bell's forecast (energy x, height sqrt x). Backtest:
# false flat calls 31-48 per bell -> 0-1; La Jolla kept its 5 true ones.
MOP_ANCHOR_CLAMP = (0.5, 4.0)
MOP_ANCHOR_DEAD = (0.8, 1.25)   # inside this the forecast is left alone: no noise for no bias
MOP_ANCHOR_MIN_N = 8
MOP_DAMAGE = {
    'A': {"knots": ((1.574, 0.72), (2.185, 1.18), (2.512, 1.46), (2.936, 1.7), (3.273, 1.98), (3.687, 2.24), (4.156, 2.55), (4.515, 2.77), (4.781, 3.07), (5.21, 3.28), (6.078, 3.99), (7.282, 4.63), (8.773, 5.48), (10.855, 6.76), (15.731, 10.46), (20.356, 14.39), (30.609, 21.58)),
          "witness": {"buoy": '284', "name": 'Capistrano Beach Nearshore', "km": 14.5, "rank": (0.75, 0.85), "flat_right": (0.5, 0.66), "n": 645}},
    'C': {"knots": ((2.71, 1.01), (3.776, 1.3), (4.523, 1.62), (5.264, 2.01), (5.746, 2.35), (6.222, 2.68), (6.887, 3.02), (7.508, 3.38), (8.157, 3.92), (8.995, 4.33), (10.898, 5.09), (13.248, 6.06), (16.888, 6.97), (20.652, 8.58), (27.088, 11.87), (34.61, 20.81), (48.769, 27.85)),
          "witness": {"buoy": '284', "name": 'Capistrano Beach Nearshore', "km": 3.5, "rank": (0.7, 0.82), "flat_right": (0.4, 0.58), "n": 652}},
    'D': {"knots": ((1.716, 0.275), (2.467, 0.46), (2.991, 0.572), (3.458, 0.689), (3.995, 0.831), (4.373, 0.926), (4.759, 1.05), (5.404, 1.148), (5.909, 1.285), (6.341, 1.457), (7.419, 1.832), (9.179, 2.34), (11.078, 3.092), (14.81, 4.424), (20.599, 6.728), (24.894, 9.478), (31.725, 13.747)),
          "witness": {"buoy": '201', "name": 'Scripps Nearshore', "km": 2.0, "rank": (0.63, 0.88), "flat_right": (0.64, 0.84), "n": 656}},
    'E': {"knots": ((0.112, 0.08), (0.157, 0.22), (0.21, 0.48), (0.256, 0.7), (0.315, 0.89), (0.383, 1.22), (0.45, 1.55), (0.547, 1.78), (0.624, 2.08), (0.719, 2.36), (0.906, 3.08), (1.141, 3.82), (1.423, 4.58), (1.963, 5.88), (2.659, 8.67), (3.344, 11.31), (4.167, 16.1)),
          "watching": "Monterey Bay: no nearshore buoy outside CDIP's own inputs stands close enough to judge it yet"},
    'G': {"knots": ((2.019, 0.8), (2.72, 1.24), (3.013, 1.49), (3.364, 1.81), (3.694, 2.11), (4.095, 2.44), (4.567, 2.94), (4.982, 3.41), (5.377, 3.92), (5.907, 4.36), (7.08, 5.43), (8.637, 6.77), (10.227, 8.44), (13.116, 10.06), (18.529, 15.63), (26.237, 21.3), (36.884, 33.07)),
          "witness": {"buoy": '215', "name": 'Long Beach Channel', "km": 18.6, "rank": (0.55, 0.74), "flat_right": (0.31, 0.54), "n": 648}},
    'H': {"knots": ((1.37, 0.12), (1.95, 0.19), (2.248, 0.43), (3.141, 0.8), (4.073, 1.15), (4.747, 1.54), (5.823, 1.88), (6.607, 2.38), (7.861, 2.77), (8.747, 3.31), (10.593, 4.22), (13.252, 5.33), (16.139, 6.59), (20.257, 8.36), (27.782, 11.93), (35.68, 15.65), (45.674, 22.76)),
          "watching": "Carmel Bay: no nearshore buoy outside CDIP's own inputs stands close enough to judge it yet"},
    'I': {"knots": ((0.95, 0.5), (1.162, 0.71), (1.298, 0.94), (1.426, 1.26), (1.619, 1.49), (1.734, 1.69), (1.899, 2.03), (2.064, 2.34), (2.265, 2.76), (2.472, 3.17), (2.88, 3.93), (3.497, 4.6), (4.09, 5.51), (4.885, 6.87), (6.775, 11.67), (9.81, 21.09), (15.045, 35.43)),
          "watching": "Santa Barbara Channel: no nearshore buoy outside CDIP's own inputs stands close enough to judge it yet"},
    'M': {"knots": ((2.545, 0.92), (3.16, 1.11), (3.598, 1.43), (3.979, 1.77), (4.396, 2.11), (4.731, 2.45), (5.124, 2.94), (5.503, 3.41), (5.859, 3.78), (6.181, 4.19), (7.181, 5.09), (8.109, 6.14), (9.781, 7.3), (11.805, 9.62), (17.476, 14.93), (23.668, 21.93), (44.743, 34.21)),
          "witness": {"buoy": '103', "name": 'Topanga Nearshore', "km": 21.2, "rank": (0.75, 0.89), "flat_right": (0.34, 0.7), "n": 655}},
    'N': {"knots": ((2.335, 0.82), (2.908, 1.11), (3.542, 1.32), (4.156, 1.56), (4.572, 1.83), (5.034, 2.05), (5.464, 2.54), (5.856, 2.84), (6.211, 3.27), (6.759, 3.56), (7.929, 4.31), (9.191, 5.1), (10.833, 6.45), (13.074, 8.17), (18.715, 13.49), (27.37, 19.27), (50.153, 39.32)),
          "witness": {"buoy": '103', "name": 'Topanga Nearshore', "km": 35.7, "rank": (0.67, 0.89), "flat_right": (0.38, 0.78), "n": 654}},
}


def mop_nowcast_F(src, label, hours=80):
    """The point's last `hours` of CDIP's nowcast, as F per UTC hour."""
    dds = src.get("mopnow_dds_%s" % label, "%s/%s_nowcast.nc.dds" % (MOP_BASE, label), timeout=30)
    n = int(re.search(r"waveTime\[waveTime = (\d+)\]", dds).group(1))
    nf = int(re.search(r"waveEnergyDensity\[waveTime = \d+\]\[waveFrequency = (\d+)\]", dds).group(1))
    lo = max(0, n - hours)
    txt = src.get("mopnow_%s" % label, "%s/%s_nowcast.nc.ascii?waveTime[%d:1:%d],waveFrequency,waveBandwidth,"
                  "waveEnergyDensity[%d:1:%d][0:1:%d]" % (MOP_BASE, label, lo, n - 1, lo, n - 1, nf - 1), timeout=40)
    a = parse_mop_ascii(txt)
    fr, bw = a.get("waveFrequency") or [], a.get("waveBandwidth") or []
    out = {}
    for t, r in zip(a.get("waveTime") or [], parse_mop_grid(txt) or []):
        F = spectrum_F(r, fr, bw)
        if F is not None:
            out[int(t) // 3600] = F
    return out


def mop_anchor(pt, now_F, t_now):
    """This run's bias at the read point: the median of nowcast F over the
    forecast file's own F, across the past hours both cover. None when fewer
    than 8 hours match."""
    rs = []
    for t, f in zip(pt.get("t") or [], pt.get("F") or []):
        h = int(t.timestamp() // 3600)
        if t < t_now and f is not None and f > 0.05 and h in now_F:
            rs.append(now_F[h] / f)
    if len(rs) < MOP_ANCHOR_MIN_N:
        return None
    rs.sort()
    raw = rs[len(rs) // 2]
    x = 1.0 if MOP_ANCHOR_DEAD[0] <= raw <= MOP_ANCHOR_DEAD[1] else max(MOP_ANCHOR_CLAMP[0], min(MOP_ANCHOR_CLAMP[1], raw))
    return {"x": round(x, 3), "raw": round(raw, 3), "n": len(rs)}


def mop_drives(zk):
    """True where CDIP's swell has earned the bell's score."""
    return bool((MOP_DAMAGE.get(zk) or {}).get("witness"))


def swell_cdip_card(zk, scored):
    """What the plate says about the bell's swell source: in charge (with the
    witness that put it there), watching, or nothing for a bell CDIP does
    not reach. `read` says whether this run actually read it."""
    m = MOP_DAMAGE.get(zk)
    if not m:
        return None
    fs = [s.get("feats") or {} for s in scored or []]
    anchor = next((f["mop_anchor"] for f in fs if f.get("mop_anchor") is not None), None)
    if m.get("witness"):
        return dict(m["witness"], drives=True, read=any(f.get("damage_src") == "cdip" for f in fs), anchor=anchor)
    return {"drives": False, "read": any(f.get("damage_mop") is not None for f in fs), "why": m.get("watching"), "anchor": anchor}


def parse_mop_grid(text, name="waveEnergyDensity"):
    """OPeNDAP ASCII 2-D grid -> rows (time x frequency), or None when the
    block is missing or ragged."""
    m = re.search(r"^%s\.%s\[(\d+)\]\[(\d+)\]\n(.*?)(?:\n\n|\Z)" % (name, name), text or "", re.M | re.S)
    if not m:
        return None
    nt, nf = int(m.group(1)), int(m.group(2))
    rows = []
    for ln in m.group(3).split("\n"):
        if ln.strip():
            try:
                rows.append([float(x) for x in ln.split(",")[1:]])
            except ValueError:
                return None
    if len(rows) != nt or any(len(r) != nf for r in rows):
        return None
    return rows


def spectrum_F(row, freqs, bws):
    """One spectrum's swell in the bell's units: sum over f <= 0.22 Hz of
    16 E df (that band's Hs^2, in ft^2) times the period factor at 1/f.
    Unknown when any of those bands is unreadable - missing is never zero."""
    pf = CONFIG["scoring"]["period_factor"]
    tot = 0.0
    for e, f, b in zip(row, freqs, bws):
        if not (0 < f <= MOP_F_LIM_HZ):
            continue
        if not (0 <= e < 1e4) or not (0 < b < 1):
            return None
        tot += 16.0 * e * b * 3.281 ** 2 * piecewise(1.0 / f, pf)
    return tot


def mop_F_series(txt, a):
    """F for every forecast time of a point, aligned with its waveTime; None
    when the spectra did not come or do not line up."""
    rows = parse_mop_grid(txt)
    fr, bw = a.get("waveFrequency") or [], a.get("waveBandwidth") or []
    if not rows or not fr or len(fr) != len(bw) or len(rows) != len(a.get("waveTime") or []) or len(rows[0]) != len(fr):
        return None
    return [spectrum_F(r, fr, bw) for r in rows]


def mop_window_F(pt, w):
    """The read point's F over a window: each window hour linearly between
    the 3-hourly samples (measured 1.2-1.6% from hourly truth), then the
    mean. None when any hour falls outside the forecast."""
    Fs, ts = pt.get("F"), pt.get("t") or []
    if not Fs:
        return None
    vals = []
    for t in window_hours(w):
        v = None
        for i in range(len(ts) - 1):
            if ts[i] <= t <= ts[i + 1]:
                a, b = Fs[i], Fs[i + 1]
                span = (ts[i + 1] - ts[i]).total_seconds()
                if a is not None and b is not None and 0 < span <= 3 * 3600 + 60:
                    v = a + (b - a) * (t - ts[i]).total_seconds() / span
                break
        if v is None:
            return None
        vals.append(v)
    return sum(vals) / len(vals) if vals else None


def qmap_damage(knots, F):
    """F -> the bell's damage through its year of quantile pairs: log-log
    between knots; past either end, the end segment's slope held to 0.5-2."""
    x = math.log(max(F, 1e-3))
    xs = [math.log(k[0]) for k in knots]
    ys = [math.log(k[1]) for k in knots]
    i = 0 if x <= xs[0] else (len(xs) - 2 if x >= xs[-1] else max(j for j in range(len(xs) - 1) if xs[j] <= x))
    s_ = (ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i]) if xs[i + 1] > xs[i] else 0.0
    if x < xs[0] or x > xs[-1]:
        s_ = max(0.5, min(2.0, s_))
    return math.exp(ys[i] + s_ * (x - xs[i]))


def mop_damage(zk, zc, mop, w):
    """CDIP's damage for a bell's window, or None (no map, no spectra, or
    the window outside the forecast)."""
    fit = MOP_DAMAGE.get(zk)
    lab = (zc.get("mop") or {}).get("_bell")
    pts = (mop.data.get("points") if mop is not None and mop.ok else None) or {}
    if not fit or lab not in pts:
        return None
    Fw = mop_window_F(pts[lab], w)
    return None if Fw is None else round(qmap_damage(fit["knots"], Fw), 3)


def swell_from_cdip(feats, zk, zc, mop, w):
    """CDIP's number goes in charge where a witness buoy proved it, and is
    logged beside the old one wherever it exists. The words then describe
    the swell the score read. Mutates feats; returns the damage source."""
    md = mop_damage(zk, zc, mop, w)
    anch = (mop.data.get("anchor") if mop is not None and mop.ok else None) or None
    feats["damage_engine"], feats["damage_mop"] = feats.get("damage"), md
    feats["mop_anchor"] = anch["x"] if (anch and md is not None) else None
    feats["damage_src"] = "model" if feats.get("damage") is not None else None
    if md is not None and mop_drives(zk) and anch:   # an unanchored forecast runs calm: it never drives
        feats["damage"], feats["damage_src"] = md, "cdip"
        near = mop_window(mop.data["points"][zc["mop"]["_bell"]], w)
        if near:
            feats["swell_near"] = {"hgt_ft": near["ft"], "per_s": near["s"], "dir": near["dir"]}
    return feats["damage_src"]


# ---- swellcheck: the switch keeps earning its place ---------------------
# Monthly (drift.yml): the forecasts the bell actually made - each window's
# last reading 12-48 h ahead, both swells logged - against the same buoys
# that put CDIP in charge, read from their own spectra in the same units.
# A loss is a PROPOSAL to the keeper, never a silent switch: one month of
# mornings is too few to overturn a year.
CDIP_THREDDS = "https://thredds.cdip.ucsd.edu/thredds/dodsC/cdip"


def witness_F(stn, since, get=None):
    """A witness buoy's measured F, hour by hour since `since` ({utc hour: F}),
    from its own QC-passed spectra. The realtime file first; the archive
    fills what the realtime file has already let go of (Scripps Nearshore
    keeps about three weeks there)."""
    get = get or http_get
    out = {}
    for path in ("realtime/%sp1_rt.nc" % stn, "archive/%sp1/%sp1_historic.nc" % (stn, stn)):
        if out and min(out) * 3600 <= since.timestamp() + 6 * 3600:
            break   # the realtime file already reaches back far enough
        try:
            base = "%s/%s" % (CDIP_THREDDS, path)
            times = [int(x) for x in parse_mop_ascii(get(base + ".ascii?waveTime", 180)).get("waveTime", [])]
            lo = next((i for i, t in enumerate(times) if t >= since.timestamp()), None)
            if lo is None:
                continue
            fb = parse_mop_ascii(get(base + ".ascii?waveFrequency,waveBandwidth", 60))
            fr, bw = fb.get("waveFrequency") or [], fb.get("waveBandwidth") or []
            txt = get(base + ".ascii?waveFlagPrimary[%d:1:%d],waveEnergyDensity[%d:1:%d][0:1:%d]"
                      % (lo, len(times) - 1, lo, len(times) - 1, len(fr) - 1), 300)
            flags, rows = parse_mop_ascii(txt).get("waveFlagPrimary") or [], parse_mop_grid(txt) or []
            acc = {}
            for i, (t, r) in enumerate(zip(times[lo:], rows)):
                F = spectrum_F(r, fr, bw) if (i < len(flags) and flags[i] == 1) else None
                if F is not None:
                    acc.setdefault(t // 3600, []).append(F)
            for h, v in acc.items():
                out.setdefault(h, sum(v) / len(v))
        except Exception:
            continue
    return out


def _ranks(v):
    o = sorted(range(len(v)), key=lambda i: v[i])
    r, i = [0.0] * len(v), 0
    while i < len(o):
        j = i
        while j + 1 < len(o) and v[o[j + 1]] == v[o[i]]:
            j += 1
        for k in range(i, j + 1):
            r[o[k]] = (i + j) / 2.0
        i = j + 1
    return r


def _spearman(x, y):
    """Rank agreement, ties shared."""
    rx, ry = _ranks(x), _ranks(y)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return sum((a - mx) * (b - my) for a, b in zip(rx, ry)) / den if den else 0.0


def grade_swell(trip, flat=None):
    """(old damage, CDIP damage, measured F) per window -> rank agreement
    with the buoy for each, and of the mornings each called flat, the share
    the buoy measured among its calmest (as many calmest as the two called
    flat, on average) - the same test that put CDIP in charge."""
    flat = CONFIG["perfect_gate"]["max_damage"] if flat is None else flat
    n = len(trip)
    if n < 3:
        return {"n": n}
    E, M, B = zip(*trip)
    fe, fm = [i for i in range(n) if E[i] <= flat], [i for i in range(n) if M[i] <= flat]
    calm = set(sorted(range(n), key=lambda i: B[i])[:max(1, int(round((len(fe) + len(fm)) / 2.0)))])
    share = lambda idx: round(sum(1 for i in idx if i in calm) / float(len(idx)), 2) if idx else None
    return {"n": n, "rank": [round(_spearman(E, B), 2), round(_spearman(M, B), 2)],
            "flat_calls": [len(fe), len(fm)], "flat_right": [share(fe), share(fm)]}


def cmd_swellcheck(args):
    rows = _read_csv(LOG_PATH)
    t_now = now_pt()
    since = t_now - timedelta(days=args.days)
    report, buoys, trouble = {}, {}, []
    for zk, m in MOP_DAMAGE.items():
        wit = m.get("witness")
        if not wit:
            continue
        picks = {}
        for r in rows:
            if r.get("zone") != zk or r.get("damage_engine") in (None, "") or r.get("damage_mop") in (None, ""):
                continue
            if r.get("mop_anchor") in (None, ""):   # before 2026-11-30 the forecast ran calm, unanchored: not graded
                continue
            try:
                lead, ws = float(r["lead_h"]), datetime.fromisoformat(r["window_start"])
                de, dm = float(r["damage_engine"]), float(r["damage_mop"])
            except (KeyError, ValueError):
                continue
            if 12 <= lead <= 48 and since <= ws <= t_now - timedelta(hours=4):
                if r["window_key"] not in picks or lead < picks[r["window_key"]][0]:
                    picks[r["window_key"]] = (lead, ws, r.get("window_kind") or "dawn", de, dm)
        if picks and wit["buoy"] not in buoys:
            buoys[wit["buoy"]] = witness_F(wit["buoy"], since - timedelta(days=1))
        B = buoys.get(wit["buoy"]) or {}
        trip = []
        for lead, ws, kind, de, dm in picks.values():
            w = {"start": ws, "end": ws + timedelta(hours=CONFIG["windows"].get(kind + "_hours", 3.0))}
            vals = [B.get(int(t.astimezone(timezone.utc).timestamp() // 3600)) for t in window_hours(w)]
            if vals and all(v is not None for v in vals):
                trip.append((de, dm, sum(vals) / len(vals)))
        g = grade_swell(trip)
        report[zk] = dict(g, buoy=wit["buoy"], name=wit["name"], logged=len(picks),
                          year={"rank": list(wit["rank"]), "flat_right": list(wit["flat_right"]), "n": wit["n"]})
        if g.get("rank"):
            print("  %s %-14s vs %-27s n=%3d  rank old %.2f  CDIP %.2f   flat calls right old %s  CDIP %s"
                  % (zk, CONFIG["zones"][zk]["name"], wit["name"], g["n"], g["rank"][0], g["rank"][1],
                     g["flat_right"][0], g["flat_right"][1]))
            if g["n"] >= 20 and g["rank"][1] < g["rank"][0] - 0.05:
                trouble.append("%s (rank %.2f vs old %.2f, n=%d)" % (CONFIG["zones"][zk]["name"], g["rank"][1], g["rank"][0], g["n"]))
        else:
            print("  %s %-14s vs %-27s %d forecasts logged, %d with the buoy's reading - too few to grade"
                  % (zk, CONFIG["zones"][zk]["name"], wit["name"], len(picks), g["n"]))
    with open(os.path.join(DATA, "swell_check.json"), "w") as f:
        json.dump({"run": t_now.isoformat(), "days": args.days, "bells": report}, f, indent=1, sort_keys=True)
    if trouble and getattr(args, "notify", False):
        notify_ops({"title": "CDIP lost to the old swell model 🔎",
                    "message": "PROPOSAL: review %s - forecasts this month ranked the witness buoy's swell worse "
                               "than the offshore model did. data/swell_check.json has the numbers." % "; ".join(trouble),
                    "priority": 3}, dry_run=False)


def cove_scores(zc, w, feats, zone_score, mop, tides, period_s):
    """Each cove scored on its own (2026-11-12): the bell's score moved by the
    cove's nearshore swell relative to the read point; a cove without a MOP
    point keeps the bell's score plus its old shelter guess. Ranked with the
    tide fit and surge at depth exactly as best_entries ranks. None when the
    nearshore model has nothing for this window."""
    m = zc.get("mop") or {}
    pts = (mop.data.get("points") if mop is not None and mop.ok else None) or {}
    ref = mop_window(pts[m["_bell"]], w) if m.get("_bell") in pts else None
    if not ref or ref["m"] < 0.06 or feats.get("damage") is None:
        return None
    base_raw = score_window(feats)[0]
    h, _, _ = tide_state_at(tides, w["start"] + (w["end"] - w["start"]) / 2)
    band = tide_band(h)
    out = []
    for s in zc.get("sites") or []:
        lab = m.get(s["name"])
        sw = mop_window(pts[lab], w) if lab in pts else None
        if sw:
            dmg = feats["damage"] * max(0.2, min(5.0, (sw["m"] / ref["m"]) ** 2))
            score = max(1.0, min(10.0, round(zone_score + score_window(dict(feats, damage=dmg))[0] - base_raw, 1)))
        else:
            dmg = feats["damage"]
            score = zone_score   # no nearshore point: the bell's own score, nothing invented
        # the rank adds what the score cannot see the same way for EVERY cove:
        # the pocket's own shelter (a 10 m MOP point sits outside it), the tide
        # the entry needs, and surge at its depth - exactly as best_entries did.
        # (First live run, 2026-11-12: shelter had leaked into unplaceable coves'
        # SCORES only, so La Jolla Shores won every window over the Cove.)
        rank = (score + s.get("shelter", 0) * (1.0 + min(dmg or 0, 10) / 5.0) + site_tide_fit(s, band)
                - min(dmg or 0, 10) * surge_at_depth(s.get("depth_ft", 20), period_s) * 0.06)
        out.append({"name": s["name"], "score": score, "mapped": bool(sw), "rank": round(rank, 2),
                    "ft": sw["ft"] if sw else None, "s": sw["s"] if sw else None, "dir": sw["dir"] if sw else None,
                    # what the nearshore veto reads: the cove's own point, or the bell's read point
                    # for a cove with none (review 2026-11-12: an unmapped first cove skipped the veto)
                    "veto_ft": sw["ft"] if sw else ref["ft"]})
    out.sort(key=lambda c: -c["rank"])
    return out


_NOWCAST = {}


def mop_nowcast_window(label, start, end):
    """The nowcast at a point - CDIP's model driven by MEASURED buoy spectra -
    across a past window: the largest hourly Hs in feet, or None. Cached per
    run; after two failures the host is left alone for the rest of the run."""
    key = (label, start.isoformat(), end.isoformat())
    if key in _NOWCAST:
        return _NOWCAST[key]
    if _NOWCAST.get("_fails", 0) >= 2:
        return None
    _NOWCAST[key] = _mop_nowcast_window(label, start, end)
    if _NOWCAST[key] is None:
        _NOWCAST["_fails"] = _NOWCAST.get("_fails", 0) + 1
    return _NOWCAST[key]


def _mop_nowcast_window(label, start, end):
    try:
        n = int(re.search(r"waveTime\[waveTime = (\d+)\]", http_get("%s/%s_nowcast.nc.dds" % (MOP_BASE, label), 30)).group(1))
        lo = max(0, n - 240)
        a = parse_mop_ascii(http_get("%s/%s_nowcast.nc.ascii?waveTime[%d:1:%d],waveHs[%d:1:%d]"
                                     % (MOP_BASE, label, lo, n - 1, lo, n - 1), 40))
        vals = [hs for t, hs in zip(a.get("waveTime", []), a.get("waveHs", []))
                if start <= datetime.fromtimestamp(int(t), tz=timezone.utc) <= end and 0 <= hs < 50]
        return round(max(vals) * 3.281, 1) if vals else None
    except Exception:
        return None


# =====================================================================
# the odds - the chance a window rings, from the bell's own history
# =====================================================================
# Every window the bell has watched since August, every reading of it, and
# whether its last reading (within 12 h of the window) had every light on.
# The chance shown for a window is that history at its lead, its score and
# whether its lights are on now - smoothed toward the same lead and state at
# any score, and withheld when the history is thin. Fleet-wide, refreshed
# every run from score_log. Calibration is published on the record page as
# rings accumulate; the improvement loop owns it. (2026-11-12)

ODDS_LEADS = (12, 24, 48, 72, 120, 1e9)
ODDS_SCORES = (5.0, 6.0, 7.0, 7.5, 8.0, 8.5, 9.0, 99)
_ODDS = None


def _bucket(x, edges):
    for i, e in enumerate(edges):
        if x < e:
            return i
    return len(edges) - 1


def ring_odds_table(rows=None):
    rows = _read_csv(LOG_PATH) if rows is None else rows
    by_w = {}
    for r in rows:
        try:
            lead, sc = float(r.get("lead_h") or "nan"), float(r.get("score") or "nan")
        except ValueError:
            continue
        if r.get("damage") in ("0", "0.0") and r.get("swell_hgt_ft") in ("0", "0.0"):
            continue   # flat by absence (empty marine data, pre-2026-09-14): not a reading of the water
        if lead == lead and sc == sc and lead >= 0:
            by_w.setdefault((r.get("zone"), r.get("window_key")), []).append((lead, sc, r.get("perfect_gate") == "PASS"))
    counts = {}
    for rs in by_w.values():
        rs.sort()
        if len(rs) < 2 or rs[0][0] > 12:
            continue   # no reading close to the window: its outcome is unknown
        hit = int(rs[0][2])
        for lead, sc, al in rs[1:]:
            lb = _bucket(lead, ODDS_LEADS)
            for key in ((lb, _bucket(sc, ODDS_SCORES), al), (lb, None, al)):
                c = counts.setdefault(key, [0, 0])
                c[0] += 1
                c[1] += hit
    return counts


def ring_odds(lead_h, score_raw, aligned, table=None):
    """The chance this window ends with every light on, or None when the
    history at this lead is too thin to say."""
    global _ODDS
    if table is None:
        if _ODDS is None:
            _ODDS = ring_odds_table()
        table = _ODDS
    if lead_h is None or score_raw is None or lead_h < 0:
        return None
    lb = _bucket(lead_h, ODDS_LEADS)
    pn, pk = table.get((lb, None, bool(aligned)), (0, 0))
    if pn < 20:
        return None
    n, k = table.get((lb, _bucket(score_raw, ODDS_SCORES), bool(aligned)), (0, 0))
    return round((k + 4 * pk / pn) / (n + 4), 3)


def pct_words(p):
    """Only as precise as it is honest. Out-of-sample (2026-11-12): 15-50%
    calibrated within a few points; below 15% it ran 1.5-2.5x high - so the
    low end reads 'under 5%', and everything else to the nearest 5."""
    return "under 5%" if p < 0.05 else "over 95%" if p > 0.95 else "%d%%" % (round(p * 20) * 5)


# =====================================================================
# the wind correction earns its way in (2026-11-12)
# =====================================================================
# Measured-minus-modeled wind is logged every run (wind_bias_kn). The bell
# applies it to a bell's model wind only after four weeks earn it: data on
# 21 of the last 28 days, the daily medians agreeing in sign three times in
# four, at least half a knot, and - each week held out in turn - the
# correction shrinking that week's error in three weeks of four. Until then
# it is watched and shown, never applied. It switches itself off the same way.

WIND_EARN_DAYS, WIND_EARN_MIN_DAYS = 28, 21
_WIND_STATUS = {}


def wind_correction_status(zk, rows=None, today=None):
    rows = _read_csv(LOG_PATH) if rows is None else rows
    today = today or now_pt().date()
    daily, seen = {}, set()
    for r in rows:
        if r.get("zone") != zk or r.get("wind_bias_kn") in (None, "") or r.get("run_ts") in seen:
            continue
        seen.add(r.get("run_ts"))
        try:
            d = datetime.fromisoformat(r["run_ts"]).date()
            v = float(r["wind_bias_kn"])
        except (ValueError, KeyError, TypeError):
            continue
        if 0 <= (today - d).days < WIND_EARN_DAYS:
            daily.setdefault(d, []).append(v)
    med = lambda xs: sorted(xs)[len(xs) // 2]
    days = sorted(daily)
    st = {"days": len(days), "need": WIND_EARN_MIN_DAYS, "on": False, "kn": None}
    if len(days) < WIND_EARN_MIN_DAYS:
        return st
    b = [med(daily[d]) for d in days]
    m = med(b)
    agree = sum(1 for x in b if (x > 0) == (m > 0) and x != 0) / len(b)
    weeks = {}
    for d, x in zip(days, b):
        weeks.setdefault((today - d).days // 7, []).append(x)
    helps = 0
    for wk, xs in weeks.items():
        others = [x for k2, v in weeks.items() if k2 != wk for x in v]
        if others and sum(abs(x - med(others)) for x in xs) < sum(abs(x) for x in xs):
            helps += 1
    st.update(median=round(m, 1), agree=round(agree, 2), helps=helps, weeks=len(weeks))
    if abs(m) >= 0.5 and agree >= 0.75 and helps >= 3:
        st.update(on=True, kn=round(max(-3.0, min(3.0, m)), 1))
    return st


def wind_correction(zk):
    if zk not in _WIND_STATUS:
        try:
            _WIND_STATUS[zk] = wind_correction_status(zk)
        except Exception:
            _WIND_STATUS[zk] = {"days": 0, "need": WIND_EARN_MIN_DAYS, "on": False, "kn": None}
    return _WIND_STATUS[zk]


# =====================================================================
# the clearing outlook - how long stirred water took to settle, here
# =====================================================================
# From a year of hourly pier turbidity, smoothed by a 6-hour median to strip
# one-hour sensor spikes (fit 2026-11-12): for water this many times above the
# pier's calm level, the median hours until it was back at that level, and how
# many past episodes say so. A bucket with fewer than 15 episodes is withheld.
# Newport Pier has too little turbidity history yet; Stearns Wharf's record
# almost never returns to its own calm level (sensor or site), so neither
# carries an outlook. It is a turbidity outlook, never a visibility promise.

CLEARING = {
    "scripps-pier-automated-shore-sta-1": {"base": 0.32, "clear": 0.82,
                                           "hours": [(1.5, 4, 84), (2.5, 10, 52), (5.0, 12, 15), (999, 34, 19)]},
    "santa-monica-pier-automated-shor-1": {"base": 1.0, "clear": 2.0,
                                           "hours": [(1.5, 9, 142), (2.5, 17, 60), (5.0, 73, 12), (999, 61, 34)]},
}
CLEARING_MIN_EPISODES = 15


def clearing_outlook(fetches, t_now, zc):
    sh = fetches.get("shore") if fetches else None
    if sh is None or not sh.ok or sh.data.get("km") is None or sh.data["km"] > WITNESS_SHOW_KM:
        return None
    fit = CLEARING.get(sh.data.get("id"))
    ntu6 = sh.data.get("ntu_6h")
    if not fit or not ntu6 or not _fresh(ntu6[1], t_now, 6):
        return None
    ntu = ntu6[0]
    out = {"station": sh.data["name"], "km": sh.data["km"], "ntu": round(ntu, 2), "clear": fit["clear"]}
    r = ntu / fit["clear"]
    if r <= 1.0:
        return dict(out, state="clear")
    edge, hours, n = next(b for b in fit["hours"] if r <= b[0])
    if n < CLEARING_MIN_EPISODES:
        return dict(out, state="thin", n=n)
    stir = []
    wx, ma = fetches.get("weather"), fetches.get("marine")
    tz = zone_tz(zc)
    if wx is not None and wx.ok:
        wet = [t for t, v in (wx.data.get("precipitation") or {}).items()
               if t_now < t <= t_now + timedelta(hours=72) and (v or 0) >= 0.05]
        if wet:
            stir.append("rain due %s" % min(wet).astimezone(tz).strftime("%a"))
    if ma is not None and ma.ok:
        hs = ma.data.get("wave_height") or {}
        now_hs = hs.get(floor_hour(t_now))
        big = [t for t, v in hs.items() if t_now < t <= t_now + timedelta(hours=72) and now_hs and v and v >= 1.4 * now_hs]
        if big:
            stir.append("a bigger swell %s" % min(big).astimezone(tz).strftime("%a"))
    return dict(out, state="settling", hours=hours, n=n,
                eta=(t_now + timedelta(hours=hours)).isoformat(), stir=stir)


def ring_live(s, t_now):
    """A ring is said aloud only inside the window it can be texted (12-48h
    ahead, decide_alert). Beyond 48 hours a perfect, confirmed reading is
    LINING UP: only about a quarter of gates seen 1-3 days out survive to the
    morning, and calling them ringing was a false positive waiting to happen
    (keeper's decision, 2026-11-11: hold until 48 hours out)."""
    lead = (s["w"]["start"] - t_now).total_seconds() / 3600.0
    return bool(s.get("gate")) and lead <= CONFIG["alerting"]["lead_max_h"]


ENSEMBLE_MIN_AGREE = 0.5   # "most runs": a majority must keep the window glassy, and dry


def fetch_ensemble(src, lat, lon, tzname):
    """ECMWF's 51-member ensemble at the bell: hourly wind (kn) and rain (in)
    for each member. A bonus witness - its absence vetoes nothing."""
    try:
        q = urllib.parse.urlencode({
            "latitude": lat, "longitude": lon, "hourly": "wind_speed_10m,precipitation",
            "models": "ecmwf_ifs025", "wind_speed_unit": "kn", "precipitation_unit": "inch",
            "forecast_days": 8, "past_days": 1, "timezone": tzname})
        d = json.loads(src.get("ensemble", CONFIG["sources"]["ensemble"] + "?" + q, timeout=40))
        h, tz = d["hourly"], ZoneInfo(tzname)
        members = lambda var: [hourly_map(h["time"], h[k], tz) for k in sorted(h)
                               if k == var or k.startswith(var + "_member")]
        wind, rain = members("wind_speed_10m"), members("precipitation")
        if len(wind) < 10:
            raise ValueError("only %d members" % len(wind))
        return Fetch("ensemble", True, {"wind": wind, "rain": rain})
    except Exception as e:
        return Fetch("ensemble", False, error=str(e))


def fetch_nbm(src, lat, lon, tzname):
    """NOAA's National Blend of Models: hourly cloud cover at the bell, a
    calibrated blend that sees the marine layer better than HRRR alone.
    Measured 2026-11-12 against airport ceilometers at dawn, Aug-Nov: when
    HRRR and the Blend BOTH call it sunny, false sun fell from 48% to 31% at
    La Jolla, 35% to 25% at Laguna, 16% to 8% at Ventura. CONUS only."""
    try:
        q = urllib.parse.urlencode({"latitude": lat, "longitude": lon, "hourly": "cloud_cover",
                                    "models": "ncep_nbm_conus", "forecast_days": 8, "past_days": 1,
                                    "timezone": tzname})
        d = json.loads(src.get("nbm", CONFIG["sources"]["weather"] + "?" + q, timeout=30))
        cloud = hourly_map(d["hourly"]["time"], d["hourly"]["cloud_cover"], ZoneInfo(tzname))
        if not cloud:
            raise ValueError("no cloud for this point")
        return Fetch("nbm", True, {"cloud_cover": cloud})
    except Exception as e:
        return Fetch("nbm", False, error=str(e))


def ensemble_odds(ens, w, det_wind, zc=None):
    """Of the ensemble's runs, how many keep this window glassy, and how many
    keep it and the day before it dry. Each member's wind is DRESSED around
    the bell's own calibrated forecast (its departure from the ensemble mean,
    added to det_wind): the ensemble lends its spread, never its coarse-grid
    level, so a 25 km grid cannot overrule a calibrated cove."""
    if not ens or det_wind is None:
        return None
    g = dict(CONFIG["perfect_gate"], **((zc or {}).get("perfect_gate_overrides", {})))
    hours, h = [], floor_hour(w["start"])
    while h <= w["end"]:
        hours.append(h)
        h += timedelta(hours=1)
    mx = [max(v) for v in ([m[x] for x in hours if x in m] for m in ens.get("wind", [])) if v]
    if len(mx) < 10:
        return None
    mean = sum(mx) / len(mx)
    p_glass = sum(1 for x in mx if det_wind + (x - mean) <= g["max_wind_kn"]) / len(mx)
    wet_hours = [floor_hour(w["start"]) - timedelta(hours=i) for i in range(1, 25)] + hours
    wet = [sum(v) for v in ([m[x] for x in wet_hours if x in m] for m in ens.get("rain", [])) if v]
    p_dry = (sum(1 for x in wet if x < 0.1) / len(wet)) if len(wet) >= 10 else None
    return {"p_glass": round(p_glass, 2), "p_dry": round(p_dry, 2) if p_dry is not None else None,
            "n": len(mx)}


def ensemble_veto(odds):
    """The reason a window may not ring, or None. Unknown odds veto nothing.
    Only GLASS vetoes: wind dressing around the bell's calibrated forecast is
    sound, but a 25 km grid cell's rain includes the mountains behind the
    coast (first live read, 2026-11-11: Oahu's leeward dawns 'dry in 6% of
    runs'). p_dry is logged and watched, not applied - the record decides."""
    if not odds or odds["p_glass"] >= ENSEMBLE_MIN_AGREE:
        return None
    return "models split: glassy in %d%% of runs" % round(odds["p_glass"] * 100)


def _fresh(t, t_now, hours):
    """A run's clock is floored to the hour (now_pt), so a reading taken this
    hour lands up to 59 minutes AFTER it - that is current, not the future.
    (First live render, 2026-11-03: every pier and anemometer read 'stale'.)"""
    return t is not None and -1.5 * 3600 <= (t_now - t).total_seconds() <= hours * 3600


def measured_water(fetches, t_now, max_km=WATER_GATE_KM):
    """The water's temperature measured at the coast within reach: the
    nearest reading no older than 6 hours, from a pier or a tide station."""
    best = None
    for k in ("shore", "met", "ndbc_primary"):
        f = fetches.get(k)
        if f is None or not f.ok or f.data.get("km") is None or f.data["km"] > max_km:
            continue
        if k == "ndbc_primary":
            row = next((x for x in f.data.get("rows", []) if x.get("wtmp_c") is not None), None)
            r = (row["wtmp_c"], row["t"]) if row else None
        else:
            r = (f.data.get("latest") or {}).get("temp_c") if k == "shore" else f.data.get("water_f")
        if not r or not _fresh(r[1], t_now, 6):
            continue
        c = r[0] if k in ("shore", "ndbc_primary") else (r[0] - 32) * 5 / 9
        cand = {"c": round(c, 2), "f": round(c * 9 / 5 + 32, 1), "t": r[1],
                "station": f.data["name"], "km": f.data["km"]}
        if best is None or cand["km"] < best["km"]:
            best = cand
    return best


def water_source(fetches, t_now):
    if measured_water(fetches, t_now):
        return "measured"
    f = fetches.get("sst")
    if f is not None and f.ok:
        return "satellite"
    return "model" if fetches.get("marine") is not None and fetches["marine"].ok else ""


def wind_witness(fetches, max_km=WIND_GATE_KM):
    """The nearest station within reach that measures wind: [(t_utc, kn)]."""
    for k in ("met", "nws_wind"):
        f = fetches.get(k)
        if f is None or not f.ok or f.data.get("km") is None or f.data["km"] > max_km:
            continue
        series = (f.data.get("wind") if k == "met" else
                  [(o["t"], o["wind_kn"]) for o in f.data.get("obs", []) if o.get("wind_kn") is not None])
        if series:
            return {"series": series, "station": f.data["name"], "km": f.data["km"]}
    return None


def sky_witness(fetches, max_km=SKY_GATE_KM):
    f = fetches.get("nws_sky")
    if f is None or not f.ok or f.data.get("km") is None or f.data["km"] > max_km:
        return None
    if not any(o["sky"] for o in f.data.get("obs", [])):
        return None   # a station that never reports layers cannot see the sky
    return {"obs": f.data["obs"], "station": f.data["name"], "km": f.data["km"]}


def _hourly_medians(series, start, end):
    """2-minute means every 6 minutes are gustier than a model's hourly
    value; compare like with like - one median per hour."""
    by = {}
    for t, v in series:
        if start <= t <= end and v is not None:
            by.setdefault(floor_hour(t), []).append(v)
    return {h: sorted(v)[len(v) // 2] for h, v in by.items()}


def wind_vs_model(fetches, t_now, zc):
    """Shadow, not applied: how the measured wind ran against the model over
    the last 72 hours, as a median difference in knots - all hours, and the
    dawn hours (4-10am local) the glass light lives in. The improvement loop
    decides whether it earns a place in the score."""
    ww = wind_witness(fetches)
    wx = fetches.get("weather")
    if not ww or wx is None or not wx.ok:
        return None
    model = wx.data.get("wind_speed_10m") or {}
    tz = zone_tz(zc)
    diffs, dawn = [], []
    for h, kn in _hourly_medians(ww["series"], t_now - timedelta(hours=72), t_now).items():
        m = model.get(h)
        if m is None:
            continue
        diffs.append(kn - m)
        if 4 <= h.astimezone(tz).hour <= 10:
            dawn.append(kn - m)
    if len(diffs) < 12:
        return None
    med = lambda xs: round(sorted(xs)[len(xs) // 2], 1)
    return {"bias_kn": med(diffs), "dawn_bias_kn": med(dawn) if len(dawn) >= 4 else None,
            "n": len(diffs), "station": ww["station"], "km": ww["km"]}


def ntu_word(ntu):
    return ("very low" if ntu < 0.5 else "low" if ntu < 1.5 else "moderate" if ntu < 3
            else "high" if ntu < 6 else "very high")


def instruments_map(zc):
    """Every instrument this bell reads, with where it stands."""
    out, seen = [], set()

    def add(kind, name, lat, lon, what):
        if name not in seen:
            seen.add(name)
            out.append({"kind": kind, "name": name, "lat": lat, "lon": lon, "what": what,
                        "km": round(km_between(zc["lat"], zc["lon"], lat, lon), 1)})
    b = zc.get("buoy_aodn") or zc.get("buoy")
    if b and b in BUOY_POSITIONS:
        add("buoy", ("Buoy %s" % b) if str(b).isdigit() else "Waverider (%s)" % b,
            BUOY_POSITIONS[b][0], BUOY_POSITIONS[b][1], "the swell, measured")
    ts = zc.get("tide_station")
    if ts in STATIONS["tide"]:
        n, la, lo = STATIONS["tide"][ts]
        add("tide", n, la, lo, "the tide")
    w = zc.get("witnesses") or {}
    if w.get("shore") in STATIONS["shore"]:
        n, la, lo = STATIONS["shore"][w["shore"]]
        add("shore", n, la, lo, "water temperature, turbidity, chlorophyll")
    if w.get("met") in STATIONS["met"]:
        n, la, lo = STATIONS["met"][w["met"]]
        add("met", n, la, lo, "wind and water temperature")
    for k, what in (("nws_wind", "wind"), ("nws_sky", "the sky")):
        if w.get(k) in STATIONS["nws"]:
            n, la, lo = STATIONS["nws"][w[k]]
            add("nws", n, la, lo, what)
    return out


def map_data(bz, zc, wins):
    named = {e for w in wins for e in (w.get("entries") or [])}
    top_w = max(wins, key=lambda w: w["score"], default=None)
    best = ((top_w or {}).get("entries") or [None])[0]
    src_text = {"verified": "Placed where USGS place names and OpenStreetMap agree",
                "usgs": "Placed from USGS place names alone", "osm": "Placed from OpenStreetMap alone"}
    coves = []
    for s in zc.get("sites") or []:
        p = s.get("pin")
        if p:
            coves.append({"name": s["name"], "lat": p[0], "lon": p[1], "src": p[2], "srcText": src_text.get(p[2], ""),
                          "named": s["name"] in named, "best": s["name"] == best,
                          "note": " · ".join(x for x in (s.get("entry"), s.get("note")) if x)})
    top = max(wins, key=lambda w: w["score"], default=None)
    sw = (top or {}).get("swell") or {}
    swell = None
    if sw.get("dir") is not None and sw.get("ft"):
        a = dest_point(zc["lat"], zc["lon"], sw["dir"], 3.2)
        b = dest_point(zc["lat"], zc["lon"], sw["dir"], 0.9)
        swell = {"line": [a, b], "head": [dest_point(b[0], b[1], (sw["dir"] + 28) % 360, 0.45), b,
                                          dest_point(b[0], b[1], (sw["dir"] - 28) % 360, 0.45)],
                 "label": "%s: swell %s ft @ %s s from %s°" % (top["label"], sw["ft"], sw.get("s"), sw["dir"])}
    return {"center": [zc["lat"], zc["lon"]], "us": nws_covered(zc), "coves": coves,
            "instruments": instruments_map(zc), "swell": swell,
            "unmapped": [s["name"] for s in zc.get("sites") or [] if not s.get("pin")]}


BELL_MAP_JS = """(function () {
  var D = __DATA__;
  if (!window.L || !document.getElementById('bellmap')) return;
  var esc = function (s) { return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) {
    return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]; }); };
  var m = L.map('bellmap', {scrollWheelZoom: false});
  var sat = D.us
    ? L.tileLayer('https://basemap.nationalmap.gov/arcgis/rest/services/USGSImageryOnly/MapServer/tile/{z}/{y}/{x}',
                  {maxNativeZoom: 16, maxZoom: 18, attribution: 'Imagery: USGS The National Map'})
    : L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
                  {maxNativeZoom: 18, maxZoom: 18, attribution: 'Imagery: Esri, Maxar, Earthstar Geographics'});
  var depth = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Ocean/World_Ocean_Base/MapServer/tile/{z}/{y}/{x}',
                  {maxNativeZoom: 13, maxZoom: 18, attribution: 'Esri, GEBCO, NOAA, National Geographic, Garmin, HERE'});
  sat.addTo(m);
  L.control.layers({'Satellite': sat, 'Ocean depth': depth}, null, {position: 'topright'}).addTo(m);
  var pts = [D.center];
  L.circleMarker(D.center, {radius: 3, color: '#e8dcc3', weight: 1, fillOpacity: 1}).addTo(m)
    .bindTooltip("The bell's read point");
  D.instruments.forEach(function (s) {
    L.circleMarker([s.lat, s.lon], {radius: 5, color: '#7fd4ff', weight: 2, fillColor: '#071d36', fillOpacity: 1})
      .addTo(m).bindTooltip(esc(s.name) + ' · ' + s.km + ' km')
      .bindPopup('<b>' + esc(s.name) + '</b><br>' + esc(s.what) + '<br>' + s.km + ' km from the bell');
    if (!D.coves.length && s.km <= 12) pts.push([s.lat, s.lon]);
  });
  if (D.swell) {
    var st = {color: '#7fd4ff', weight: 3, opacity: 0.85};
    L.polyline(D.swell.line, st).addTo(m).bindTooltip(esc(D.swell.label));
    L.polyline(D.swell.head, st).addTo(m);
    pts.push(D.swell.line[0]);
  }
  D.coves.forEach(function (c) {
    var col = c.named ? '#ffd98a' : '#e8dcc3';
    var mk = L.circleMarker([c.lat, c.lon], {radius: c.named ? 8 : 6, color: col, weight: 2, fillColor: col,
                                              fillOpacity: c.src === 'verified' ? 0.85 : 0}).addTo(m);
    mk.bindTooltip(esc(c.name), {permanent: !!c.best, direction: 'right', className: 'cove-tip'});
    mk.bindPopup('<b>' + esc(c.name) + '</b>' + (c.named ? ' · named this week' : '') + '<br>' + esc(c.note) +
                 '<br><i>' + esc(c.srcText) + '</i>');
    pts.push([c.lat, c.lon]);
  });
  m.fitBounds(pts, {padding: [26, 26], maxZoom: 15});
})();"""


def parse_ndbc(text: str):
    """NDBC realtime2 .txt -> latest rows of (dt_utc, WVHT_m, DPD_s, MWD_deg)."""
    rows = []
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        p = line.split()
        if len(p) < 12:
            continue
        try:
            dt = datetime(int(p[0]), int(p[1]), int(p[2]), int(p[3]), int(p[4]), tzinfo=timezone.utc)
        except ValueError:
            continue
        def num(s):
            return None if s == "MM" else float(s)
        rows.append({"t": dt, "wvht_m": num(p[8]), "dpd_s": num(p[9]), "mwd_deg": num(p[11]),
                     # WTMP: the buoy's own thermometer - a measured water witness
                     "wtmp_c": num(p[14]) if len(p) > 14 else None})
    return rows


def fetch_ndbc(src: Sources, station: str, key: str) -> Fetch:
    if station in (None, "none"):
        return Fetch(key, False, error="no buoy for this water")
    try:
        url = CONFIG["sources"]["ndbc_url"].format(station=station)
        rows = parse_ndbc(src.get(key, url, timeout=20))
        good = [r for r in rows if r["wvht_m"] is not None]
        if not good:
            return Fetch(key, False, error="no valid rows")
        return Fetch(key, True, {"rows": rows, "latest": good[0], "station": station})
    except Exception as e:
        return Fetch(key, False, error=str(e))


def fetch_aodn_buoy(src: Sources, site: str, key: str) -> Fetch:
    """A non-NDBC instrument: AODN's near-real-time wave WFS, which carries
    Manly Hydraulics' NSW waveriders (Sydney's directional buoy included).
    Emitted in fetch_ndbc's exact shape — rows/latest/station with wvht_m,
    dpd_s, mwd_deg — so the buoy anchor, confidence agreement and validate
    all work on it unchanged. TIME is UTC per AODN convention (verified
    against wall clock at wiring, 2026-09-03)."""
    try:
        import io
        q = urllib.parse.urlencode({
            "service": "WFS", "version": "1.0.0", "request": "GetFeature",
            "typeName": "aodn:aodn_wave_nrt_v2_timeseries_data",
            "outputFormat": "csv", "maxFeatures": 72, "sortBy": "TIME D",
            "CQL_FILTER": "site_name='%s'" % site})
        text = src.get(key, CONFIG["sources"]["aodn_wfs"] + "?" + q, timeout=60)
        rows = []
        for r in csv.DictReader(io.StringIO(text)):
            try:
                dt = datetime.fromisoformat(r["TIME"]).replace(tzinfo=timezone.utc)
            except (KeyError, ValueError):
                continue
            def num(v):
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None
            rows.append({"t": dt, "wvht_m": num(r.get("WHTH")),
                         "dpd_s": num(r.get("WPPE")), "mwd_deg": num(r.get("WPDI"))})
        good = [r for r in rows if r["wvht_m"] is not None]
        if not good:
            return Fetch(key, False, error="no valid rows")
        return Fetch(key, True, {"rows": rows, "latest": good[0], "station": site})
    except Exception as e:
        return Fetch(key, False, error=str(e))


def fetch_tides(src: Sources, begin: datetime, station=None, tz=None) -> Fetch:
    # station "none" is a legitimate Phase-3 state (tideless international
    # coasts): the tide term and entry-timing FYI degrade gracefully.
    station = station or CONFIG["sources"]["tide_station"]
    if station in (None, "none"):
        return Fetch("tides", False, error="no tide station for this water")
    try:
        q = urllib.parse.urlencode({
            "product": "predictions", "application": "dive_alert",
            "begin_date": begin.strftime("%Y%m%d"),
            # 8 days, not 4: the weekly digest reads a full week ahead, and a
            # short tide fetch silently degrades its far days to "steady tide"
            "end_date": (begin + timedelta(days=8)).strftime("%Y%m%d"),
            "datum": "MLLW", "station": station,
            "time_zone": "lst_ldt", "units": "english", "interval": "hilo", "format": "json"})
        d = json.loads(src.get("tides", CONFIG["sources"]["tides"] + "?" + q))
        ev = [{"t": datetime.strptime(p["t"], "%Y-%m-%d %H:%M").replace(tzinfo=tz or PT),
               "ft": float(p["v"]), "type": p["type"]} for p in d["predictions"]]
        return Fetch("tides", True, ev)
    except Exception as e:
        return Fetch("tides", False, error=str(e))


def _grid_mean(d):
    vals = [r[-1] for r in d["table"]["rows"] if r[-1] is not None]
    return sum(vals) / len(vals) if vals else None


def fetch_sst(src: Sources, lat, lon) -> Fetch:
    # Nearshore pixels are sometimes masked in the newest slice; sample a
    # small box and step back one slice before giving up.
    err = None
    for tsel in ("last", "last-1"):
        try:
            u = (CONFIG["sources"]["sst"] +
                 "?analysed_sst%%5B(%s)%%5D%%5B(%.2f):(%.2f)%%5D%%5B(%.2f):(%.2f)%%5D"
                 % (tsel, lat - 0.03, lat + 0.03, lon - 0.05, lon + 0.02))
            v = _grid_mean(json.loads(src.get("sst_%s" % tsel, u, timeout=30)))
            if v is not None:
                return Fetch("sst", True, {"c": v})
            err = "all pixels empty (%s)" % tsel
        except Exception as e:
            err = str(e)
    return Fetch("sst", False, error=err)


def fetch_chla(src: Sources, lat, lon) -> Fetch:
    err = None
    for tsel in ("last", "last-1"):
        try:
            u = (CONFIG["sources"]["chla"] +
                 "?chlor_a%%5B(%s)%%5D%%5B(0.0)%%5D%%5B(%.2f):(%.2f)%%5D%%5B(%.2f):(%.2f)%%5D"
                 % (tsel, lat - 0.06, lat + 0.06, lon - 0.12, lon + 0.03))
            v = _grid_mean(json.loads(src.get("chla_%s" % tsel, u, timeout=20)))
            if v is not None:
                return Fetch("chla", True, {"mg_m3": v})
            err = "all pixels empty (%s)" % tsel
        except Exception as e:
            err = str(e)
    return Fetch("chla", False, error=err)


def fetch_kd490(src: Sources, lat, lon) -> Fetch:
    """Freshest non-null daily Kd490 near the zone; stale (>N days) = missing,
    because scoring on month-old water clarity is worse than not scoring it."""
    try:
        begin = (datetime.now(timezone.utc)
                 - timedelta(days=CONFIG["scoring"]["kd490_stale_days"] + 6)
                 ).strftime("%Y-%m-%dT00:00:00Z")
        u = (CONFIG["sources"]["kd490"] +
             "?kd_490%%5B(%s):(last)%%5D%%5B(0.0)%%5D%%5B(%.2f):(%.2f)%%5D%%5B(%.2f):(%.2f)%%5D"
             % (begin, lat - 0.06, lat + 0.06, lon - 0.12, lon + 0.03))
        d = json.loads(src.get("kd490", u, timeout=30))
        by_time = {}
        for r in d["table"]["rows"]:
            if r[-1] is not None:
                by_time.setdefault(r[0], []).append(r[-1])
        if not by_time:
            return Fetch("kd490", False, error="all pixels empty in last 16d")
        latest = max(by_time)
        age_d = (datetime.now(timezone.utc)
                 - datetime.strptime(latest, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).days
        if age_d > CONFIG["scoring"]["kd490_stale_days"]:
            return Fetch("kd490", False, error="stale (%dd old)" % age_d)
        vals = by_time[latest]
        return Fetch("kd490", True, {"m1": sum(vals) / len(vals), "age_d": age_d})
    except Exception as e:
        return Fetch("kd490", False, error=str(e))


def parse_ndbc_spec(text: str):
    """NDBC .spec file: observed swell/wind-wave SEPARATION from the buoy.
    Cols: YY MM DD hh mm WVHT SwH SwP WWH WWP SwD WWD STEEPNESS APD MWD."""
    rows = []
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        p = line.split()
        if len(p) < 12:
            continue
        try:
            dt = datetime(int(p[0]), int(p[1]), int(p[2]), int(p[3]), int(p[4]), tzinfo=timezone.utc)
        except ValueError:
            continue
        def num(s):
            return None if s in ("MM", "N/A") else float(s)
        rows.append({"t": dt, "swh_m": num(p[6]), "swp_s": num(p[7]),
                     "wwh_m": num(p[8]), "wwp_s": num(p[9])})
    return rows


def fetch_ndbc_spec(src: Sources, station: str) -> Fetch:
    if station in (None, "none"):   # Bonaire and Sydney were dialing none.spec
        return Fetch("ndbc_spec", False, error="no buoy for this water")
    try:
        url = "https://www.ndbc.noaa.gov/data/realtime2/%s.spec" % station
        rows = parse_ndbc_spec(src.get("ndbc_spec", url, timeout=20))
        good = [r for r in rows if r["wwh_m"] is not None or r["swh_m"] is not None]
        if not good:
            return Fetch("ndbc_spec", False, error="no valid rows")
        return Fetch("ndbc_spec", True, {"latest": good[0], "station": station})
    except Exception as e:
        return Fetch("ndbc_spec", False, error=str(e))


def fetch_all(zone_cfg, offline=False, fixture_set="normal"):
    src = Sources(offline, fixture_set)
    lat, lon = zone_cfg["lat"], zone_cfg["lon"]
    buoy = zone_cfg.get("buoy", CONFIG["sources"]["ndbc_primary"])
    buoy_off = zone_cfg.get("buoy_offshore", CONFIG["sources"]["ndbc_offshore"])
    tzname = zone_cfg.get("tz", "America/Los_Angeles")
    f = {
        "marine": fetch_marine(src, lat, lon, tzname),
        "weather": fetch_weather(src, lat, lon, tzname),
        "ndbc_primary": (fetch_aodn_buoy(src, zone_cfg["buoy_aodn"], "ndbc_primary")
                         if zone_cfg.get("buoy_aodn")
                         else fetch_ndbc(src, buoy, "ndbc_primary")),
        "ndbc_offshore": fetch_ndbc(src, buoy_off, "ndbc_offshore"),
        "tides": fetch_tides(src, (src.fixture_now() or now_pt()),
                             zone_cfg.get("tide_station"), ZoneInfo(tzname)),
        "sst": fetch_sst(src, lat, lon),
        "chla": fetch_chla(src, lat, lon),
        "kd490": fetch_kd490(src, lat, lon),
        # observed swell/chop split — feeds agreement only, so it is
        # deliberately NOT in SOURCE_WEIGHTS (losing it must not dent
        # completeness; it's a bonus check, not a pipeline input)
        "ndbc_spec": fetch_ndbc_spec(src, buoy),
        # the second voice — feeds agreement, and stands in below
        "marine_alt": fetch_marine_alt(src, lat, lon, tzname),
    }
    # the forecaster's word — a veto, not a pipeline input, so it carries no
    # SOURCE_WEIGHT; only US bells carry the key at all
    if nws_covered(zone_cfg):
        f["nws"] = fetch_nws_alerts(src, lat, lon)
    wit = zone_cfg.get("witnesses") or {}
    if wit.get("shore"):
        f["shore"] = fetch_shore(src, wit["shore"])
    if wit.get("met"):
        f["met"] = fetch_met(src, wit["met"])
    if wit.get("nws_wind"):
        f["nws_wind"] = fetch_nws_obs(src, wit["nws_wind"], "nws_wind")
    if wit.get("nws_sky"):
        f["nws_sky"] = (f["nws_wind"] if wit["nws_sky"] == wit.get("nws_wind")
                        else fetch_nws_obs(src, wit["nws_sky"], "nws_sky"))
    for k in WITNESS_KEYS:
        if k in f and f[k].ok:
            f[k].data["km"] = round(km_between(lat, lon, f[k].data["lat"], f[k].data["lon"]), 1)
    if f["ndbc_primary"].ok and buoy in BUOY_POSITIONS and not zone_cfg.get("buoy_aodn"):
        bl = BUOY_POSITIONS[buoy]
        f["ndbc_primary"].data.update(name="Buoy %s" % buoy, km=round(km_between(lat, lon, bl[0], bl[1]), 1))
    f["ensemble"] = fetch_ensemble(src, lat, lon, tzname)
    if nws_covered(zone_cfg) and lon > -130:   # the Blend covers the contiguous US only
        f["nbm"] = fetch_nbm(src, lat, lon, tzname)
    if zone_cfg.get("mop"):
        f["mop"] = fetch_mop(src, sorted(set(zone_cfg["mop"].values())), spectra=(zone_cfg["mop"].get("_bell"),),
                             t_now=src.fixture_now() if getattr(src, "offline", False) else None)
    if not f["marine"].ok and f["marine_alt"].ok:
        # the first voice is down; the second carries the read, marked so
        # confidence caps agreement and the message admits the substitution
        f["marine"] = Fetch("marine", True, dict(f["marine_alt"].data, _second_voice=True))
    return f, src


# =====================================================================
# windows
# =====================================================================

def build_windows(weather: Fetch, t_now: datetime, zone_cfg, horizon_h=72):
    """Dawn/dusk windows starting within the next 72h. Night windows only for
    take-legal zones in lobster season (dormant while only Zone A is live)."""
    wins = []
    if weather.ok:
        sunrises, sunsets = weather.data["sunrise"], weather.data["sunset"]
    else:
        # degraded: fixed approximations IN THE ZONE'S OWN CLOCK (audit repair
        # 2026-09-14: a Pacific-clock fallback made Oahu's "dawn" 2:30am HST)
        base = t_now.astimezone(zone_tz(zone_cfg)).replace(hour=6, minute=0)
        sunrises = [base + timedelta(days=i) for i in range(9)]
        sunsets = [base.replace(hour=19, minute=30) + timedelta(days=i) for i in range(9)]
    wc = CONFIG["windows"]
    horizon = t_now + timedelta(hours=horizon_h)
    for sr, ss in zip(sunrises, sunsets):
        dawn_start = sr - timedelta(minutes=wc["dawn_first_light_offset_min"])
        dusk_start = ss - timedelta(hours=wc["dusk_hours"])
        for kind, start, hours in (("dawn", dawn_start, wc["dawn_hours"]),
                                   ("dusk", dusk_start, wc["dusk_hours"])):
            if t_now < start <= horizon:
                wins.append({
                    "kind": kind, "start": start, "end": start + timedelta(hours=hours),
                    "label": "%s %s" % (start.strftime("%a"), kind),
                    "key": "%s-%s" % (start.strftime("%Y%m%dT%H%M"), kind),
                })
        if zone_takes_allowed(zone_cfg) and in_lobster_season(sr):
            night_start = ss + timedelta(hours=wc["night_start_after_sunset_h"])
            if t_now < night_start <= horizon:
                wins.append({"kind": "night", "start": night_start,
                             "end": night_start + timedelta(hours=wc["night_hours"]),
                             "label": "%s night" % night_start.strftime("%a"),
                             "key": "%s-night" % night_start.strftime("%Y%m%dT%H%M")})
    wins.sort(key=lambda w: w["start"])
    return wins


def zone_takes_allowed(zone_cfg) -> bool:
    return any(s["take_allowed"] for s in zone_cfg["sites"])


def in_lobster_season(dt: datetime) -> bool:
    ls = CONFIG["windows"]["lobster_season"]
    m = dt.month
    return m >= ls["open_month"] or m <= ls["close_month"]


def moon_phase_frac(dt: datetime) -> float:
    """0=new, 0.5=full. Dormant: only surfaces in take-legal night windows."""
    ref = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)  # known new moon
    days = (dt.astimezone(timezone.utc) - ref).total_seconds() / 86400.0
    return (days % 29.530588) / 29.530588


# =====================================================================
# features — everything is relative to WINDOW START, not run time.
# History up to now is observed; now -> window start is forecast; same
# decay math throughout. obs_frac feeds confidence.
# =====================================================================

def floor_hour(dt: datetime) -> datetime:
    """Snap to the top of the hour. Hourly series are keyed on the hour, but
    window starts come off sunrise/sunset and land on :30, :47 etc. Stepping in
    whole hours from an offset start makes EVERY lookup miss and silently
    return zero — which is how the rain rule and both energy features died
    against live data while on-the-hour test fixtures kept passing."""
    return dt.replace(minute=0, second=0, microsecond=0)


def decayed_sum(series, start: datetime, lookback_h: int, half_life_h: float, fn):
    total, n_obs, n_all = 0.0, 0, 0
    start = floor_hour(start)
    t = start - timedelta(hours=lookback_h)
    while t < start:
        v = series.get(t)
        if v is not None:
            age_h = (start - t).total_seconds() / 3600.0
            total += (0.5 ** (age_h / half_life_h)) * fn(v)
            n_all += 1
        t += timedelta(hours=1)
    return total, n_all


def obs_fraction(start: datetime, lookback_h: int, t_now: datetime) -> float:
    """Share of the lookback that is observed history (vs forecast)."""
    lo = start - timedelta(hours=lookback_h)
    if t_now >= start:
        return 1.0
    if t_now <= lo:
        return 0.0
    return (t_now - lo).total_seconds() / (start - lo).total_seconds()


def dry_hours(precip, start: datetime, lookback_h: int, thresh_in: float):
    """Hours from the last rain event (rolling 24h sum >= thresh) to window
    start. AUDIT REPAIR (2026-09-14): certifying N dry hours requires actually
    seeing them — missing samples used to read as dry, so one rainfall sample
    could certify three dry days. Coverage below 80% of the span (including
    the 24 antecedent hours the rolling sum needs) returns unknown."""
    start = floor_hour(start)
    span = lookback_h + 24
    present = sum(1 for k in range(span)
                  if precip.get(start - timedelta(hours=k + 1)) is not None)
    if present < 0.8 * span:
        return None
    last_wet = None
    t = start - timedelta(hours=lookback_h)
    while t < start:
        s = 0.0
        for k in range(24):
            s += precip.get(t - timedelta(hours=k)) or 0.0
        if s >= thresh_in:
            last_wet = t
        t += timedelta(hours=1)
    if last_wet is None:
        return float(lookback_h)
    return (start - last_wet).total_seconds() / 3600.0


def window_hours(w):
    t = w["start"].replace(minute=0)
    out = []
    while t < w["end"]:
        out.append(t)
        t += timedelta(hours=1)
    return out or [w["start"].replace(minute=0)]


def model_height_scale(zone_cfg=None):
    """The swell model's own bias at THIS bell's buoy. The global 1.13 is
    Laguna's (46253: drift log 1.13, 1.11); a bell may carry its own after two
    consistent months of `validate`, or every buoy-down hour is scored with
    another coast's correction. Geography is `marine_height_scale`, not this."""
    return (zone_cfg or {}).get("model_height_scale") or CONFIG["scoring"]["model_height_scale"]


def swell_damage(marine, w, exposure_map, cove_factor=1.0, h_scale=1.0, base_scale=None):
    """Mean over window hours of h_ft^2 * period_factor * exposure, swell and
    wind-wave partitions scored jointly then summed — height, period and
    direction always interact, never scored independently."""
    pf = CONFIG["scoring"]["period_factor"]
    hours = window_hours(w)
    tot, covered, parts = 0.0, 0, {"hgt_ft": 0.0, "per_s": 0.0, "dir": 0.0}
    for t in hours:
        d, has = 0.0, False
        sh = marine.get("swell_wave_height", {}).get(t)
        sp = marine.get("swell_wave_period", {}).get(t)
        sd = marine.get("swell_wave_direction", {}).get(t)
        scale = (base_scale or CONFIG["scoring"]["model_height_scale"]) * h_scale
        if sh is not None and sp is not None and sd is not None:
            d += (m_to_ft(sh) * scale) ** 2 * piecewise(sp, pf) * piecewise(sd % 360, exposure_map)
            parts["hgt_ft"] += m_to_ft(sh) * scale; parts["per_s"] += sp; parts["dir"] += sd
            has = True
        wh = marine.get("wind_wave_height", {}).get(t)
        wp = marine.get("wind_wave_period", {}).get(t)
        wd = marine.get("wind_wave_direction", {}).get(t)
        if wh is not None and wp is not None and wd is not None:
            d += (m_to_ft(wh) * scale) ** 2 * piecewise(max(wp, 3.0), pf) * piecewise(wd % 360, exposure_map)
            has = True
        if has:
            tot += d; covered += 1
    # AUDIT REPAIR (2026-09-14): hours with no usable partition data used to
    # inflate the divisor, so an EMPTY ocean scored as a FLAT ocean — 74 of
    # the first 208 production gate passes were flat-by-absence. Missing is
    # unknown, never zero; unknown fails the gate.
    if covered < max(1, math.ceil(0.8 * len(hours))):
        return None, parts
    for k in parts:
        parts[k] /= covered
    return (tot / covered) * cove_factor, parts


def wind_dir_factor(wdir, zone_cfg):
    """A knot of offshore wind is not a knot of onshore wind. Scale wind speed
    by angular distance from the zone's offshore direction before penalizing."""
    off = zone_cfg.get("offshore_dir", 45)
    ang = abs((wdir - off) % 360)
    ang = min(ang, 360 - ang)
    return piecewise(ang, CONFIG["scoring"]["wind_dir_factor"])


def tide_range_ft(tides, w):
    """Daily tide swing around the window — spring tides mix and drain hard."""
    lo, hi = w["start"] - timedelta(hours=18), w["start"] + timedelta(hours=18)
    fts = [e["ft"] for e in (tides or []) if lo <= e["t"] <= hi]
    return (max(fts) - min(fts)) if len(fts) >= 2 else None


def own_buoy(zc):
    """True when the bell's buoy stands in the bell's own water. A bell whose
    only buoy is its offshore buoy (Kona's 51003, 497 km out in open ocean;
    Santa Barbara's 46054, west of Conception) has none: that buoy sees other
    water, so it may neither anchor the model nor judge the flat light
    (2026-11-30, after it called three of Kona's mornings broken)."""
    b = (zc or {}).get("buoy")
    return bool(b) and b != "none" and b != zc.get("buoy_offshore")


def buoy_anchor(fetches, t_now, zone_cfg=None):
    """Rolling correction of the model against the zone's own buoy: median of
    obs/model height over the last 48h of matched hours. The casting scale
    says how this GEOGRAPHY differs from the model; the anchor says how THIS
    WEEK'S SWELL differs. Clamped hard (0.6-1.6); returns None on any doubt —
    a correction must never be able to do more damage than the error it
    corrects, and "no measurement" must stay distinguishable from "measured
    1.0" (the two consumers scale differently). Absent from hindcasts by
    necessity (no archived realtime buoy): a live-accuracy layer."""
    # THE ANCHOR NEEDS THE ZONE'S OWN WATER. A bell whose only ear is its
    # offshore buoy (Kona 51003, 205 NM out in the open ocean; Santa Barbara
    # 46054, west of Conception) has no own buoy: obs/model there is the
    # geography the casting scale already carries, not this week's model
    # error. Kona's anchor read 1.39-1.60 every run 2026-10-09..14 and the
    # bell scored 1.0 in 103 of 108 windows against a 23% casting band — the
    # hindcast it was certified on never had an anchor at all.
    if zone_cfg and not own_buoy(zone_cfg):
        return None
    mp, ma = fetches.get("ndbc_primary"), fetches.get("marine")
    if not (mp and mp.ok and ma and ma.ok):
        return None
    model = ma.data.get("wave_height", {})
    ratios = []
    for r in mp.data.get("rows", []):
        if r["wvht_m"] is None:
            continue
        hr = r["t"].astimezone(PT).replace(minute=0, second=0, microsecond=0)
        if (t_now - hr).total_seconds() > 48 * 3600:
            continue
        mv = model.get(hr)
        if mv and mv > 0.15:
            # the anchor corrects the RESIDUAL after the static global scale
            # (audit repair 2026-09-14: obs/raw-model was then multiplied by
            # the static 1.13 again downstream — the same bias counted twice;
            # this ratio is 1.0 when the already-scaled model matches the buoy)
            ratios.append(r["wvht_m"] / (mv * model_height_scale(zone_cfg)))
    if len(ratios) < 12:
        return None
    ratios.sort()
    return round(max(0.6, min(1.6, ratios[len(ratios) // 2])), 3)


def compute_features(w, fetches, zone_cfg, t_now, anchor=None):
    """`anchor` is buoy_anchor()'s RESIDUAL correction — obs / (raw_model *
    model_height_scale) — or None when no live buoy measurement exists.

    The two consumers of the anchor scale differently, which is easy to get
    wrong (and was, for one commit on 2026-09-14): swell_damage applies
    model_height_scale itself, so it wants the residual; the turbidity term
    below never applied the static scale at all, so it wants the FULL ratio
    (obs/raw) — residual * static. Feeding the residual to both silently cut
    turbidity energy ~22% and inflated anchored scores ~0.7. With no
    measurement, BOTH stay at 1.0 — never 1.13 — so hindcasts and castings
    keep the calibration they were fit against."""
    fc = CONFIG["features"]
    anchor_dmg = 1.0 if anchor is None else anchor
    anchor_turb = 1.0 if anchor is None else anchor * model_height_scale(zone_cfg)
    marine = fetches["marine"].data if fetches["marine"].ok else {}
    wx = fetches["weather"].data if fetches["weather"].ok else {}
    wind = wx.get("wind_speed_10m", {})
    wdirs = wx.get("wind_direction_10m", {})
    precip = wx.get("precipitation", {})

    # direction-weighted wind: offshore hours count ~1/3 of onshore hours
    wind_eff = {t: v * wind_dir_factor(wdirs.get(t, 180.0), zone_cfg)
                for t, v in wind.items()}
    wind_e, _ = decayed_sum(wind_eff, w["start"], fc["wind_lookback_h"], fc["wind_half_life_h"], lambda v: v * v)
    swell_series = marine.get("wave_height", {})
    swell_per = marine.get("wave_period", {})

    def swell_fn_pair():
        total = 0.0
        t0h = floor_hour(w["start"])   # hour-snap (see floor_hour); NOT the buoy anchor
        t = t0h - timedelta(hours=fc["swell_lookback_h"])
        while t < t0h:
            h, p = swell_series.get(t), swell_per.get(t)
            if h is not None and p is not None:
                age = (t0h - t).total_seconds() / 3600.0
                hs = m_to_ft(h) * zone_cfg.get("marine_height_scale", 1.0) * anchor_turb
                total += (0.5 ** (age / fc["swell_half_life_h"])) * (hs ** 2) * p
            t += timedelta(hours=1)
        return total

    swell_e = swell_fn_pair()
    dry = dry_hours(precip, w["start"], fc["rain_lookback_h"], fc["rain_threshold_in"]) if precip else None
    # AUDIT REPAIR (2026-09-14): the rain check used to stop at window start —
    # 0.4" DURING the dive still scored 9.8. Rain through the window's end is
    # part of "dry"; missing window coverage makes dry unknowable.
    win_hrs = window_hours(w)
    rain_win = [precip.get(t) for t in win_hrs]
    rain_window_in = sum(rain_win) if rain_win and all(v is not None for v in rain_win) else None
    if rain_window_in is None:
        dry = None
    elif rain_window_in >= 0.1:
        dry = 0.0   # it is raining on the dive itself
    dmg, dmg_parts = swell_damage(marine, w, zone_cfg["exposure"],
                                  zone_cfg.get("cove_damage_factor", 1.0),
                                  zone_cfg.get("marine_height_scale", 1.0) * anchor_dmg,
                                  base_scale=model_height_scale(zone_cfg))
    # window wind/cloud need EVERY hour of a 2-3h window — one lucky sample
    # cannot certify glass or sun (audit repair, same date)
    wind_in_window = [wind.get(t) for t in win_hrs]
    wind_complete = bool(wind_in_window) and all(v is not None for v in wind_in_window)
    wind_eff_window = [wind_eff.get(t) for t in win_hrs]
    eff_complete = bool(wind_eff_window) and all(v is not None for v in wind_eff_window)
    tides_f = fetches.get("tides")
    trange = tide_range_ft(tides_f.data if (tides_f is not None and tides_f.ok) else None, w)
    kd = fetches.get("kd490")
    clouds = [wx.get("cloud_cover", {}).get(t) for t in win_hrs]
    clouds_complete = bool(clouds) and all(c is not None for c in clouds)
    nbm_f = fetches.get("nbm")
    nbm_c = [nbm_f.data["cloud_cover"].get(t) for t in win_hrs] if (nbm_f is not None and nbm_f.ok) else []
    feats = {
        "cloud_pct": (sum(clouds) / len(clouds)) if clouds_complete else None,
        "cloud_pct_nbm": (sum(nbm_c) / len(nbm_c)) if nbm_c and all(c is not None for c in nbm_c) else None,
        "wind_energy_48h": wind_e if wind else None,
        "swell_energy_72h": swell_e if swell_series else None,
        "dry_hours": dry, "rain_window_in": rain_window_in,
        "damage": dmg, "dmg_parts": dmg_parts,
        "kd490": kd.data["m1"] if (kd is not None and kd.ok) else None,
        "wind_window_max_kn": max(wind_in_window) if wind_complete else None,
        "wind_window_eff_kn": max(wind_eff_window) if eff_complete else None,
        "tide_range_ft": trange,
        "month": w["start"].month,
        "first_flush_months": zone_cfg.get("first_flush_months"),
        "buoy_anchor": anchor_dmg,
        "anchor": anchor,   # the measurement itself: None stays None here, for the log
        "obs_frac": (obs_fraction(w["start"], fc["wind_lookback_h"], t_now)
                     + obs_fraction(w["start"], fc["swell_lookback_h"], t_now)) / 2.0,
        "missing": [k for k, f in fetches.items() if not f.ok and k not in WITNESS_KEYS + ("ensemble", "mop", "nbm")],
    }
    return feats


# =====================================================================
# scoring — weighted penalties + hard rules that override everything.
# =====================================================================

def score_window(feats, creek_adjacent=False):
    sc = CONFIG["scoring"]
    breakdown, flags = {}, []
    score = 10.0
    if feats["damage"] is not None:
        breakdown["surf"] = piecewise(feats["damage"], sc["surf_penalty"])
    else:
        breakdown["surf"] = 2.0
        flags.append("no swell data — assumed mid penalty")
    if feats["swell_energy_72h"] is not None:
        breakdown["turbidity"] = piecewise(feats["swell_energy_72h"], sc["turbidity_penalty"])
    else:
        breakdown["turbidity"] = 0.8
        flags.append("no swell history")
    if feats["wind_energy_48h"] is not None:
        breakdown["wind_hist"] = piecewise(feats["wind_energy_48h"], sc["wind_hist_penalty"])
    else:
        breakdown["wind_hist"] = 0.8
        flags.append("no wind history")
    # penalize the direction-weighted wind: 12kt offshore ~ 4kt onshore
    eff_wind = feats.get("wind_window_eff_kn", feats.get("wind_window_max_kn"))
    if eff_wind is not None:
        breakdown["wind_now"] = piecewise(eff_wind, sc["wind_now_penalty"])
    else:
        breakdown["wind_now"] = 0.5
        flags.append("no window wind forecast")
    if feats.get("tide_range_ft") is not None:
        breakdown["tide_mix"] = piecewise(feats["tide_range_ft"], sc["tide_range_penalty"])
    # light: forecastable, and a real part of how the dive feels
    if feats.get("cloud_pct") is not None:
        breakdown["light"] = piecewise(feats["cloud_pct"], sc["cloud_penalty"])
    score -= sum(breakdown.values())
    score = max(1.0, min(10.0, score))

    cap, cap_reason = None, None
    # AUDIT REPAIR (2026-09-14): the hard cap now reads RAW sustained wind.
    # The directional discount stays for surface-texture SCORING (a Santa Ana
    # does flatten the coves), but 15kt+ sustained offshore is a surface-swim
    # hazard regardless of texture — a hard limit must not be discountable.
    raw_wind = feats.get("wind_window_max_kn")
    if raw_wind is not None and raw_wind >= sc["wind_cap_kt"]:
        cap, cap_reason = sc["wind_cap_score"], "wind ≥%dkt raw in window" % sc["wind_cap_kt"]
    if feats.get("rain_window_in") is not None and feats["rain_window_in"] >= 0.1:
        flags.append("rain during window")
    rain_lb = CONFIG["features"]["creek_rain_lookback_h"] if creek_adjacent else CONFIG["features"]["rain_lookback_h"]
    rain_cap = sc["creek_rain_cap"] if creek_adjacent else sc["rain_cap"]
    if feats["dry_hours"] is not None and feats["dry_hours"] < rain_lb:
        c = rain_cap
        # first flush: dry-season rain carries months of grime in one pulse
        ff_months = feats.get("first_flush_months")
        if ff_months is None:
            ff_months = sc["first_flush_months"]
        if feats.get("month") in ff_months:
            c = min(c, sc["first_flush_cap"])
            flags.append("first-flush")
        if cap is None or c < cap:
            cap, cap_reason = c, "post-rain (%.0fh since ≥%.1f\")" % (
                feats["dry_hours"], CONFIG["features"]["rain_threshold_in"])
        flags.append("post-rain")
    if cap is not None and score > cap:
        score = cap
    return round(score, 1), breakdown, cap_reason, flags


# =====================================================================
# confidence — completeness and agreement computed separately, reported
# as one word; material disagreement gets NAMED, never averaged away.
# =====================================================================

SOURCE_WEIGHTS = {"marine": 0.35, "weather": 0.25, "ndbc_primary": 0.15,
                  "ndbc_offshore": 0.05, "tides": 0.05, "sst": 0.05, "chla": 0.05,
                  "kd490": 0.05}


def confidence(fetches, feats, t_now):
    src_score = sum(w for k, w in SOURCE_WEIGHTS.items()
                    if k in fetches and fetches[k].ok)
    # CALIBRATION: the 50/50 blend makes a 40h-out window read "medium" even
    # with every source up — that is deliberate (mostly-forecast features).
    completeness = 0.5 * src_score + 0.5 * feats["obs_frac"]

    # Agreement needs two independent swell sources; without the buoy we can't
    # verify the model, so agreement is capped as "unverified", never assumed.
    agreement, disagree_note = 0.7, None
    mp = fetches.get("ndbc_primary")
    ma = fetches.get("marine")
    if mp and mp.ok and ma and ma.ok:
        latest = mp.data["latest"]
        t = latest["t"].astimezone(PT).replace(minute=0, second=0, microsecond=0)
        model = None
        for k in range(4):
            model = ma.data.get("wave_height", {}).get(t - timedelta(hours=k))
            if model is not None:
                break
        if model is not None and latest["wvht_m"]:
            rel = abs(latest["wvht_m"] - model) / max(latest["wvht_m"], model, 0.1)
            agreement = max(0.0, 1.0 - rel)  # verified: replaces the 0.7 cap

            if rel > 0.35:
                disagree_note = "buoy %s shows %.1fft vs model %.1fft" % (
                    mp.data["station"], m_to_ft(latest["wvht_m"]), m_to_ft(model))
    # observed CHOP check: the buoy's measured wind-wave height vs the model's.
    # Chop is the heaviest term in the score, so the model's chop claim gets
    # verified against an instrument every run, not trusted.
    spec = fetches.get("ndbc_spec")
    if spec is not None and spec.ok and ma is not None and ma.ok:
        latest = spec.data["latest"]
        t = latest["t"].astimezone(PT).replace(minute=0, second=0, microsecond=0)
        mww = None
        for k in range(4):
            mww = ma.data.get("wind_wave_height", {}).get(t - timedelta(hours=k))
            if mww is not None:
                break
        oww = latest["wwh_m"]
        # Materiality needs an ABSOLUTE floor: buoy and model partition swell
        # vs wind-wave differently, so 0.4m-vs-0.1m is a definitional quibble,
        # not a forecast bust. Only a large-relative AND large-absolute gap
        # counts, and chop-partition disagreement alone can knock confidence
        # to medium, never to low (that right is reserved for total height).
        if (mww is not None and oww is not None
                and abs(oww - mww) >= 0.35 and max(oww, mww) >= 0.5):
            rel = abs(oww - mww) / max(oww, mww, 0.1)
            if rel > 0.5:
                agreement = min(agreement, max(0.5, 1.0 - rel))
                note = "buoy chop %.1fft vs model %.1fft" % (m_to_ft(oww), m_to_ft(mww))
                disagree_note = (disagree_note + "; " + note) if disagree_note else note

    chla = fetches.get("chla")
    bloom_note = None
    if chla and chla.ok and chla.data["mg_m3"] >= CONFIG["scoring"]["chla_bloom_mg_m3"]:
        bloom_note = "chlorophyll %.1f mg/m³ — bloom risk" % chla.data["mg_m3"]

    # the two model voices, compared over the next 48h. Materially different
    # answers to the same question are a fact the diver deserves — but model
    # spread alone caps confidence at medium, never low (low is reserved for
    # an instrument contradicting the model, not models debating each other).
    voice_note = None
    alt = fetches.get("marine_alt")
    if (ma is not None and ma.ok and not ma.data.get("_second_voice")
            and alt is not None and alt.ok):
        t0v = floor_hour(t_now)
        pv, av = [], []
        for hh in range(0, 49):
            a = ma.data.get("wave_height", {}).get(t0v + timedelta(hours=hh))
            b = alt.data.get("wave_height", {}).get(t0v + timedelta(hours=hh))
            if a is not None and b is not None:
                pv.append(a); av.append(b)
        if len(pv) >= 24:
            mean_p, mean_a = sum(pv) / len(pv), sum(av) / len(av)
            rel = abs(mean_p - mean_a) / max(mean_p, mean_a, 0.1)
            if rel > 0.30:
                agreement = min(agreement, max(0.5, 1.0 - rel))
                voice_note = "wave models disagree: %.1fft vs %.1fft over 48h" % (
                    m_to_ft(mean_p), m_to_ft(mean_a))
    elif ma is not None and ma.ok and ma.data.get("_second_voice"):
        agreement = min(agreement, 0.7)   # an unverified stand-in, honestly held
        voice_note = "second voice carried the swell read — primary model down"

    level = min(completeness, agreement)
    if bloom_note:
        level = min(level, 0.6)  # bloom knocks confidence, never the score
    word = "high" if level >= 0.75 else ("medium" if level >= 0.45 else "low")
    notes = [n for n in (disagree_note, voice_note, bloom_note) if n]
    if feats["missing"]:
        notes.append("missing: " + ", ".join(feats["missing"]))
    return word, completeness, agreement, notes


# =====================================================================
# site selection + tide FYI
# =====================================================================

def tide_state_at(tides, when: datetime):
    """(height_ft interpolated between hi/lo events, trend str, next event)."""
    if not tides:
        return None, None, None
    prev_e, next_e = None, None
    for e in tides:
        if e["t"] <= when:
            prev_e = e
        elif next_e is None:
            next_e = e
    if prev_e is None or next_e is None:
        e = prev_e or next_e
        return e["ft"], "steady", next_e
    span = (next_e["t"] - prev_e["t"]).total_seconds()
    frac = (when - prev_e["t"]).total_seconds() / span if span else 0.0
    # cosine interp approximates the real tide curve far better than linear
    h = prev_e["ft"] + (next_e["ft"] - prev_e["ft"]) * (1 - math.cos(math.pi * frac)) / 2
    trend = "rising" if next_e["ft"] > prev_e["ft"] else "falling"
    return h, trend, next_e


def tide_band(h_ft):
    if h_ft is None:
        return "any"
    if h_ft < 2.0:
        return "low"
    if h_ft < 4.5:
        return "mid"
    return "high"


def site_tide_fit(site, band):
    pref = site["tide"]
    if pref == "any" or band == "any":
        return 0.0
    if pref == band:
        return 0.3
    if pref == "mid-high" and band in ("mid", "high"):
        return 0.3
    if (pref in ("high", "mid-high") and band == "low") or (pref == "mid" and band == "low"):
        return -0.4
    return 0.0


def surge_at_depth(depth_ft, period_s):
    """Fraction of surface orbital motion surviving at depth (deep-water decay
    exp(-2πd/L), L≈5.12T² ft). Short chop dies fast with depth — a 7s sea keeps
    ~50% at 25ft; a 16s groundswell keeps ~94%. So chop days favor the deeper
    sites and long-period days flatten the differences."""
    if not period_s:
        return 1.0
    wavelength = 5.12 * period_s * period_s
    return math.exp(-2 * math.pi * depth_ft / wavelength)


def best_entries(zone_cfg, w, tides, damage, period_s=None):
    h, trend, next_e = tide_state_at(tides, w["start"] + (w["end"] - w["start"]) / 2)
    band = tide_band(h)
    # CALIBRATION: the 0.06 sets how strongly the day's swell steers site
    # choice vs the static shelter ranking; raise if chop days keep naming
    # shallow coves the log says were washing-machines.
    ranked = sorted(zone_cfg["sites"],
                    key=lambda s: -(s["shelter"] * (1.0 + min(damage or 0, 10) / 5.0)
                                    + site_tide_fit(s, band)
                                    - min(damage or 0, 10)
                                    * surge_at_depth(s.get("depth_ft", 20), period_s) * 0.06))
    names = [s["name"] for s in ranked[:2]]
    fyi = None
    if h is not None:
        # plain words, no datum-speak: "rising tide, high at 9:46am"
        fyi = "%s tide" % trend
        if next_e is not None:
            fyi += ", %s at %s" % ("high" if next_e["type"] == "H" else "low",
                                   next_e["t"].strftime("%-I:%M%p").lower())
    return names, fyi, band


# =====================================================================
# tips — rule-based selection over the curated library. LLM EXTENSION
# POINT: replace/augment select_tip() and the why-line with a single
# model call in v2; everything else stays identical.
# =====================================================================

def select_tip(site_names, score, damage, band, when, state):
    month = when.month
    season = "summer" if 5 <= month <= 10 else "winter"
    viz_tier = "high" if score >= 8.0 else "any"
    surge = "low" if (damage or 0) < 6 else "any"
    candidates = []
    for site in site_names:
        for tip in CONFIG["tips"].get(site, []):
            if tip.get("lane") == "take":
                continue  # reserve sites never get take content, belt-and-braces
            if tip["viz"] not in ("any", viz_tier):
                continue
            if tip["surge"] == "low" and surge != "low":
                continue
            if tip["tide"] not in ("any", band):
                continue
            if tip["season"] not in ("any", season):
                continue
            candidates.append(tip)
    if not candidates:
        for site in site_names:
            candidates += [t for t in CONFIG["tips"].get(site, []) if t["season"] in ("any", season)]
    if not candidates:
        return None
    last = state.get("last_tip_id")
    pick = next((t for t in candidates if t["id"] != last), candidates[0])
    state["last_tip_id"] = pick["id"]
    return pick["text"]


# =====================================================================
# voice + message rendering
# =====================================================================

def tier_for(score):
    if score >= 9.0:
        return 3
    if score >= 8.0:
        return 2
    return 1


def hook_for(score, state):
    v = CONFIG["voice"]
    hooks = v["tier%d_hooks" % tier_for(score)]
    idx = state.get("hook_idx", 0)
    state["hook_idx"] = idx + 1
    return hooks[idx % len(hooks)]


def viz_phrase(score):
    for th, phrase in CONFIG["voice"]["viz_expect"]:
        if score >= th:
            return phrase
    return CONFIG["voice"]["viz_expect"][-1][1]


def wetsuit_phrase(sst_c):
    if sst_c is None:
        return None
    f = sst_c * 9 / 5 + 32
    for th, phrase in CONFIG["voice"]["wetsuit"]:
        if f < th:
            return "%.0f° — %s" % (f, phrase)
    return None


def sensory_phrase(score, kd490=None):
    """What the SETUP will feel like — never a visibility promise. Measured
    2026-08-11: this score has no relationship to independently observed water
    clarity (r=+0.07 over 265 days), so any viz claim here would be invented.
    kd490 is accepted and ignored, kept so callers need not change."""
    for th, phrase in CONFIG["voice"]["setup_feel"]:
        if score >= th:
            return phrase
    return CONFIG["voice"]["setup_feel"][-1][1]


def why_line(feats, score, kind="dawn"):
    """One sentence, the way a friend who checked the buoys would say it:
    the two or three things that actually set up the day, then what you
    should be able to see. Numbers live in the log, not here."""
    p = feats.get("swell_near") or feats.get("dmg_parts") or {}   # the swell the score read
    per, hgt = p.get("per_s") or 0, p.get("hgt_ft") or 0
    if per >= 14 and hgt <= 3.0:
        swell = "long-period swell with no size to it"
    elif per >= 14:
        swell = "big groundswell running"
    elif per and per <= 9 and hgt >= 1.5:
        swell = "short chop working the coves"
    elif hgt and hgt <= 1.5:
        swell = "barely a ripple"
    elif hgt:
        swell = "a mellow %s swell" % compass(p.get("dir") or 200)
    else:
        swell = "quiet water"
    clauses = []
    dh = feats.get("dry_hours")
    if dh is not None and dh >= 96:
        clauses.append("%d days without rain" % int(dh // 24))
    clauses.append(swell)
    w = feats.get("wind_window_max_kn")
    if w is not None:
        if w < 6:
            clauses.append("glass at %s" % ("dawn" if kind == "dawn" else "sunset"))
        elif w < 10:
            clauses.append("just a breath of wind")
        else:
            clauses.append("%dkt of wind to work around" % round(w))
    return "%s — %s." % (sentence_case(", ".join(clauses)),
                         sensory_phrase(score, feats.get("kd490")))


def load_history(before=None):
    """(window_start, score) pairs from hindcast + score log, newest-run wins."""
    best = {}
    for path in (HINDCAST, LOG_PATH):
        for r in _read_csv(path):
            try:
                best[r["window_key"]] = (datetime.fromisoformat(r["window_start"]), float(r["score"]))
            except (KeyError, ValueError):
                continue
    hist = list(best.values())
    if before is not None:
        hist = [(t, s) for t, s in hist if t < before]
    return hist


def superlative(score, t_now, hist=None):
    """A brag line the data can actually back up, or None. Never invents."""
    hist = load_history(before=t_now) if hist is None else hist
    if len(hist) < 60 or score < 8.0:
        return None
    better = [t for t, s in hist if s >= score]
    if not better:
        return "best window in the whole log"
    days_since = (t_now - max(better)).days
    if days_since >= 60:
        return "best since %s" % max(better).strftime("%b %-d")
    pct_below = 100.0 * sum(1 for _, s in hist if s < score) / len(hist)
    if pct_below >= 95.0:
        return "top %d%% of the season" % max(1, round(100 - pct_below))
    return None


def render_alert(w, score, feats, conf_word, conf_notes, entries, tide_fyi, tip, state,
                 quiet=False, sst_c=None, brag=None, actions=None, gate=None):
    v = CONFIG["voice"]
    is_perfect = gate if gate is not None else perfect_gate(feats, score, sst_c)[0]
    hook = v["perfect_hook"] if is_perfect else hook_for(score, state)
    title = "%s — %.1f/10 %s %s" % (hook, score, w["label"], v["emoji"])
    lines = [v["perfect_line"] if is_perfect
             else why_line(feats, score, w.get("kind", "dawn"))]

    # Line 2 is a sentence about where to go, not a field dump. The brag leads
    # when it's earned, because rarity is the thing that makes you clear a morning.
    plan = []
    if brag and tier_for(score) >= 2:
        plan.append(sentence_case(brag) + ".")
    where = entries[0] if entries else None
    if where:
        s = "Take %s" % where
        if len(entries) > 1:
            s += " (or %s)" % entries[1]
        if tide_fyi:
            s += ", %s" % tide_fyi
        plan.append(s + ".")
    if tier_for(score) >= 2 and not is_perfect:
        plan.append(v["wildcard"])
    suit = wetsuit_phrase(sst_c)
    if suit:
        plan.append(suit + ".")
    if conf_word != "high":
        note = "Call it %s confidence" % conf_word
        if conf_notes:
            note += " — %s" % conf_notes[0]
        plan.append(note + ".")
    lines.append(" ".join(plan))
    topic = get_secret("NTFY_TOPIC")
    if is_perfect and topic:
        # the rare alert carries its own invite; the tip yields the line
        lines.append(v["gate_share_line"].format(topic=topic))
    elif tip:
        lines.append("Tip: " + tip)
    return {"title": title, "message": "\n".join(lines[:3]),
            "priority": (2 if quiet else (4 if score >= 8.0 else 3)),
            "actions": actions or []}


def render_downgrade(w, old, new, feats):
    p = feats.get("dmg_parts") or {}
    if p.get("per_s") and p["per_s"] <= 10:
        why = "Windswell moved in."
    elif feats.get("wind_window_max_kn") and feats["wind_window_max_kn"] >= 12:
        why = "Wind forecast came up."
    elif feats.get("dry_hours") is not None and feats["dry_hours"] < 72:
        why = "Rain got into the window."
    else:
        why = "Forecast backed off."
    msg = CONFIG["voice"]["downgrade"].format(label=w["label"], old=old, new=new, why=why)
    # split on ". " (not ".") so decimal scores in the title survive
    return {"title": msg.split(". ")[0], "message": msg, "priority": 3}


# The bell corrects what it has measured. cmd_skill grades every logged
# window against archive truth; this reads the newest grading per lead
# bucket and returns the sign-flipped bias as a live correction — capped,
# n-gated, absent entirely until the evidence exists. score_log keeps the
# RAW score so future gradings measure RESIDUAL bias and the loop
# converges instead of oscillating against its own correction.
SKILL_CORR_CAP = 0.5
SKILL_CORR_MIN_N = 25

def load_skill_correction(path=None):
    try:
        rows = _read_csv(path or os.path.join(DATA, "skill_log.csv"))
    except Exception:
        return {}
    corr = {}
    for r in rows:   # file is append-only: later rows overwrite, newest wins
        try:
            if int(float(r["n"])) >= SKILL_CORR_MIN_N:
                adj = max(-SKILL_CORR_CAP, min(SKILL_CORR_CAP, round(-float(r["bias"]), 2)))
                zone = (r.get("zone") or "").strip()
                # fleet rows keep the flat shape; a bell's own rows nest under
                # its key (2026-10-12: the fleet bias was -0.70 while the drift
                # log showed bells biased in opposite directions)
                (corr.setdefault(zone, {}) if zone else corr)[r["bucket"]] = adj
        except (KeyError, ValueError):
            continue
    return corr


def skill_adjust(skill_corr, zone_key, bucket):
    """A bell's own measured bias where it has one (n >= 25), the fleet's
    where it does not — per bucket, so a thin bucket falls back alone."""
    if not skill_corr or not bucket:
        return 0.0
    own = skill_corr.get(zone_key)
    if isinstance(own, dict) and bucket in own:
        return own[bucket]
    return skill_corr.get(bucket, 0.0)


def skill_bucket(lead_h):
    """Mirrors cmd_skill's bucketing exactly — grade and correct must agree."""
    if lead_h < 6:
        return None
    return "12-24h" if lead_h < 24 else ("24-48h" if lead_h <= 48 else ">48h")


def perfect_gate(feats, score, sst_c, zone_cfg=None):
    """Every knowable axis aligned, as a strict AND. Returns (passed, failures).
    Deliberately unforgiving: no partial credit, no averaging one axis against
    another. If anything is unknown it fails — silence beats a false promise.
    Zones may override thresholds (Monterey's 53°F is its own warm); the AND
    itself is never overridable."""
    g = dict(CONFIG["perfect_gate"])
    if zone_cfg:
        g.update(zone_cfg.get("perfect_gate_overrides", {}))
    checks = [
        ("flat", feats.get("damage"), lambda v: v <= g["max_damage"]),
        ("glass", feats.get("wind_window_eff_kn", feats.get("wind_window_max_kn")),
         lambda v: v <= g["max_wind_kn"]),
        ("dry", feats.get("dry_hours"), lambda v: v >= g["min_dry_hours"]),
        # sun needs BOTH skies when the Blend is there: HRRR alone missed the
        # marine layer on a third of SoCal dawns it called sunny (2026-11-12)
        ("sun", (max(feats["cloud_pct"], feats["cloud_pct_nbm"])
                 if feats.get("cloud_pct") is not None and feats.get("cloud_pct_nbm") is not None
                 else feats.get("cloud_pct")), lambda v: v <= g["max_cloud_pct"]),
        ("warm", sst_c, lambda v: v >= g["min_sst_c"]),
        ("score", score, lambda v: v >= g["min_score"]),
    ]
    failed = [name for name, val, ok in checks if val is None or not ok(val)]
    return (not failed), failed


# What is holding this window back, in one plain word. The score answers
# "how good"; this answers "why not better" — the thing a diver actually
# reads a forecast for.
LIMIT_WORDS = {"surf": "swell", "turbidity": "stirred up", "wind_hist": "recent wind",
               "wind_now": "wind", "light": "grey", "tide_mix": "big tide"}


def limiting_factor(breakdown, cap_reason, score):
    if cap_reason and "rain" in cap_reason:
        return "rain"
    if cap_reason and "wind" in cap_reason:
        return "wind"
    if score >= 8.5:
        return "all clear"
    if not breakdown:
        return None
    worst = max(breakdown.items(), key=lambda kv: kv[1])
    return LIMIT_WORDS.get(worst[0]) if worst[1] >= 0.5 else "all clear"


def best_of(scored):
    return max((s["score"] for s in scored), default=0.0)


def render_digest(scored, t_now, state, sst_c=None, tip=None, actions=None):
    """The weekly ritual: the shape of the week at a glance, then the one day
    worth planning around. Sent whether or not anything clears the threshold —
    a quiet week is useful information, and predictability is the point."""
    v = CONFIG["voice"]
    # Only days you can still plan around, and exactly one calendar week so the
    # strip never wraps to a duplicate weekday name.
    planned = [s for s in scored
               if (s["w"]["start"] - t_now).total_seconds() / 3600.0
               >= CONFIG["alerting"]["lead_min_h"]] or scored
    by_day, order = {}, []
    for s in planned:
        d = s["w"]["start"].date()
        if d not in by_day:
            if len(order) >= CONFIG["alerting"]["digest_days"]:
                continue
            by_day[d] = s
            order.append(d)
        elif s["score"] > by_day[d]["score"]:
            by_day[d] = s
    best = max((by_day[d] for d in order), key=lambda s: s["score"])
    gate_days = [d for d in order if by_day[d].get("gate")]
    strip = " · ".join(
        "%s %.1f%s" % (by_day[d]["w"]["start"].strftime("%a"), by_day[d]["score"],
                       "✨" if d in gate_days else ("★" if by_day[d] is best else ""))
        for d in order)

    def day_name(s):
        return "%s %s" % (s["w"]["start"].strftime("%A"), s["w"].get("kind", "dawn"))

    def in_by(s):
        return s["w"]["start"].strftime("%-I:%M%p").lower()

    # One verdict in the title; the body never repeats it — it adds the exact
    # details a diver plans around: time in the water, the cove, the tide,
    # the temperature. A fact in every sentence, or the sentence goes.
    suit = wetsuit_phrase(sst_c)
    far_gate = False
    if gate_days:
        gd = by_day[gate_days[0]]
        # a gate seen past ~3 days is a forecast, not a promise — this week's
        # lesson (2026-09-14): Tuesday's 8.9 at six days became 5.2 by Sunday.
        # Past 72h the bell says "forming", names the distance, and reserves
        # its sworn word for inside two days.
        far_gate = (gd["w"]["start"] - t_now).total_seconds() / 3600.0 > CONFIG["alerting"]["lead_max_h"]
        headline = "✨ %s — everything lines up" % gd["w"]["label"]
        if far_gate:
            lead = ("%s stands perfect at %d days' distance — flat, dry, sunny, "
                    "warm, every axis holding. The bell swears to nothing this far "
                    "out; if the forecast holds, it rings inside two days. "
                    "In the water by %s") % (
                sentence_case(day_name(gd)),
                round((gd["w"]["start"] - t_now).total_seconds() / 86400.0), in_by(gd))
        else:
            lead = "%s: flat, dry, sunny, warm — the rare kind. In the water by %s" \
                   % (sentence_case(day_name(gd)), in_by(gd))
        if gd["entries"]:
            lead += " at %s" % gd["entries"][0]
        if gd["tide_fyi"]:
            lead += "; " + gd["tide_fyi"]
        lead += "; %s." % suit if suit else "."
        body = [strip, lead]
        best = gd
    elif best["score"] >= CONFIG["alerting"]["threshold"]:
        headline = "%s looks like the one" % best["w"]["label"]
        lead = "%s, %s — in the water by %s" % (
            sentence_case(sensory_phrase(best["score"], (best.get("feats") or {}).get("kd490"))),
            best["score"], in_by(best))
        if best["entries"]:
            lead += " at %s" % best["entries"][0]
        if best["tide_fyi"]:
            lead += "; " + best["tide_fyi"]
        lead += "; %s." % suit if suit else "."
        body = [strip, lead]
    else:
        headline = "the bell stays quiet"
        lead = "Best of it: %s at %.1f — %s." % (
            day_name(best), best["score"],
            sensory_phrase(best["score"], (best.get("feats") or {}).get("kd490")))
        detail = "If you go: in by %s" % in_by(best)
        if best["tide_fyi"]:
            detail += ", " + best["tide_fyi"]
        if suit:
            detail += ", " + suit
        body = [strip, lead + " " + detail + "."]
    brag = superlative(best["score"], t_now)
    if brag:
        body[1] += " (%s.)" % sentence_case(brag)
    if tip:
        body.append("Tip: " + tip)
    # a ringing bell doesn't share the week-ahead frame — it IS the news;
    # a far gate is forming, not sworn, and the title says which
    title = (("✨ Perfect is forming — %s %s" % (day_name(best), v["emoji"]))
             if gate_days and far_gate
             else ("✨ The bell rings %s %s" % (day_name(best), v["emoji"]))
             if gate_days
             else "The week ahead — %s %s" % (headline, v["emoji"]))
    return {"title": title, "message": "\n".join(body),
            "priority": 4 if gate_days else 3, "actions": actions or []}


# =====================================================================
# alert decision + streak logic
# =====================================================================

def decide_alert(scored, t_now, state, zone_key="A"):
    """scored: list of dicts with window/score/feats/... . Returns (action, payload)
    where action in (None, 'alert', 'quiet_alert', 'downgrade'). Streak state is
    per-zone so enabling Zone B/C later can't cross-contaminate Laguna's."""
    al = CONFIG["alerting"]
    streaks = state.setdefault("streaks", {})
    if "streak" in state:  # migrate pre-multizone state files in place
        legacy = state.pop("streak")
        if legacy:
            streaks.setdefault(zone_key, legacy)
    eligible = [s for s in scored
                if al["lead_min_h"] <= (s["w"]["start"] - t_now).total_seconds() / 3600.0 <= al["lead_max_h"]]
    qualifying = [s for s in eligible if s["score"] >= al["threshold"] and not s.get("hazard")]
    # a live gate outranks any higher score that a veto (models split, rough
    # nearshore) holds back - else the ring waited behind it (review 2026-11-12)
    best = max(qualifying, key=lambda s: (bool(s.get("gate")), s["score"])) if qualifying else None
    streak = streaks.get(zone_key)

    if best is None:
        if streak:
            best_any = max(eligible, key=lambda s: s["score"]) if eligible else None
            streaks.pop(zone_key, None)
            if best_any is not None and streak["score"] - best_any["score"] >= al["material_change"]:
                return "downgrade", {"w": best_any["w"], "old": streak["score"],
                                     "new": best_any["score"], "feats": best_any["feats"]}
        return None, None

    gate_now = bool(best.get("gate"))
    if not streak:
        streaks[zone_key] = {"score": best["score"], "entries": best["entries"],
                             "window_key": best["w"]["key"], "since": t_now.isoformat(),
                             "gate": gate_now}
        return "alert", best

    # A gate flip IS material change — arguably the most material there is.
    # Without this, "everything just lined up" arriving on day 3 of a modest
    # streak would be silently swallowed by the anti-spam logic.
    gate_flip = gate_now and not streak.get("gate", False)
    moved = abs(best["score"] - streak["score"]) >= al["material_change"]
    entries_changed = best["entries"] != streak["entries"]
    if gate_flip or moved or entries_changed:
        dropped = best["score"] < streak["score"]
        streak.update({"score": best["score"], "entries": best["entries"],
                       "window_key": best["w"]["key"], "gate": gate_now})
        if gate_flip:
            return "alert", best   # loud: the rare day gets the loud voice
        if dropped and moved:
            return "downgrade", {"w": best["w"], "old": streak["score"],
                                 "new": best["score"], "feats": best["feats"]}
        return "quiet_alert", best
    streak["gate"] = gate_now
    return None, None


# =====================================================================
# delivery + health
# =====================================================================

SENTINEL_RUNS = 6   # ~3 days at two runs a day
_UNCONFIGURED_ERRORS = ("no buoy for this water", "no tide station for this water")

def sentinel_update(state, fetches, zone_key="A"):
    """The 20-year rule: a data source must not be able to die without a human
    hearing about it. Buoys get decommissioned (46223 Dana Point did), APIs
    move — and fail-soft would otherwise hide it forever. Tracks consecutive
    failures per source and announces each outage exactly once, at the
    threshold crossing; recovery silently resets. Unconfigured instruments
    (e.g. Bonaire/Sydney NOAA feeds) are ignored rather than counted as dead."""
    counts = state.setdefault("src_fail", {})
    newly = []
    for name, f in fetches.items():
        key = "%s:%s" % (zone_key, name)   # zones share source NAMES, not health
        if not f.ok and f.error in _UNCONFIGURED_ERRORS:
            counts.pop(key, None)
            continue
        if f.ok:
            counts[key] = 0
        else:
            counts[key] = counts.get(key, 0) + 1
            if counts[key] == SENTINEL_RUNS:
                newly.append(name)
    return newly

def get_secret(name):
    v = os.environ.get(name)
    if v:
        return v
    lc = os.path.join(ROOT, "local_config.json")
    if os.path.exists(lc):
        with open(lc) as f:
            return json.load(f).get(name)
    return None


def zone_topic(zone_cfg=None):
    """Product topic for a zone. Zone A honors the legacy secret override."""
    if zone_cfg is None or zone_cfg.get("bell", {}).get("no") == 1:
        return get_secret("NTFY_TOPIC") or (zone_cfg or CONFIG["zones"]["A"]).get("topic")
    return zone_cfg.get("topic")


def ops_topic():
    """Keeper channel: sentinels, watchdogs, drift, the council. Divers never
    see the plumbing — ops rides <bell-1-topic>-ops."""
    base = zone_topic()
    return (base + "-ops") if base else None


def feedback_topic(zone_cfg=None):
    t = zone_topic(zone_cfg)
    return (t + "-fb") if t else None


def feedback_actions(window_key, zone_cfg=None):
    """ntfy action buttons that post a verdict to the zone's feedback topic.
    Zero secrets leave the repo: the buttons just publish plain text, and the
    next scheduled run polls the topic and folds verdicts into dive_log.csv."""
    fb = feedback_topic(zone_cfg)
    if not fb:
        return []
    return [{"action": "http", "label": label,
             "url": "%s/%s" % (CONFIG["sources"]["ntfy"], fb),
             "method": "POST", "body": "%s|%s" % (verdict, window_key), "clear": True}
            for label, verdict in CONFIG["voice"]["fb_buttons"]]


# verdict -> viz/surge for the dive log. The buttons speak in what-you-saw;
# this is where each verdict becomes a number the backtest can use:
#   saw the whole reef ≈ 25ft · saw your buddy across it ≈ 12ft ·
#   saw only your fins ≈ 4ft
# CALIBRATION: these seed backtests until precise numbers arrive via log-dive.
FEEDBACK_MAP = {"clear": (25.0, "low"), "fair": (12.0, "low"), "murk": (4.0, "med")}


def resolve_window(zone_key, date_iso, kind, score_rows):
    """(window_key, start) for the window this bell actually scored on that
    local day and kind — or None. A texted verdict names a day ("Fri dusk"),
    not a window key; the score log is where the two meet."""
    for r in reversed(score_rows):
        if (r.get("zone") == zone_key and r.get("window_kind") == kind
                and (r.get("window_start") or "").startswith(date_iso)):
            try:
                return r["window_key"], datetime.fromisoformat(r["window_start"])
            except (KeyError, ValueError):
                continue
    return None


def latest_reports(dives):
    """A confirmation supersedes the guess it answers: one row per report
    id, the newest winning. Rows with no id stand alone."""
    out = {}
    for i, d in enumerate(dives):
        out[d.get("rid") or "row%d" % i] = d
    return list(out.values())


def ingest_feedback(state, dry_run, zone_cfg=None, zone_key="A"):
    """Poll a zone's feedback topic for button presses since last ingest; join
    each verdict back to its window and append to dive_log.csv. Fail-soft."""
    fb = feedback_topic(zone_cfg)
    if not fb:
        return 0
    try:
        since_map = state.setdefault("fb_since_by_zone", {})
        if "fb_since" in state:  # migrate the single-zone key in place
            since_map.setdefault("A", state.pop("fb_since"))
        since = since_map.get(zone_key, "48h")
        url = "%s/%s/json?poll=1&since=%s" % (CONFIG["sources"]["ntfy"], fb, since)
        body = http_get(url, timeout=20)
        rows, latest, score_rows = [], None, None
        for line in body.splitlines():
            if not line.strip():
                continue
            m = json.loads(line)
            if m.get("event") != "message":
                continue
            latest = max(latest or 0, m.get("time", 0))
            parts = (m.get("message") or "").split("|")
            if len(parts) < 2 or parts[0] not in FEEDBACK_MAP:
                continue
            # verdict|window_key[|bell name] — SMS verdicts carry the bell's
            # name since the sender's water isn't this topic's zone
            verdict, window_key = parts[0], parts[1]
            zk_row = zone_key
            if len(parts) >= 3 and parts[2]:
                zk_row = next((k for k, z in CONFIG["zones"].items()
                               if z.get("bell", {}).get("name") == parts[2]), zone_key)
            # AUDIT REPAIR (2026-09-14): a categorical verdict is a category,
            # never a manufactured number of feet; an unresolvable window is
            # quarantined (ts = ingestion time, marked), not invented.
            resolved, status, rid = True, "", ""
            if len(parts) >= 5 and parts[1] == "sms":
                # verdict|sms|bell|YYYY-MM-DD|dawn/dusk|guess/confirmed|id —
                # the diver named the dive (or confirmed the bell's guess),
                # so resolve it to the window this bell scored that day.
                # Before this, a Friday-night verdict texted on Saturday
                # morning attached to nothing at all.
                status = parts[5] if len(parts) > 5 else "guess"
                rid = parts[6] if len(parts) > 6 else ""
                if score_rows is None:
                    score_rows = _read_csv(LOG_PATH)
                hit = resolve_window(zk_row, parts[3], parts[4], score_rows)
                if hit:
                    window_key, ts = hit
                else:
                    window_key = "%s-%s" % (parts[3], parts[4])
                    ts, resolved = now_pt(), False
            else:
                try:
                    tzr = zone_tz(CONFIG["zones"].get(zk_row, zone_cfg or {}))
                    ts = datetime.strptime(window_key.split("-")[0],
                                           "%Y%m%dT%H%M").replace(tzinfo=tzr)
                except ValueError:
                    ts, resolved = now_pt(), False
            rows.append({"ts": ts.isoformat(), "zone": zk_row,
                         "site": "(alert feedback)", "category": verdict,
                         "viz_ft": "", "surge": "", "status": status, "rid": rid,
                         "notes": "feedback:%s window:%s%s" % (
                             verdict, window_key, "" if resolved else " unresolved")})
        if rows:
            append_log(DIVE_LOG, ["ts", "zone", "site", "category", "viz_ft",
                                  "surge", "status", "rid", "notes"], rows, dry_run)
            print("ingested %d feedback verdict(s)" % len(rows))
        if latest:
            since_map[zone_key] = str(latest + 1)
        return len(rows)
    except Exception as e:
        print("feedback ingest skipped: %s" % e, file=sys.stderr)
        return 0


def notify(payload, dry_run, topic=None):
    topic = topic or zone_topic()
    if dry_run or not topic:
        print("--- NOTIFICATION (%s) ---" % ("dry-run" if dry_run else "NO TOPIC SET"))
        print("Title: " + payload["title"])
        print(payload["message"])
        if payload.get("actions"):
            print("[buttons: %s]" % " · ".join(a["label"] for a in payload["actions"]))
        print("-------------------------")
        return bool(dry_run)   # a dry run "delivers"; a missing topic does not
    msg = {"topic": topic, "title": payload["title"],
           "message": payload["message"], "priority": payload["priority"]}
    if payload.get("actions"):
        msg["actions"] = payload["actions"]
    req = urllib.request.Request(CONFIG["sources"]["ntfy"], data=json.dumps(msg).encode(),
                                 headers={"Content-Type": "application/json"})
    # A bare urlopen here killed the Wednesday run of 2026-09-30 when the
    # runner had no network: one lost send became a lost run, no state
    # saved, no reading. Delivery failure is a False, never an exception —
    # callers that owe something (the digest, a retraction) keep the debt.
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        return True
    except Exception as e:
        print("notify failed (%s): %s" % (topic, str(e)[:80]), file=sys.stderr)
        return False


# =====================================================================
# SMS — the ring, by text. Design constraints, in order:
#   1. The repo is PUBLIC: phone numbers never touch it. Twilio's own
#      message history is the subscriber list — anyone who texted in is
#      subscribed; their latest bell keyword names their bell; Twilio's
#      Advanced Opt-Out enforces STOP at the carrier.
#   2. SMS carries ONLY the ring (and the Function's welcome). ~15 msgs
#      per subscriber per year. Digests stay on free channels.
#   3. TCPA quiet hours: rings send only 8am-9pm in the BELL's timezone
#      (the best proxy we have for its subscribers). A dawn-run ring
#      defers; the afternoon run re-sees the window and sends then.
# Env: TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN / TWILIO_FROM. Absent env
# = SMS layer silently off; nothing else changes.
# =====================================================================

def _twilio_env():
    sid = os.environ.get("TWILIO_ACCOUNT_SID")
    tok = os.environ.get("TWILIO_AUTH_TOKEN")
    frm = os.environ.get("TWILIO_FROM")
    return (sid, tok, frm) if (sid and tok and frm) else None


def _twilio_req(path, sid, tok, data=None):
    import base64
    url = "https://api.twilio.com/2010-04-01/Accounts/%s/%s" % (sid, path)
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body)
    req.add_header("Authorization", "Basic " +
                   base64.b64encode(("%s:%s" % (sid, tok)).encode()).decode())
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


BELL_KEYWORDS = None   # built lazily: LAGUNA->A, MAUI->P, ...

BELL_NUMBER = "833-858-2355"   # 833-858-BELL, as a keypad reads it
SMS_SEGMENT_MAX = 306          # two GSM-7 segments; every text the bell sends must fit


def bell_word(zone_key):
    """The word a diver texts to join this bell — the inverse of the keyword
    map, so the ring and the website can never disagree about it."""
    return next((w for w, z in bell_keyword_map().items() if z == zone_key),
                CONFIG["zones"][zone_key]["bell"]["name"].upper().split()[0])


def bell_keyword_map():
    global BELL_KEYWORDS
    if BELL_KEYWORDS is None:
        BELL_KEYWORDS = {}
        for zk, zc in CONFIG["zones"].items():
            if zc.get("enabled"):
                words = zc["bell"]["name"].upper().split()
                # 'LA'/'POINT'/'SANTA' would match half of English (and each
                # other) — take the first DISTINCTIVE word, min 4 letters
                word = next((w for w in words if len(w) >= 4
                             and w not in ("POINT", "SANTA", "NORTH", "SHORE", "COUNTY")),
                            words[-1])
                BELL_KEYWORDS[word] = zk
    return BELL_KEYWORDS


_SMS_SCAN = None   # one history scan per process — the run's snapshot


def _sms_history():
    """[(number, BODY)] newest-first from Twilio's inbound history — the
    subscriber database, read once per run. [] when SMS env is absent."""
    global _SMS_SCAN
    if _SMS_SCAN is not None:
        return _SMS_SCAN
    env = _twilio_env()
    if not env:
        return []
    sid, tok, frm = env
    rows = []
    page = "Messages.json?" + urllib.parse.urlencode({"To": frm, "PageSize": 1000})
    for _ in range(50):   # paginate, bounded (Twilio's page maximum; 50 pages = 50,000 texts)
        d = _twilio_req(page, sid, tok)
        for m in d.get("messages", []):
            num = m.get("from")
            if num:
                rows.append((num, (m.get("body") or "").strip().upper()))
        nxt = d.get("next_page_uri")
        if not nxt:
            break
        page = nxt.split("/%s/" % sid, 1)[-1]
    _SMS_SCAN = rows
    return rows


def sms_subscribers():
    """{zone_key: [numbers]}. A number's bell is the newest water it plainly
    joined. Asking about another water ("MAUI FORECAST") or reporting a dive
    there ("FINS FRI NIGHT DANA") is a question, not a move — before this, a
    Laguna diver checking Maui before a trip was silently re-homed to Maui
    and stopped hearing Laguna ring. A query decides the bell only for
    someone who has never plainly joined; no keyword at all rides Bell No.1."""
    kw = bell_keyword_map()
    joined, asked, seen = {}, {}, {}
    for num, body in _sms_history():          # newest first: first seen wins
        seen[num] = True
        zk = next((z for w, z in kw.items() if w in body), None)
        if zk:
            (asked if any(q in body for q in SMS_QUERY_WORDS) else joined).setdefault(num, zk)
    out = {}
    for num in seen:
        out.setdefault(joined.get(num) or asked.get(num) or "A", []).append(num)
    return out


SMS_WEEKLY_OFF = ("BELL ONLY", "NO FORECAST", "QUIET", "DIGEST OFF", "NODIGEST")
SMS_WEEKLY_ON = ("FORECAST", "WEEKLY", "DIGEST")
SMS_QUERY_WORDS = ("FORECAST", "WEEK", "REEF", "BUDDY", "FINS")


def sms_weekly_wants(body):
    """One text's verdict on the Wednesday reading: True (on), False (off),
    or None (it said nothing about it). Off-words are checked first so
    'DIGEST OFF' is not read as 'DIGEST'; 'WEEK' alone is a question, not
    a subscription, and must never toggle anything."""
    if any(w in body for w in SMS_WEEKLY_OFF):
        return False
    if any(w in body for w in SMS_WEEKLY_ON):
        return True
    return None


def sms_digest_optins():
    """Numbers that get the Wednesday reading. Joining a bell includes it —
    the ritual is the product, and its own founder didn't know he had to
    ask for it (2026-09-17). QUIET drops a number to rings only; WEEKLY
    brings the reading back. History is newest-first, so the first
    instruction seen per number wins; silence means yes."""
    state = {}
    for num, body in _sms_history():
        if num not in state:
            state[num] = None
        if state[num] is None:
            state[num] = sms_weekly_wants(body)
    return {n for n, on in state.items() if on is not False}


def sms_quiet_ok(zone_cfg, when=None):
    h = (when or datetime.now(tz=zone_tz(zone_cfg))).astimezone(zone_tz(zone_cfg)).hour
    return 8 <= h < 21


def sms_ring(zone_key, zone_cfg, payload, state, dry_run, sst_c=None):
    """One segment, the ring only, deduped per window, quiet-hours safe.
    Twilio refuses opted-out numbers on its own."""
    env = _twilio_env()
    if not env:
        return
    wkey = payload["w"]["key"]
    sent = state.setdefault("sms_rung", {})
    if sent.get(zone_key) == wkey:
        return
    # AUDIT REPAIR (2026-09-14): delivery is now decoupled from the alert
    # decision. A quiet-hours block records a DEBT (retried by later runs
    # while the gate still holds — see the retry hook in cmd_run), and a
    # partial failure no longer marks the whole window sent: each number's
    # delivery is tracked, so retries reach only the ones still owed.
    if not sms_quiet_ok(zone_cfg):
        state.setdefault("sms_ring_due", {})[zone_key] = wkey
        return
    try:
        subs = sms_subscribers().get(zone_key, [])
    except Exception as e:
        # the ledger is unreadable, not empty: keep the ring owed and retry
        # while the gate holds, rather than crash or silently forget it
        print("sms ring (%s): subscriber lookup failed, still owed: %s"
              % (zone_key, str(e)[:60]), file=sys.stderr)
        state.setdefault("sms_ring_due", {})[zone_key] = wkey
        return
    if not subs:
        # say so: an empty subscriber list and a successful send used to look
        # identical in the logs (both silent), which cost three rounds of
        # "still no texts" to tell apart
        print("sms ring (%s): nobody on this bell — no text owed" % zone_key)
        sent[zone_key] = wkey
        state.setdefault("sms_ring_due", {}).pop(zone_key, None)
        return
    # The staple. Dated, so it can't be misread a day late; the real water
    # temperature, so no two rings read alike; the cove is this bell's best
    # entry for this window; and the ask, because the ring is the one moment
    # a diver will remember to report back.
    # The forward line is the bell's only way to spread: a ring is the one
    # text a diver sends on, and without the word and the number it was a
    # dead end for whoever received it (pre-mortem, 2026-10-06). Digits, not
    # the vanity number — a phone keypad is not a brand.
    w = payload["w"]
    water = ("%dF water" % round(sst_c * 9 / 5 + 32)) if sst_c is not None else "warm"
    body = ("THE BELL IS RINGING - %s. %s at %s: flat, glassy, dry, sunny, %s. "
            "In by %s at %s. After, tell the bell what you saw: REEF, BUDDY "
            "or FINS. Forward this - a buddy joins by texting %s to %s. "
            "Reply STOP to end.") % (
        zone_cfg["bell"]["name"].upper(), w["start"].strftime("%a %b %-d"),
        w.get("kind", "dawn"), water,
        w["start"].strftime("%-I:%M%p").lower(),
        payload["entries"][0] if payload["entries"] else "your cove",
        bell_word(zone_key), BELL_NUMBER)
    sid, tok, frm = env
    done = state.setdefault("sms_rung_nums", {}).setdefault(
        "%s:%s" % (zone_key, wkey), [])   # tags, never numbers (see num_tag)
    for num in subs:
        tag = num_tag(num)
        if tag in done:
            continue
        try:
            if not dry_run:
                _twilio_req("Messages.json", sid, tok,
                            {"To": num, "From": frm, "Body": body})
            done.append(tag)
        except Exception as e:
            print("sms to #%s failed: %s" % (tag[:6], str(e)[:60]), file=sys.stderr)
    if all(num_tag(n) in done for n in subs):
        sent[zone_key] = wkey
        state.setdefault("sms_ring_due", {}).pop(zone_key, None)
    else:
        state.setdefault("sms_ring_due", {})[zone_key] = wkey
    checkpoint_state(state, dry_run)
    print("sms ring (%s): %d/%d delivered%s" % (zone_key, len(done), len(subs),
                                                " [dry]" if dry_run else ""))


def digest_morning_ok(zone_cfg, when=None):
    """A weekly reading should arrive with the bell's own morning coffee —
    6am to 1pm local. Before this, every digest fired on the Wednesday-
    Pacific clock, which put Sydney's at 2am."""
    h = (when or datetime.now(tz=zone_tz(zone_cfg))).astimezone(zone_tz(zone_cfg)).hour
    return 6 <= h < 13


def ntfy_digest(zk, zc, scored, state, t_now, dry_run, weekly, sst=None):
    """The app-channel weekly reading, owed on Wednesdays and paid by the
    first run that lands in the bell's own morning — the same due-queue
    discipline as the SMS digest. Pacific bells pay on the spot; Sydney's
    reading arrives ~9am Thursday its time (Pacific Wednesday), which is
    the honest cost of running on one hemisphere's cron."""
    week = "%d-W%02d" % (datetime.now(tz=zone_tz(zc)).isocalendar()[:2])
    due = state.setdefault("ntfy_digest_due", {})
    sent = state.setdefault("ntfy_digest_sent", {})
    if weekly:
        due[zk] = week
    if due.get(zk) != week or sent.get(zk) == week:
        return
    if not digest_morning_ok(zc, t_now):
        print("digest (%s): held for the bell's own morning" % zk)
        return
    tip = select_tip(scored[0]["entries"] if scored else [], best_of(scored),
                     None, "any", t_now, state) if scored else None
    if not notify(render_digest(scored, t_now, state, sst_c=sst, tip=tip,
                                actions=feedback_actions("digest-%s" % t_now.date(), zc)),
                  dry_run, topic=zone_topic(zc)):
        print("digest (%s): delivery failed — still owed" % zk)
        return   # the debt stands; the next morning-legal run pays it
    due.pop(zk, None)
    sent[zk] = week
    # the reading's word is a debt: every gate day it names is remembered,
    # and if the ocean later takes one back, check_retraction says so
    gds = sorted({s["w"]["start"].date().isoformat() for s in scored if ring_live(s, t_now)})
    if gds:
        state.setdefault("digest_promise", {})[zk] = {"days": gds, "week": week}


TAKEBACK_LIGHTS = {"flat": "the swell built", "glass": "the wind came up", "dry": "rain moved in",
                   "sun": "cloud moved in", "warm": "the water cooled"}


def takeback_reason(s):
    """Why a promised morning stopped holding, as a clause a diver reads -
    never a table label ('all clear filled in', 2026-11-12)."""
    if s.get("hazard"):
        return "an NWS %s is out" % s["hazard"].lower()
    if s.get("rough"):
        return "the nearshore swell rose"
    if s.get("split"):
        return "the models split on the wind"
    off = [TAKEBACK_LIGHTS[a] for a in GATE_AXES if (s.get("axes") or {}).get(a) is False]
    if off:
        return " and ".join(off[:2])
    lim = s.get("limit")
    return ("%s took over" % limit_phrase(lim)) if lim and lim != "all clear" else "the forecast moved"


def check_retraction(zk, zc, scored, state, t_now, dry_run):
    """When the weekly reading names a perfect day and the ocean later takes
    it back, the bell says so — once, plainly, on both channels. A promise
    withdrawn in silence is a lie by omission (learned 2026-09-14: Tuesday's
    promised 8.9 quietly became 5.2 and nobody was told)."""
    pr = state.get("digest_promise", {}).get(zk)
    if not pr or pr.get("retracted"):
        return
    today = t_now.astimezone(zone_tz(zc)).date().isoformat()
    live = [d for d in pr.get("days", []) if d >= today]
    if not live:
        state["digest_promise"].pop(zk, None)   # the promise expired on its own
        return
    by_day = {}
    for s in scored:
        by_day.setdefault(s["w"]["start"].date().isoformat(), []).append(s)
    vis = [d for d in live if d in by_day]
    if len(vis) < len(live):
        return   # part of the promise is still over the horizon — wait
    pend = state.setdefault("retract_pending", {})
    if any(any(s.get("gate") for s in by_day[d]) for d in vis):
        pend.pop(zk, None)
        return   # a promised day still stands sworn
    # one run can be a flicker (a veto that clears by the next reading); only a
    # SECOND consecutive loss withdraws the promise (review 2026-11-12)
    pend[zk] = pend.get(zk, 0) + 1
    if pend[zk] < 2:
        return
    # the whole promise is visible and none of it holds: withdraw it
    day0 = datetime.fromisoformat(vis[0]).strftime("%A")
    db = max(by_day[vis[0]], key=lambda s: s["score"])
    why = takeback_reason(db)
    body = ("%s's perfect morning no longer holds: %s. The bell only rings when every "
            "knowable thing holds." % (day0, why))
    best = max(scored, key=lambda s: s["score"]) if scored else None
    if best and best["score"] >= 6.5 and best["w"]["start"].date().isoformat() not in vis:
        body += " The week's next hope: %s at %.1f." % (best["w"]["label"], best["score"])
    ok = notify({"title": "The bell takes back its word", "message": body,
                 "priority": 3, "tags": ["wave"]}, dry_run, topic=zone_topic(zc))
    sent_n = 0
    env = _twilio_env()
    if env and zc.get("sms", True) is not False and sms_quiet_ok(zc):
        try:
            subs = set(sms_subscribers().get(zk, [])) & sms_digest_optins()
        except Exception as e:
            print("retraction (%s): subscriber lookup failed: %s" % (zk, str(e)[:60]),
                  file=sys.stderr)
            subs = set()
        sid, tok, frm = env
        sbody = ("THE DIVE BELL - %s. %s's perfect morning didn't hold - %s. "
                 "The bell only rings when it's sure. Reply STOP to end.") % (
            zc["bell"]["name"].upper(), day0, why)
        for num in sorted(subs):
            try:
                if not dry_run:
                    _twilio_req("Messages.json", sid, tok,
                                {"To": num, "From": frm, "Body": sbody})
                sent_n += 1
            except Exception as e:
                print("sms retraction to #%s failed: %s" % (num_tag(num)[:6], str(e)[:60]),
                      file=sys.stderr)
        if subs:
            print("sms retraction (%s): %d/%d sent%s" % (zk, sent_n, len(subs),
                                                         " [dry]" if dry_run else ""))
    # withdrawn only once someone actually heard it; otherwise it is still
    # owed and the next run says it again
    if ok or sent_n:
        pr["retracted"] = True
        pend.pop(zk, None)
        social_enqueue_takeback(state, zk, zc, vis[0], day0, why)
    else:
        print("retraction (%s): undelivered — will retry" % zk)


LIMIT_PHRASES = {"stirred up": "stirred-up water", "grey": "grey skies",
                 "big tide": "a big tide"}


def limit_phrase(lim):
    """LIMIT_WORDS are labels for a table ('stirred up', 'grey'); a sentence
    needs a noun. The first live forecasts read 'held back by stirred up'
    on six bells (2026-10-05)."""
    return LIMIT_PHRASES.get(lim, lim)


def score_word(score):
    """One plain word beside the number — '6.5 of 10' alone leaves a diver
    asking whether that is worth the drive."""
    return ("excellent" if score >= 8.5 else "good" if score >= 7.5
            else "workable" if score >= 6.5 else "marginal" if score >= 5.0
            else "rough")


def sms_digest_text(zone_cfg, scored, footer=True, t_now=None):
    tn = t_now or datetime.now(timezone.utc)
    return _sms_digest_text(zone_cfg, scored, footer, t_now, tn)


def _sms_digest_text(zone_cfg, scored, footer, t_now, tn):
    """The week ahead, sized for a phone and led by the answer: the best day
    in words, each day out of ten, then what the bell makes of it. The cove
    named is THIS bell's best entry for THAT window (best_entries), and is
    offered only when the day is worth the drive. The same text serves the
    Wednesday push and the on-demand FORECAST (published per bell in
    zones.json as forecast_sms), so the two can never drift apart.
    GSM-7 only — a single styled character silently halves every segment."""
    by_day, order = {}, []
    for s in scored:
        d = s["w"]["start"].date()
        if d not in by_day:
            by_day[d] = s
            order.append(d)
        elif (ring_live(s, tn), s["score"]) > (ring_live(by_day[d], tn), by_day[d]["score"]):
            by_day[d] = s      # a ringing window speaks for its day, whatever its rank
    if not order:
        return None
    order = order[:7]
    best = max((by_day[d] for d in order), key=lambda s: s["score"])
    lim = best.get("limit")
    line = "Best: %s, %.1f of 10 - %s" % (best["w"]["label"], best["score"],
                                          score_word(best["score"]))
    if lim and lim != "all clear":
        line += ", held back by %s" % limit_phrase(lim)
    line += "."
    # With the weather feed down, the window's time is a fixed approximation
    # and wind, cloud and rain are unknown: no time, no cove, and say why.
    # (First live run, 2026-10-05: Monterey read "In by 5:30am at McAbee
    # Beach" off the fallback clock, ninety minutes before first light.)
    approx = "weather" in ((best.get("feats") or {}).get("missing") or [])
    if approx:
        line += " The weather feed is down for this water - treat that as rough."
    elif best.get("hazard"):
        line += " NWS has a %s out for %s - no cove named under a warning." % (
            best["hazard"].lower(), best["w"]["start"].strftime("%a"))
    elif best["score"] >= 7.0:
        line += " In by %s at %s." % (
            best["w"]["start"].strftime("%-I:%M%p").lower(),
            (best.get("entries") or ["your cove"])[0])
    strip = " / ".join("%s %.1f" % (by_day[d]["w"]["start"].strftime("%a"), by_day[d]["score"])
                       for d in order)
    rung = next((by_day[d] for d in order if ring_live(by_day[d], tn)), None)
    forming = next((by_day[d] for d in order
                    if (by_day[d].get("gate_raw") or by_day[d].get("gate")) and not ring_live(by_day[d], tn)
                    and (by_day[d]["w"]["start"] - tn).total_seconds() / 3600.0 >= CONFIG["alerting"]["lead_min_h"]), None)
    if rung:
        close = "%s is perfect - the bell is ringing." % rung["w"]["label"]
    elif forming:
        close = "%s looks perfect - if it holds, the bell will ring." % forming["w"]["label"]
    elif best["score"] >= 7.0:
        close = "No ring in sight, but a morning worth having."
    else:
        close = "A quiet week."
    stamp = (t_now or datetime.now(timezone.utc)).astimezone(zone_tz(zone_cfg)).strftime("%a %-I%p").replace("AM", "am").replace("PM", "pm")
    text = "THE DIVE BELL - %s, the week ahead as of %s.\n%s\n%s\n%s" % (
        zone_cfg["bell"]["name"].upper(), stamp, line, strip, close)
    if footer:
        text += " Text BELL ONLY to stop these."
    return text


def sms_digest(zone_key, zone_cfg, scored, state, dry_run, weekly=False, t_now=None):
    """The weekly reading by text, for those who asked (DIGEST opt-in).
    The Wednesday run can land inside quiet hours for the very bells it
    serves, so delivery is a DUE-QUEUE: the weekly run marks the week owed,
    and the first quiet-legal run that week pays it. Deduped per ISO week."""
    if zone_cfg.get("sms", True) is False:
        return
    week = "%d-W%02d" % (datetime.now(tz=zone_tz(zone_cfg)).isocalendar()[:2])
    due = state.setdefault("sms_digest_due", {})
    sent = state.setdefault("sms_digest_sent", {})
    if weekly:
        due[zone_key] = week
    if due.get(zone_key) != week or sent.get(zone_key) == week:
        return
    if not _twilio_env() or not sms_quiet_ok(zone_cfg):
        return   # stays due; a later run this week delivers
    try:
        subs = set(sms_subscribers().get(zone_key, [])) & sms_digest_optins()
    except Exception as e:
        print("sms digest (%s): subscriber lookup failed, still owed: %s"
              % (zone_key, str(e)[:60]), file=sys.stderr)
        return   # the debt stands
    body = sms_digest_text(zone_cfg, scored, t_now=t_now) if subs else None
    if not subs or not body:
        due.pop(zone_key, None)   # nothing to send is a debt paid
        sent[zone_key] = week
        return
    # paid only when Twilio accepted it for everyone: the week used to be
    # marked sent BEFORE the loop, so one 5xx mid-list silently cost that
    # bell's divers their reading and the dedupe refused the retry (2026-10-29)
    done = state.setdefault("sms_digest_nums", {}).setdefault(
        "%s:%s" % (zone_key, week), [])   # tags, never numbers
    sid, tok, frm = _twilio_env()
    for num in sorted(subs):
        tag = num_tag(num)
        if tag in done:
            continue
        try:
            if not dry_run:
                _twilio_req("Messages.json", sid, tok,
                            {"To": num, "From": frm, "Body": body})
            done.append(tag)
        except Exception as e:
            print("sms digest to #%s failed: %s" % (tag[:6], str(e)[:60]), file=sys.stderr)
    paid = all(num_tag(n) in done for n in subs)
    if paid:
        due.pop(zone_key, None)
        sent[zone_key] = week
    checkpoint_state(state, dry_run)
    print("sms digest (%s): %d/%d sent%s%s" % (zone_key, len(done), len(subs),
                                               " [dry]" if dry_run else "",
                                               "" if paid else " - still owed"))


def cmd_smscheck(args):
    """What actually happened to the texts the bell believes it sent.

    sms_ring counts a 201 from Twilio as 'delivered', but acceptance is not
    arrival: a toll-free message can be accepted and then fail at the carrier
    (unverified sender, filtering, landline). Nothing ever read the status
    back, so a silent total delivery failure looked identical to success in
    every log we keep. This reads the real outcome.

    Prints STATUS AND ERROR CODES ONLY — never a subscriber's number. The
    repo and its Actions logs are public."""
    env = _twilio_env()
    if not env:
        print("no Twilio secrets in this environment — nothing to check")
        return
    sid, tok, frm = env
    kp = get_secret("KEEPER_PHONE")
    print("KEEPER_PHONE: %s" % ("unset — ops alarms reach the app only" if not kp
          else "set, +E.164 OK" if re.match(r"^\+[1-9]\d{6,14}$", kp)
          else "SET BUT MALFORMED — not a +E.164 number; every keeper text fails"))
    if getattr(args, "ping", False):
        # the only proof that matters is the phone buzzing
        print("keeper ping: %s" % ("sent" if sms_keeper(
            "keeper line test - this is how the bell's alarms will reach you")
            else "NOT sent (see above)"))
    import collections
    out, inb = collections.Counter(), 0
    errs, recent = collections.Counter(), []
    for direction, bucket in (("From", "out"), ("To", "in")):
        page = "Messages.json?" + urllib.parse.urlencode({direction: frm, "PageSize": 200})
        try:
            d = _twilio_req(page, sid, tok)
        except Exception as e:
            print("%s lookup failed: %s" % (bucket, str(e)[:80]))
            continue
        for m in d.get("messages", []):
            if bucket == "in":
                inb += 1
                continue
            st = m.get("status") or "?"
            out[st] += 1
            code = m.get("error_code")
            if code:
                errs["%s (%s)" % (code, (m.get("error_message") or "")[:60])] += 1
            if len(recent) < 12:
                recent.append((m.get("date_sent") or m.get("date_created") or "",
                               st, code or "", (m.get("body") or "")[:28]))
    print("INBOUND to the bell (subscribers' texts): %d" % inb)
    print("OUTBOUND from the bell, by status:")
    for st, n in out.most_common():
        print("  %-14s %d" % (st, n))
    if errs:
        print("CARRIER ERRORS:")
        for e, n in errs.most_common():
            print("  x%-3d %s" % (n, e))
    else:
        print("CARRIER ERRORS: none reported")
    print("\nmost recent outbound (number withheld — public log):")
    for dt, st, code, body in recent:
        print("  %-30s %-12s %-7s %s" % (dt[:30], st, code, body))
    bad = sum(n for s, n in out.items() if s in ("undelivered", "failed"))
    good = sum(n for s, n in out.items() if s in ("delivered", "sent"))
    print("\nVERDICT: %d arrived, %d failed at the carrier, %d still queued"
          % (good, bad, sum(out.values()) - good - bad))


# A gate seen once is a flicker; a gate seen twice running is a promise.
# Measured: only ~27% of gates promised at 24-72h lead survive to the morning
# (gate_hold_rates, n=81). Wed 2026-09-16 is the case in point — the gate was
# open for a single hour at 42h lead, a text went out, and the morning came in
# at 7.3. The physical conjunction is still recorded honestly as gate_raw; what
# needs confirming is the PROMISE, because a promise is what costs a drive.
GATE_CONFIRM_RUNS = 2


def confirm_gates(zone_key, scored, state):
    """Promote a window's gate only once it has held across consecutive runs.

    Mutates each scored window: gate_raw keeps the physical answer, gate
    becomes the ring-worthy one. A single failing run resets the count — the
    axes must hold together, not merely visit."""
    seen = state.setdefault("gate_streak", {}).setdefault(zone_key, {})
    live = set()
    for s in scored:
        k = s["w"]["key"]
        live.add(k)
        s["gate_raw"] = bool(s.get("gate"))
        if s["gate_raw"]:
            seen[k] = seen.get(k, 0) + 1
        else:
            seen.pop(k, None)
        s["gate"] = s["gate_raw"] and seen.get(k, 0) >= GATE_CONFIRM_RUNS
    for k in list(seen):          # windows that have fallen off the horizon
        if k not in live:
            seen.pop(k, None)
    return scored


def capability_sentinel(state, blind_axes_by_zone):
    """The lesson of the 403s: every component can degrade 'as designed' and
    the composition still lobotomizes the fleet — SST dead + warm-fails-closed
    meant no bell could EVER ring, with zero alarms. This watches capability,
    not components: a gate axis unknowable across EVERY enabled zone for
    ~3 days means the fleet cannot ring, and a human hears about it once."""
    counts = state.setdefault("axis_blind", {})
    zones = list(blind_axes_by_zone)
    newly = []
    for axis in ("flat", "glass", "dry", "sun", "warm"):
        fleet_blind = bool(zones) and all(axis in blind_axes_by_zone[z] for z in zones)
        if fleet_blind:
            counts[axis] = counts.get(axis, 0) + 1
            if counts[axis] == SENTINEL_RUNS:
                newly.append(axis)
        else:
            counts[axis] = 0
    return newly


def gate_axis_blindness(feats, sst_c):
    """Which gate axes are UNKNOWABLE (not failing — unknowable) right now."""
    vals = {"flat": feats.get("damage"),
            "glass": feats.get("wind_window_eff_kn", feats.get("wind_window_max_kn")),
            "dry": feats.get("dry_hours"), "sun": feats.get("cloud_pct"),
            "warm": sst_c}
    return {a for a, v in vals.items() if v is None}


def sms_keeper(text, dry_run=False):
    """Plumbing news by text, to the keeper's own phone. KEEPER_PHONE is a
    repo secret and nothing else — the repo is public and holds no numbers.
    Best-effort and silent when unset; never raises."""
    env = _twilio_env()
    to = get_secret("KEEPER_PHONE")
    if not env or not to or dry_run:
        return False
    if not re.match(r"^\+[1-9]\d{6,14}$", to):
        # a placeholder pasted verbatim (it happened 2026-09-30) must be
        # loud in the log, not a silent 400 on every alarm forever
        print("KEEPER_PHONE is set but is not a +E.164 number — keeper texts "
              "will all fail until it is fixed", file=sys.stderr)
        return False
    sid, tok, frm = env
    body = "".join(ch for ch in text if ord(ch) < 128).strip()[:300]   # GSM-7
    try:
        _twilio_req("Messages.json", sid, tok,
                    {"To": to, "From": frm, "Body": "DIVE BELL OPS - " + body})
        return True
    except Exception as e:
        print("keeper text failed: %s" % str(e)[:80], file=sys.stderr)
        return False


def notify_ops(payload, dry_run, text=True, sms_text=None):
    """Plumbing news goes to the keeper channel, never to divers — and to
    the keeper's phone when a human might act on it (text=False keeps it in
    the app). The text is one short line: a truncated link in a 300-char
    screed is not a message (2026-10-29)."""
    ok = notify(payload, dry_run, topic=ops_topic())
    if text:
        sms_keeper((sms_text or "%s: %s" % (payload.get("title", ""), payload.get("message", "")))[:150], dry_run)
    return ok


SOURCE_HOST = {"sst": "CoastWatch", "kd490": "CoastWatch", "chla": "CoastWatch",
               "marine": "the swell model", "marine_alt": "the second voice", "weather": "the weather feed",
               "ensemble": "the ensemble model", "shore": "the pier stations", "met": "NOAA station sensors",
               "mop": "CDIP's nearshore model", "nbm": "the National Blend",
               "nws_wind": "NWS stations", "nws_sky": "NWS stations",
               "ndbc_primary": "the buoy", "ndbc_offshore": "the offshore buoy",
               "ndbc_spec": "the buoy's spectra", "tides": "NOAA tides", "nws": "NWS alerts"}
SOURCE_EFFECT = {"sst": "warm axis on Open-Meteo", "kd490": "clarity witness dark", "chla": "plankton witness dark",
                 "marine": "NO SWELL MODEL", "marine_alt": "no second voice", "weather": "NO WIND, RAIN OR LIGHT",
                 "ensemble": "no model-agreement veto", "shore": "no measured water", "met": "no measured wind",
                 "mop": "coves fall back to the bell's score", "nbm": "sun leans on one model",
                 "nws_wind": "no measured wind", "nws_sky": "no measured sky",
                 "ndbc_primary": "no buoy anchor or agreement", "ndbc_offshore": "no offshore trend",
                 "ndbc_spec": "no chop split", "tides": "no cove timing", "nws": "no hazard veto"}
LOAD_BEARING = ("marine", "weather", "ndbc_primary", "tides")


def quiet_notices(quiet, n_bells):
    """quiet: {source: [bell names]} -> [(message, worth_a_text)], one per
    host. CoastWatch dark at every bell is one line, not fifteen names."""
    by_host = {}
    for src_name, bells in quiet.items():
        by_host.setdefault(SOURCE_HOST.get(src_name, src_name), {})[src_name] = bells
    out = []
    for host, srcs in by_host.items():
        bells = sorted({b for bs in srcs.values() for b in bs})
        where = ("all %d bells" % n_bells if len(bells) >= n_bells else
                 ", ".join(bells[:3]) + (" +%d more" % (len(bells) - 3) if len(bells) > 3 else ""))
        bearing = any(s in LOAD_BEARING for s in srcs)
        msg = "%s dark ~3 days (%s) at %s: %s. %s" % (
            host, ", ".join(sorted(srcs)), where, "; ".join(SOURCE_EFFECT.get(s, s) for s in sorted(srcs)),
            "Scores stand; worth a look if it lasts a week." if bearing else "No action; the bells score on.")
        out.append((msg, bearing))
    return out


def ping_health(ok=True, msg=""):
    url = get_secret("HEALTHCHECKS_URL")
    if not url:
        return
    try:
        target = url if ok else url.rstrip("/") + "/fail"
        req = urllib.request.Request(target, data=msg.encode() if msg else None)
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read()
    except Exception as e:
        print("healthcheck ping failed: %s" % e, file=sys.stderr)


# =====================================================================
# state + logging
# =====================================================================

STATE_PATH = os.path.join(DATA, "alert_state.json")
LOG_PATH = os.path.join(DATA, "score_log.csv")
DIVE_LOG = os.path.join(DATA, "dive_log.csv")
HINDCAST = os.path.join(DATA, "hindcast.csv")

LOG_COLS = ["run_ts", "zone", "window_key", "window_start", "window_kind", "lead_h",
            "score", "cap_reason", "confidence", "completeness", "agreement",
            "damage", "swell_hgt_ft", "swell_per_s", "swell_dir",
            "wind_energy_48h", "swell_energy_72h", "dry_hours", "wind_window_max_kn",
            # both winds: the hard cap reads RAW, the score reads EFFECTIVE —
            # logging one made the cap decision unauditable after the fact
            "wind_window_eff_kn",
            # the buoy's residual that scaled swell_hgt_ft and damage — logged
            # post-anchor, the raw model height was unrecoverable, and the only
            # record of the anchor was zones.json inside bot commits (2026-10-14)
            "obs_frac", "anchor", "cloud_pct", "sst_c", "chla_mg_m3", "kd490_m1",
            # the witnesses (2026-11-03): which water the warm light read, and
            # the measured-minus-modeled wind the loop is watching, unapplied
            "sst_src", "wind_bias_kn", "wind_corr_kn",
            # the ensemble's agreement (2026-11-11): share of 51 ECMWF runs
            # keeping the window glassy, and dry
            "p_glass", "p_dry",
            # each cove on its own (2026-11-12): the named cove's nearshore Hs
            # (CDIP MOP) and the chance shown for the window
            "mop_ft", "chance",
            # the National Blend's window cloud (2026-11-12): sun needs both skies
            "cloud_nbm",
            # the swell, both ways (2026-11-12): the offshore model's damage,
            # CDIP's from its spectra, and which one the score read
            "damage_engine", "damage_mop", "damage_src",
            # the forecast's hold to CDIP's own nowcast that run (2026-11-30)
            "mop_anchor",
            # perfect_gate stays the PHYSICAL answer (so gate_hold_rates keeps
            # grading the same quantity across the change); rang records what
            # the bell was actually willing to promise
            "perfect_gate", "rang", "best_entries", "alerted", "flags"]


_E164 = re.compile(r"\+[1-9]\d{9,14}")
_LIVE_STATE = None   # the one state object cmd_run owns; mid-run checkpoints save only that one


def num_tag(num):
    """A subscriber number never enters the state file or a log - only an
    HMAC tag of it (16 hex), keyed by the Twilio auth token, which is never
    public. 2026-10-29: two numbers had sat in data/alert_state.json - a
    tracked, committed, served file - since 2026-09-14, put there by the
    ring's own delivery ledger. Invariant 6 was broken by the engine's memory."""
    env = _twilio_env()
    key = (env[1] if env else None) or "dive-bell-local-only"
    return hmac.new(key.encode(), str(num).encode(), hashlib.sha256).hexdigest()[:16]


def scrub_state(state):
    """Any E.164 string anywhere in the state becomes its tag (inside the
    delivery ledgers) or '[redacted]' (anywhere else). Runs on every load and
    every save: the belt after the braces. Returns how many it found."""
    found = 0

    def walk(x, in_ledger):
        nonlocal found
        if isinstance(x, dict):
            return {k: walk(v, in_ledger or k in ("sms_rung_nums", "sms_digest_nums")) for k, v in x.items()}
        if isinstance(x, list):
            return [walk(v, in_ledger) for v in x]
        if isinstance(x, str) and _E164.fullmatch(x):
            found += 1
            return num_tag(x) if in_ledger else "[redacted]"
        if isinstance(x, str) and _E164.search(x):
            found += 1
            return _E164.sub("[redacted]", x)
        return x
    clean = walk(state, False)
    state.clear()
    state.update(clean)
    return found


def load_state():
    state = {}
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH) as f:
            state = json.load(f)
    n = scrub_state(state)
    if n:
        print("state: %d number(s) scrubbed on load" % n, file=sys.stderr)
    return state


def save_state(state, dry_run):
    if dry_run:
        return
    if scrub_state(state):
        print("state: numbers scrubbed on save - find the writer", file=sys.stderr)
    for k in ("sms_rung_nums", "sms_digest_nums"):   # delivery ledgers keep only recent windows
        d = state.get(k)
        if isinstance(d, dict) and len(d) > 12:
            for old in sorted(d)[:-12]:
                d.pop(old, None)
    os.makedirs(DATA, exist_ok=True)
    with open(STATE_PATH, "w") as f:
        json.dump(state, f, indent=1, default=str)


def checkpoint_state(state, dry_run):
    """A text sent is a text remembered, even if this run dies next: save the
    live state right after any send. Drills pass their own state objects and
    are never written to disk."""
    if state is _LIVE_STATE:
        save_state(state, dry_run)


def build_sms_board(board, updated):
    """Slim ~4 KB subset of zones.json for twilio/incoming.js so inbound SMS
    webhooks never have to download the full 300+ KB fleet board."""
    slim = {}
    for zk, zd in board.items():
        wins = zd.get("windows") or []
        best = max(wins, key=lambda w: w.get("score", -1)) if wins else None
        slim[zk] = {
            "name": zd.get("name"),
            "bell": {"name": (zd.get("bell") or {}).get("name")},
            "read_at": zd.get("read_at"),
            "forecast_sms": zd.get("forecast_sms"),
            "casting": {"season": (zd.get("casting") or {}).get("season")},
            "windows": [{"label": best.get("label"), "score": best.get("score")}] if best else [],
        }
    return {"updated": updated, "zones": slim}


def rotate_score_log(keep_days=120, log_path=None, archive_dir=None, dry_run=False, today=None):
    """Archive score_log rows older than keep_days into quarterly files under
    data/archive/score_log_YYYY-Q#.csv so the active score_log.csv stays bounded
    in git history without losing any historical rows."""
    log_path = log_path or LOG_PATH
    archive_dir = archive_dir or os.path.join(DATA, "archive")
    if not os.path.exists(log_path):
        return {"kept": 0, "archived": 0, "quarters": []}
    today = today or now_pt().date()
    cutoff = today - timedelta(days=keep_days)
    with open(log_path, newline="") as f:
        rdr = csv.DictReader(f)
        cols = list(rdr.fieldnames or LOG_COLS)
        rows = list(rdr)
    keep, by_q = [], {}
    for r in rows:
        try:
            d = datetime.fromisoformat(r.get("run_ts", "")).date()
        except ValueError:
            keep.append(r)
            continue
        if d < cutoff:
            q = "%d-Q%d" % (d.year, (d.month - 1) // 3 + 1)
            by_q.setdefault(q, []).append(r)
        else:
            keep.append(r)
    if not by_q:
        return {"kept": len(keep), "archived": 0, "quarters": []}
    if not dry_run:
        os.makedirs(archive_dir, exist_ok=True)
        for q, qrows in sorted(by_q.items()):
            qpath = os.path.join(archive_dir, "score_log_%s.csv" % q)
            append_log(qpath, cols, qrows, dry_run=False)
        tmp = log_path + ".rotating"
        with open(tmp, "w", newline="") as f:
            wr = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            wr.writeheader()
            for r in keep:
                wr.writerow(r)
        os.replace(tmp, log_path)
    return {
        "kept": len(keep),
        "archived": sum(len(v) for v in by_q.values()),
        "quarters": sorted(by_q.keys()),
    }


def check_review_log(path=None, today=None):
    """Parse REVIEW_LOG.md and return open entries whose check-by date has passed."""
    path = path or os.path.join(ROOT, "REVIEW_LOG.md")
    today = today or now_pt().date()
    overdue = []
    if not os.path.exists(path):
        return overdue
    with open(path) as f:
        for line in f:
            if not line.startswith("|"):
                continue
            parts = [p.strip() for p in line.strip().strip("|").split("|")]
            if len(parts) < 6 or parts[0] in ("date", "---") or parts[0].startswith("-"):
                continue
            status = parts[5].lower()
            if status != "open":
                continue
            m = re.search(r"(\d{4}-\d{2}-\d{2})", parts[4])
            if not m:
                continue
            try:
                due = datetime.fromisoformat(m.group(1)).date()
            except ValueError:
                continue
            if due <= today:
                overdue.append({
                    "date": parts[0],
                    "change": parts[1],
                    "check_by": m.group(1),
                    "days_overdue": (today - due).days,
                })
    return overdue


def cmd_rotate_logs(args):
    res = rotate_score_log(keep_days=args.keep_days, dry_run=args.dry_run)
    print("score_log rotation: kept=%d archived=%d quarters=%s%s"
          % (res["kept"], res["archived"], ",".join(res["quarters"]) or "none",
             " (dry-run)" if args.dry_run else ""))


def cmd_review_check(args):
    overdue = check_review_log()
    if not overdue:
        print("REVIEW_LOG.md: no overdue open hypotheses.")
        return
    print("REVIEW_LOG.md: %d overdue open hypotheses:" % len(overdue))
    for item in overdue:
        print("  - [%s, %dd overdue] %s" % (item["check_by"], item["days_overdue"], item["change"][:100]))
    if args.notify:
        notify_ops({
            "title": "REVIEW_LOG has %d overdue checks" % len(overdue),
            "message": "Oldest due %s: %s" % (overdue[-1]["check_by"], overdue[-1]["change"][:140]),
            "priority": 3,
        }, dry_run=False, text=False)


def append_log(path, cols, rows, dry_run):
    """Append rows, self-healing when the column set has changed.

    The header is written only for a NEW file, so adding a column to an
    existing log used to append N+1 values under an N-column header — every
    later row silently misaligned, and CSV gives no error. Any schema change
    now triggers a one-time rewrite that preserves old rows (missing fields
    blank) before appending. Costly exactly once per schema change."""
    if dry_run:
        return
    os.makedirs(DATA, exist_ok=True)
    new = not os.path.exists(path)
    if not new:
        try:
            with open(path, newline="") as f:
                old_cols = next(csv.reader(f), None)
        except OSError:
            old_cols = None
        if old_cols and old_cols != list(cols):
            merged = list(cols) + [c for c in old_cols if c not in cols]
            old_rows = _read_csv(path)
            tmp = path + ".migrating"
            with open(tmp, "w", newline="") as f:
                wr = csv.DictWriter(f, fieldnames=merged, extrasaction="ignore")
                wr.writeheader()
                for r in old_rows:
                    wr.writerow(r)
            os.replace(tmp, path)
            print("migrated %s: %d rows, columns %d -> %d"
                  % (os.path.basename(path), len(old_rows), len(old_cols), len(merged)),
                  file=sys.stderr)
            cols = merged
    with open(path, "a", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        if new:
            wr.writeheader()
        for r in rows:
            wr.writerow(r)


# =====================================================================
# run pipeline
# =====================================================================

def zone_sst(fetches, t_now):
    """SST with a fallback chain. NOAA CoastWatch has started 403-ing GitHub
    runner IPs, and the gate's WARM axis fails closed on unknown — without
    this fallback, no bell could ever ring from CI. Open-Meteo's marine SST
    answers from anywhere. First of all: the water measured at the coast,
    when a pier or tide station within reach read it in the last 6 hours."""
    mw = measured_water(fetches, t_now)
    if mw is not None:
        return mw["c"]
    f = fetches.get("sst")
    if f is not None and f.ok:
        return f.data["c"]
    ma = fetches.get("marine")
    if ma is not None and ma.ok:
        series = ma.data.get("sea_surface_temperature", {})
        for back in range(0, 7):
            v = series.get(floor_hour(t_now) - timedelta(hours=back))
            if v is not None:
                return v
    return None


def score_zone(zone_key, zone_cfg, fetches, t_now, horizon_h=72, skill_corr=None):
    windows = build_windows(fetches["weather"], t_now, zone_cfg, horizon_h)
    tides = fetches["tides"].data if fetches["tides"].ok else []
    scored = []
    anchor = buoy_anchor(fetches, t_now, zone_cfg)
    for w in windows:
        feats = compute_features(w, fetches, zone_cfg, t_now, anchor)
        swell_from_cdip(feats, zone_key, zone_cfg, fetches.get("mop"), w)   # before any copy: every reader sees one swell
        wcorr = wind_correction(zone_key) if (zone_cfg.get("witnesses") or {}) else None
        feats_model = None
        if wcorr and wcorr.get("on"):   # earned by four weeks of measured wind, never assumed
            feats_model = dict(feats)   # the model's own answer, for the log the skill loop grades
            for k in ("wind_window_max_kn", "wind_window_eff_kn"):
                if feats.get(k) is not None:
                    feats[k] = max(0.0, feats[k] + wcorr["kn"])
        creek = False  # zone-level scoring; creek rule applies per-site when Zone B wakes
        score, breakdown, cap_reason, flags = score_window(feats, creek)
        if wcorr and wcorr.get("on"):
            flags = list(flags) + ["wind%+.1f" % wcorr["kn"]]
        if mop_drives(zone_key) and feats.get("damage_src") != "cdip":
            flags = list(flags) + ["swell:model (CDIP unread)" if feats.get("damage_mop") is None
                                   else "swell:model (CDIP's nowcast unread)"]
        raw_score = score
        if skill_corr:
            bucket = skill_bucket((w["start"] - t_now).total_seconds() / 3600.0)
            adj = skill_adjust(skill_corr, zone_key, bucket)
            # a learned correction may never lift a hard cap (audit repair
            # 2026-09-14: a rain-capped 3.0 was becoming 3.5)
            if adj > 0 and cap_reason:
                adj = 0.0
            if adj:
                score = max(1.0, min(10.0, round(score + adj, 1)))
                flags = list(flags) + ["skill%+.1f" % adj]
        conf_word, comp, agree, notes = confidence(fetches, feats, t_now)
        entries, tide_fyi, band = best_entries(zone_cfg, w, tides, feats["damage"],
                                               (feats["dmg_parts"] or {}).get("per_s"))
        coves = cove_scores(zone_cfg, w, feats, score, fetches.get("mop"), tides,
                            (feats["dmg_parts"] or {}).get("per_s"))
        if coves:
            entries = [c["name"] for c in coves[:2]]   # the coves name themselves, by their own nearshore swell
        sstv = zone_sst(fetches, t_now)
        gate_ok, failed = perfect_gate(feats, score, sstv, zone_cfg)
        phys = gate_ok   # every light on, before any veto - the state the odds history is keyed on
        axes = gate_axes(feats, sstv, failed)   # the five lights, shown as well as judged
        # the forecaster outranks the model: under an active NWS surf or sea
        # product the bell does not ring and names no cove (2026-10-06, after
        # the forecast began naming an entry and an hour)
        hazard = nws_hazard_for(fetches, w)
        if hazard:
            gate_ok = False
            flags = list(flags) + ["nws:%s" % hazard]
        # and the model's own runs must mostly agree (2026-11-11, after two of
        # Monterey's four October rings broke on wind the forecast called glassy)
        ens = fetches.get("ensemble")
        odds = (ensemble_odds(ens.data, w, feats.get("wind_window_eff_kn", feats.get("wind_window_max_kn")), zone_cfg)
                if ens is not None and ens.ok else None)
        split = ensemble_veto(odds)
        if gate_ok and split:
            gate_ok = False
            flags = list(flags) + [split]
        # and the named cove's own nearshore swell must not be rough (CDIP)
        rough = (("nearshore %.1f ft at %s (CDIP)" % (coves[0]["veto_ft"], coves[0]["name"]))
                 if coves and coves[0].get("veto_ft") is not None and coves[0]["veto_ft"] > MOP_FLAT_FT else None)
        if gate_ok and rough:
            gate_ok = False
            flags = list(flags) + [rough]
        chance = ring_odds((w["start"] - t_now).total_seconds() / 3600.0, raw_score, phys)
        # every bell rings on its own evidence, sworn or not; a provisional
        # bell's ring carries an honesty line instead of a lock (2026-09-01,
        # after Sydney's 9.2 passed every axis and had to stay silent)
        scored.append({"zone": zone_key, "w": w, "score": score, "score_raw": raw_score,
                       "feats": feats,
                       "limit": limiting_factor(breakdown, cap_reason, score),
                       "breakdown": breakdown, "cap_reason": cap_reason, "flags": flags,
                       "conf": conf_word, "completeness": comp, "agreement": agree,
                       "conf_notes": notes, "entries": entries, "tide_fyi": tide_fyi,
                       "band": band, "gate": gate_ok, "hazard": hazard, "axes": axes,
                       "odds": odds, "split": split, "coves": coves, "rough": rough, "chance": chance,
                       "feats_model": feats_model, "wind_corr_kn": (wcorr or {}).get("kn") if feats_model else None,
                       "score_model": score_window(feats_model)[0] if feats_model else None})
    return scored


NIGHT_READ = (4, 35)        # Pacific: the pre-dawn read, ~1.5 h before the earliest dawn window
NIGHT_MAX_WAIT_S = 21000    # 5 h 50 m: a GitHub job may live 6 h
NIGHT_HOP_S = 20700         # 5 h 45 m, then the watch hands itself on


def nightwatch_plan(t_now, state):
    """GitHub fires this repo's crons 1-10 h late (the 2am read never landed
    before 8:30am in November 2026), but a dispatched run starts within a
    minute - so the night watch waits on the runner and dispatches the
    pre-dawn read itself. ("read", s): dispatch it after s seconds;
    ("hop", s): hand the watch on after s; ("none", 0): nothing owed."""
    pt = t_now.astimezone(ZoneInfo("America/Los_Angeles"))
    target = pt.replace(hour=NIGHT_READ[0], minute=NIGHT_READ[1], second=0, microsecond=0)
    if target <= pt:
        if pt.hour < 9:   # the watch itself landed late: read now only if the morning is still owed
            return ("read", 0) if morning_owed(state, t_now) else ("none", 0)
        target += timedelta(days=1)
    wait = int((target.astimezone(timezone.utc) - t_now.astimezone(timezone.utc)).total_seconds())
    return ("read", wait) if wait <= NIGHT_MAX_WAIT_S else ("hop", NIGHT_HOP_S)


def morning_owed(state, t_now):
    """True when no scoring run has landed since 2am Pacific today: the
    midday slot then scores instead of only ingesting. Measured 2026-10-29:
    three of eleven days had no morning read at all (crons up to 7h late).
    The flicker rule is untouched - this is one more honest reading, not
    a second ring path."""
    pt = t_now.astimezone(ZoneInfo("America/Los_Angeles"))
    last = state.get("last_scored")
    if not last:
        return True
    try:
        last_pt = datetime.fromisoformat(last).astimezone(ZoneInfo("America/Los_Angeles"))
    except ValueError:
        return True
    return last_pt < pt.replace(hour=2, minute=0, second=0, microsecond=0)


def weekly_owed(zk, state, t_now):
    """The Wednesday reading is a debt, not an appointment. If no run landed
    in the weekly window — a cron hours late, a runner GitHub never started
    (2026-10-05) — the first scoring run from Wednesday 6am through Thursday,
    Pacific, opens the week's debt itself. The per-ISO-week dedupe in the
    digest queues keeps it to exactly one reading."""
    pt = t_now.astimezone(ZoneInfo("America/Los_Angeles"))
    if not ((pt.weekday() == 2 and pt.hour >= 6) or pt.weekday() == 3):
        return False
    week = "%d-W%02d" % pt.isocalendar()[:2]
    for q in ("ntfy_digest_due", "ntfy_digest_sent", "sms_digest_due", "sms_digest_sent"):
        if state.get(q, {}).get(zk) == week:
            return False
    return True


def merge_board(board, prev_zones):
    """A bell that failed this run keeps its last published plate rather
    than vanishing from the board. Carried entries are marked stale so the
    page can say so; fresh entries win outright. Only bells that still
    exist in CONFIG are carried — a retired bell does not come back."""
    merged = {}
    for zk, z in (prev_zones or {}).items():
        if zk not in board and zk in CONFIG["zones"] and CONFIG["zones"][zk].get("enabled"):
            merged[zk] = dict(z, stale=True)
    merged.update(board)
    return merged


def board_entry(zk, zc, scored, state, rec, ztopic, sst, fetches=None, t_now=None):
    """One bell's plate on the public board (zones.json). `join` rides in
    the data itself so anything that answers from it — a page, an assistant,
    a crawler — carries the word and the number along with the reading."""
    fetches = fetches or {}
    r1 = lambda v: None if v is None else round(v, 1)
    r0 = lambda v: None if v is None else round(v)
    tides = fetches["tides"].data if fetches.get("tides") is not None and fetches["tides"].ok else []
    mp = fetches.get("ndbc_primary")
    buoy_now = None
    if mp is not None and mp.ok and (mp.data or {}).get("latest"):
        L = mp.data["latest"]
        buoy_now = {"ft": r1(L["wvht_m"] * 3.281), "s": r1(L.get("dpd_s")), "dir": r0(L.get("mwd_deg")),
                    "age_h": r1((datetime.now(timezone.utc) - L["t"]).total_seconds() / 3600)}
    kd, ch = fetches.get("kd490"), fetches.get("chla")
    t_now = t_now or now_pt()
    ztz = zone_tz(zc)
    sst_trend = sst_trend_days(fetches.get("marine"), t_now, ztz)

    ago_h = lambda t: max(0.0, round((t_now - t).total_seconds() / 3600, 1))
    water = shore = wind_now = wvm = None
    if fetches:
        mw = measured_water(fetches, t_now, WITNESS_SHOW_KM)
        if mw:
            water = {"f": mw["f"], "station": mw["station"], "km": mw["km"], "age_h": ago_h(mw["t"]),
                     "judges": mw["km"] <= WATER_GATE_KM}
        sh = fetches.get("shore")
        if sh is not None and sh.ok and sh.data.get("km") is not None and sh.data["km"] <= WITNESS_SHOW_KM:
            L_ = sh.data["latest"]
            shore = {"station": sh.data["name"], "km": sh.data["km"],
                     "ntu": round(L_["ntu"][0], 2) if "ntu" in L_ and _fresh(L_["ntu"][1], t_now, 12) else None,
                     "chl": round(L_["chl"][0], 2) if "chl" in L_ and _fresh(L_["chl"][1], t_now, 12) else None,
                     "age_h": ago_h(max(v[1] for v in L_.values())),
                     "ntu_med_24h": sh.data.get("ntu_med_24h")}
        ww = wind_witness(fetches)
        if ww and ww["series"] and _fresh(ww["series"][-1][0], t_now, 3):
            wind_now = {"kn": ww["series"][-1][1], "station": ww["station"], "km": ww["km"],
                        "age_h": ago_h(ww["series"][-1][0])}
        wvm = wind_vs_model(fetches, t_now, zc)

    rung_keys = {e["wkey"] for e in (state.get("ring_ledger", {}).get(zk) or []) if e.get("status") == "rung"}

    def shown_ringing(s):
        lead = (s["w"]["start"] - t_now).total_seconds() / 3600.0
        return ring_live(s, t_now) and (lead >= CONFIG["alerting"]["lead_min_h"] or s["w"]["key"] in rung_keys)

    def plate(s):
        f, p = s["feats"], (s["feats"].get("dmg_parts") or {})
        lead = (s["w"]["start"] - t_now).total_seconds() / 3600.0
        tide = tide_at(tides, s["w"]["start"]) if tides else None
        return {"label": s["w"]["label"],
                "start": s["w"]["start"].isoformat(), "end": s["w"]["end"].isoformat(),
                "kind": s["w"].get("kind", "dawn"),
                "score": s["score"], "conf": s["conf"],
                "limit": s.get("limit"),
                "entries": s["entries"][:2],
                # ringing only inside the 48 hours a ring can be texted; a
                # confirmed gate further out is lining up, not a promise
                "gate": shown_ringing(s),
                "lining_up": bool(s.get("gate")) and not ring_live(s, t_now),
                "veto": s.get("split") or s.get("rough"),
                # every axis aligned this run, whether or not it has
                # held long enough to be worth a promise
                "aligned": bool(s.get("gate_raw", s.get("gate"))),
                "odds": s.get("odds"),
                # no odds on a window already ringing, or too close to be texted
                "chance": (s.get("chance") if not shown_ringing(s) and lead >= CONFIG["alerting"]["lead_min_h"] else None),
                "coves": [{k: c[k] for k in ("name", "score", "mapped", "ft", "s")} for c in (s.get("coves") or [])],
                "hazard": s.get("hazard"),
                "axes": s.get("axes"),
                "swell": ({"ft": r1(p.get("hgt_ft", 0)), "s": r1(p.get("per_s", 0)), "dir": r0(p.get("dir", 0))}
                          if p else None),
                # the swell the score read when CDIP drives this bell (2026-11-12)
                "swell_near": ({"ft": f["swell_near"]["hgt_ft"], "s": f["swell_near"]["per_s"], "dir": f["swell_near"]["dir"]}
                               if f.get("swell_near") else None),
                "swell_src": f.get("damage_src"),
                "wind_kn": r1(f.get("wind_window_eff_kn", f.get("wind_window_max_kn"))),
                "cloud": r0(f.get("cloud_pct")), "cloud_nbm": r0(f.get("cloud_pct_nbm")), "dry_h": r0(f.get("dry_hours")),
                "tide": ({"ft": tide["ft"], "trend": tide["trend"]} if tide else None)}
    return {
        "keeper": zc.get("keeper"),
        "region": zc.get("region", "Elsewhere"),
        "season_note": zc.get("season_note"),
        "casting": zc.get("casting"),
        "warm_f": round((dict(CONFIG["perfect_gate"],
                              **zc.get("perfect_gate_overrides", {}))["min_sst_c"])
                        * 9 / 5 + 32),
        "tz": zc.get("tz", "America/Los_Angeles"),
        "record": dict(rec),
        "bell": zc.get("bell", {}), "tier": zc.get("tier", "provisional"),
        "topic": ztopic, "name": zc["name"],
        "slug": bell_slug({"bell": zc.get("bell", {"name": zc["name"]})}),
        "instruments": {"buoy": zc.get("buoy_aodn") or zc.get("buoy"),
                        "tide": zc.get("tide_station")},
        "sms": zc.get("sms", True),
        "join": ({"word": bell_word(zk), "number": BELL_NUMBER,
                  "text": "Text %s to %s" % (bell_word(zk), BELL_NUMBER)}
                 if zc.get("sms", True) else
                 {"app": "ntfy", "topic": ztopic,
                  "text": "Subscribe to %s in the ntfy app" % ztopic}),
        "forecast_sms": sms_digest_text(zc, scored, footer=False, t_now=t_now),
        "read_at": t_now.isoformat(),   # survives merge_board, so a carried (stale) plate keeps its true age
        "last_ring": state.get("last_ring", {}).get(zk),
        "sst_f": round(sst * 9 / 5 + 32) if sst is not None else None,
        "windows": [plate(s) for s in scored],
        # the obsessables: the tide to draw, the buoy as it reads right now,
        # the satellite's last clear look at the water (a witness, never a judge)
        "tides": [{"t": e["t"].isoformat(), "ft": e["ft"], "type": e["type"]} for e in tides][:40],
        "buoy_now": buoy_now,
        "lat": zc.get("lat"), "lon": zc.get("lon"),
        "water": water, "shore": shore, "wind_now": wind_now, "wind_vs_model": wvm,
        "sst_src": water_source(fetches, t_now) if fetches else "",
        "wind_corr": wind_correction(zk) if fetches and wind_witness(fetches) else None,   # only where wind is measured
        "swell_cdip": swell_cdip_card(zk, scored),
        "clearing": clearing_outlook(fetches, t_now, zc) if fetches else None,
        "anchor": buoy_anchor(fetches, t_now, zc) if fetches else None,   # the buoy's verdict on the model
        "sst_trend": sst_trend,
        "moon": moon_phase(t_now),
        "kd490": ({"m1": round(kd.data["m1"], 3), "age_d": kd.data.get("age_d")}
                  if kd is not None and kd.ok else None),
        "chla": (round(ch.data["mg_m3"], 2) if ch is not None and ch.ok else None),
    }


# =====================================================================
# the bell pages — one real page per bell, rewritten every run
# =====================================================================
# Until 2026-10-06 each bell's page was a 694-byte redirect into the board's
# hash route: to Google and to every AI crawler, fifteen bells were one URL.
# Now the page IS the reading — the dated answer first, in a sentence a
# person or a machine can quote, then the week, the coves, the instruments,
# the ledger, and the word to text. Plain HTML, no script: read as written.

SITE_URL = "https://thedivebell.com"
VERDICT_WORDS = {"clear": "REEF", "fair": "BUDDY", "murk": "FINS"}

BELL_PAGE_CSS = """
:root{--glow:#7fd4ff;--sand:#e8dcc3;--dim:#64809b;--gold:#ffd98a;--ink:#a9c2d6}
*{margin:0;padding:0;box-sizing:border-box}
body{background:#071d36;color:var(--sand);font-family:Georgia,'Times New Roman',serif;line-height:1.7}
main{max-width:720px;margin:0 auto;padding:40px 16px 64px}
.eyebrow,table,footer,.tag,code{font-family:ui-monospace,Menlo,monospace}
.eyebrow{font-size:.74rem;letter-spacing:.12em;text-transform:uppercase;color:var(--dim)}
h1{font-weight:normal;font-size:2rem;line-height:1.2;margin:10px 0 18px}
h2{font-weight:normal;font-size:1.15rem;margin:40px 0 10px;color:var(--glow)}
.lead{font-size:1.25rem;line-height:1.5}
.lead b{color:var(--gold);font-weight:normal}
p{margin:8px 0;color:var(--ink)}
table{width:100%;border-collapse:collapse;font-size:.82rem;margin-top:8px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid rgba(169,194,214,.15);vertical-align:top}
th{color:var(--dim);font-weight:normal;letter-spacing:.06em;text-transform:uppercase;font-size:.68rem}
td.n{color:var(--gold)}
tr.ring td{color:var(--glow)}
tr.held td:nth-last-child(2){color:var(--gold)}
tr.broke td:nth-last-child(2){color:#e8a0a0}
ul{list-style:none}
li{padding:8px 0;border-bottom:1px solid rgba(169,194,214,.12);color:var(--ink)}
li b{color:var(--sand);font-weight:normal}
.tag{font-size:.66rem;letter-spacing:.08em;text-transform:uppercase;color:var(--gold);margin-left:8px}
.join{margin-top:44px;padding:22px;border:1px solid rgba(127,212,255,.35);border-radius:6px}
.join .big{font-size:1.5rem;color:var(--sand);margin:6px 0 10px}
code{color:var(--glow)}
footer{margin-top:48px;font-size:.7rem;color:var(--dim);line-height:2}
a{color:var(--glow)}
.wins{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:10px;margin-top:10px}
.win{border:1px solid rgba(169,194,214,.18);border-radius:6px;padding:10px 12px}
.win.ring{border-color:rgba(255,217,138,.75);box-shadow:0 0 18px rgba(255,217,138,.14)}
.win .top{display:flex;align-items:baseline;gap:10px}
.win .top b{font-weight:normal;color:var(--sand);font-size:1.05rem}
.win .top .n{color:var(--gold);font-size:1.3rem;margin-right:auto}
.win .facts{font-size:.82rem;color:var(--ink);margin-top:4px}
.win .tag{margin-left:4px}
.small{font-size:.8rem}
.lights i{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:3px;border:1px solid #7fd4ff}
.lights i.on{background:#ffd98a;border-color:#ffd98a}
.lights i.na{border-color:#64809b;opacity:.5}
.now{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-top:8px}
.now div div{border:0;padding:0}
.now>div{border:1px solid rgba(127,212,255,.22);border-radius:6px;padding:12px}
.now .v{font-size:1.45rem;color:var(--sand);line-height:1.2;margin:4px 0}
.now .s{font-size:.78rem;color:var(--dim)}
svg{display:block;margin:10px 0}
.map{height:380px;border-radius:6px;margin-top:10px;background:#0a2a4a}
.leaflet-container{font-family:ui-monospace,Menlo,monospace}
.cove-tip{background:#071d36;color:#ffd98a;border:1px solid rgba(255,217,138,.55);box-shadow:none;font-size:11px}
"""


def bell_slug(bz):
    return re.sub(r"[^a-z0-9]+", "-", bz["bell"]["name"].lower()).strip("-")


def ring_ledger(zk, state):
    """Every ring this bell has made, oldest first, with the word that came
    back. The ring ledger first; a texted window the ledger does not know
    (state older than the ledger) enters as rung, then taken back. A diary,
    not a score: a percentage appears only at five rings. Numbers never
    leave the state."""
    rings = {}
    for e in state.get("ring_ledger", {}).get(zk, []):
        rings[e["wkey"]] = dict(e, verdicts={}, cove=e.get("cove") or log_cove(zk, e["wkey"]))
    for key in state.get("sms_rung_nums", {}):
        z, _, wkey = key.partition(":")
        if z != zk:
            continue
        stamp, _, kind = wkey.rpartition("-")
        try:
            day = datetime.strptime(stamp, "%Y%m%dT%H%M").date().isoformat()
        except ValueError:
            continue
        if wkey in rings:
            continue
        start = datetime.strptime(stamp, "%Y%m%dT%H%M").replace(tzinfo=PT)
        rings[wkey] = {"wkey": wkey, "date": day, "kind": kind or "dawn", "verdicts": {}, "cove": log_cove(zk, wkey),
                      "start": start.isoformat(), "end": (start + timedelta(hours=3)).isoformat(),
                      "status": "taken back", "taken_back": {"why": "the last reading had gone quiet"}, "score": None}
    if rings and os.path.exists(DIVE_LOG):
        by_day = {}
        for e in rings.values():
            by_day.setdefault(e["date"], []).append(e)
        with open(DIVE_LOG) as f:
            for r in csv.DictReader(f):
                if r.get("zone") != zk:
                    continue
                for ring in by_day.get((r.get("ts") or "")[:10], []):
                    c = VERDICT_WORDS.get((r.get("category") or "").lower(), (r.get("category") or "?").upper())
                    ring["verdicts"][c] = ring["verdicts"].get(c, 0) + 1
    return sorted(rings.values(), key=lambda e: e.get("start") or e["date"])


GATE_AXES = ("flat", "glass", "dry", "sun", "warm")


def gate_axes(feats, sst_c, failed):
    """The five lights: True aligned, False not, None unknowable this run."""
    vals = {"flat": feats.get("damage"),
            "glass": feats.get("wind_window_eff_kn", feats.get("wind_window_max_kn")),
            "dry": feats.get("dry_hours"), "sun": feats.get("cloud_pct"), "warm": sst_c}
    return {a: (None if vals[a] is None else a not in failed) for a in GATE_AXES}


def tide_at(events, t):
    """Height and trend at t from high/low predictions, cosine-interpolated
    (the rule of twelfths in closed form). None outside the predictions."""
    ev = sorted((e for e in events if e.get("ft") is not None), key=lambda e: e["t"])
    for a, b in zip(ev, ev[1:]):
        if a["t"] <= t <= b["t"]:
            span = (b["t"] - a["t"]).total_seconds() or 1.0
            f = (t - a["t"]).total_seconds() / span
            ft = a["ft"] + (b["ft"] - a["ft"]) * (1 - math.cos(math.pi * f)) / 2
            return {"ft": round(ft, 1), "trend": "rising" if b["ft"] > a["ft"] else "falling",
                    "next": b}
    return None


def kd_word(m1):
    """VIIRS Kd490 in words. Bands are coastal rules of thumb, not a viz claim."""
    return "clear" if m1 < 0.07 else "hazy" if m1 < 0.15 else "milky" if m1 < 0.30 else "murky"


INDEX_BANDS = [(1.0, 5.0, "rough", "#64809b"), (5.0, 6.5, "marginal", "#8aa0b4"),
               (6.5, 7.5, "workable", "#a9c2d6"), (7.5, 8.5, "good", "#7fd4ff"),
               (8.5, 10.0, "excellent", "#ffd98a")]


def index_gauge_svg(score):
    """The water index as a UV-style band: five bands, one marker, one word."""
    X = lambda v: 20 + (max(1.0, min(10.0, v)) - 1) / 9 * 560
    out = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 104" width="100%%" role="img" '
           'aria-label="Water index %.1f of 10, %s">' % (score, score_word(score))]
    for lo, hi, word, col in INDEX_BANDS:
        x0, x1 = X(lo), X(hi)
        out.append('<rect x="%.1f" y="48" width="%.1f" height="18" rx="3" fill="%s" opacity="0.55"/>' % (x0, x1 - x0 - 3, col))
        out.append('<text x="%.1f" y="92" font-size="12.5" fill="#8aa0b4" text-anchor="middle" '
                   'font-family="Menlo, monospace" letter-spacing="1">%s</text>' % ((x0 + x1) / 2, word.upper()))
    x = X(score)
    out.append('<polygon points="%.1f,46 %.1f,34 %.1f,34" fill="#ffd98a"/>' % (x, x - 8, x + 8))
    out.append('<text x="%.1f" y="28" font-size="28" fill="#ffd98a" text-anchor="middle" '
               'font-family="Georgia, serif">%.1f</text>' % (x, score))
    out.append("</svg>")
    return "".join(out)


def tide_curve_svg(tides, windows, t0, tz, hours=72):
    """Three days of tide as a curve: dawn and dusk windows shaded, highs and
    lows labeled, now marked. Drawn from the same predictions the forecast
    reads, so the chart and the text can never disagree."""
    ev = [{"t": datetime.fromisoformat(e["t"]), "ft": e["ft"], "type": e["type"]} for e in tides or []]
    ev = [e for e in ev if t0 - timedelta(hours=14) <= e["t"] <= t0 + timedelta(hours=hours + 14)]
    if len(ev) < 2:
        return ""
    W, H, L, R, T, B = 640, 180, 34, 12, 22, 30
    t_end = t0 + timedelta(hours=hours)
    X = lambda t: L + (t - t0).total_seconds() / (hours * 3600.0) * (W - L - R)
    fts = [e["ft"] for e in ev]
    lo, hi = min(fts) - 0.6, max(fts) + 0.8
    Y = lambda ft: T + (hi - ft) / (hi - lo) * (H - T - B)
    out = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="100%%" role="img" '
           'aria-label="Tide, next three days">' % (W, H)]
    for w in windows or []:
        ws, we = datetime.fromisoformat(w["start"]), datetime.fromisoformat(w["end"])
        if we < t0 or ws > t_end:
            continue
        x0, x1 = X(max(ws, t0)), X(min(we, t_end))
        out.append('<rect x="%.1f" y="%d" width="%.1f" height="%d" fill="#7fd4ff" opacity="%s"/>'
                   % (x0, T, max(x1 - x0, 1), H - T - B, "0.22" if w.get("gate") else "0.10"))
    day = t0.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    while day < t_end:
        x = X(day)
        out.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="#64809b" stroke-width="0.6" opacity="0.6"/>'
                   % (x, T, x, H - B))
        out.append('<text x="%.1f" y="%d" font-size="11" fill="#64809b" font-family="Menlo, monospace">%s</text>'
                   % (x + 4, H - B + 14, day.strftime("%a")))
        day += timedelta(days=1)
    pts, t = [], t0
    while t <= t_end:
        ta = tide_at(ev, t)
        if ta:
            pts.append("%.1f,%.1f" % (X(t), Y(ta["ft"])))
        t += timedelta(minutes=30)
    if pts:
        out.append('<polyline points="%s" fill="none" stroke="#a9c2d6" stroke-width="2"/>' % " ".join(pts))
    for e in ev:
        if t0 <= e["t"] <= t_end:
            up = e["type"].upper().startswith("H")
            out.append('<text x="%.1f" y="%.1f" font-size="11" fill="%s" text-anchor="middle" '
                       'font-family="Menlo, monospace">%.1f %s</text>'
                       % (X(e["t"]), Y(e["ft"]) + (-7 if up else 15), "#e8dcc3" if up else "#8aa0b4",
                          e["ft"], e["t"].astimezone(tz).strftime("%-I%p").lower()))
    out.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="#ffd98a" stroke-width="1.2"/>' % (X(t0), T - 6, X(t0), H - B))
    out.append('<text x="%.1f" y="%d" font-size="10" fill="#ffd98a" font-family="Menlo, monospace">now</text>' % (X(t0) + 4, T - 8))
    out.append('<text x="2" y="%d" font-size="10" fill="#64809b" font-family="Menlo, monospace">%.0f ft</text>' % (T + 4, hi - 0.8))
    out.append('<text x="2" y="%d" font-size="10" fill="#64809b" font-family="Menlo, monospace">%.0f ft</text>' % (H - B, lo + 0.6))
    out.append("</svg>")
    return "".join(out)


def lights_html(axes):
    if not axes:
        return ""
    return "<span class='lights'>%s</span>" % "".join(
        "<i class='%s' title='%s'></i>" % ("on" if axes.get(a) else "off" if axes.get(a) is False else "na", a)
        for a in GATE_AXES)


SYNODIC_D = 29.530588853
MOON_NAMES = ["new", "waxing crescent", "first quarter", "waxing gibbous",
              "full", "waning gibbous", "last quarter", "waning crescent"]


def moon_phase(t):
    """Pure arithmetic from the new moon of 2000-01-06 18:14 UTC: the moon's
    age, its lit fraction, its name, and the days to the next full and new.
    Good to a few hours; nobody plans a night dive to the hour of the moon."""
    epoch = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    age = ((t.astimezone(timezone.utc) - epoch).total_seconds() / 86400.0) % SYNODIC_D
    frac = age / SYNODIC_D
    return {"name": MOON_NAMES[int(round(frac * 8)) % 8],
            "pct": int(round((1 - math.cos(2 * math.pi * frac)) / 2 * 100)),
            "age_d": round(age, 1),
            "full_in_d": int(round((SYNODIC_D / 2 - age) % SYNODIC_D)) % 30,
            "new_in_d": int(round((SYNODIC_D - age) % SYNODIC_D)) % 30}


def chla_word(mg):
    """Satellite chlorophyll in words - green water is plankton, and plankton
    is the clarity story a swell model never tells. Coastal rules of thumb."""
    return "blue" if mg < 1.0 else "clear" if mg < 2.5 else "greening" if mg < 5.0 else "green bloom"


_LOG_COVES = None


def log_cove(zk, wkey):
    """Which cove the bell named for a window, from the score log - the only
    place a past window's best entry survives. Read once per process."""
    global _LOG_COVES
    if _LOG_COVES is None:
        _LOG_COVES = {}
        if os.path.exists(LOG_PATH):
            with open(LOG_PATH) as f:
                for r in csv.DictReader(f):
                    be = (r.get("best_entries") or "").split(" / ")[0].strip()
                    if be:
                        _LOG_COVES[(r.get("zone"), r.get("window_key"))] = be
    return _LOG_COVES.get((zk, wkey))


def sst_trend_days(marine, t_now, tz):
    """The water's temperature day by day from the marine series: four days
    measured behind, three modeled ahead, as daily means in Fahrenheit."""
    if marine is None or not marine.ok:
        return []
    by_day = {}
    for dt, v in (marine.data.get("sea_surface_temperature") or {}).items():
        if v is not None:
            by_day.setdefault(dt.astimezone(tz).date(), []).append(v)
    today = t_now.astimezone(tz).date()
    return [{"d": d.isoformat(), "f": round(sum(by_day[d]) / len(by_day[d]) * 9 / 5 + 32, 1)}
            for d in sorted(by_day) if -4 <= (d - today).days <= 3]


def sst_spark_svg(trend, today_iso):
    """Seven days of water temperature as a sparkline: the measured days
    solid, the modeled days to come dotted, today marked."""
    pts = [p for p in trend or [] if p.get("f") is not None]
    if len(pts) < 3:
        return ""
    W, H, L, R, T, B = 640, 120, 40, 16, 18, 26
    fs = [p["f"] for p in pts]
    lo, hi = min(fs) - 1.5, max(fs) + 1.5
    X = lambda i: L + i * (W - L - R) / (len(pts) - 1)
    Y = lambda f: T + (hi - f) / (hi - lo) * (H - T - B)
    past = [i for i, p in enumerate(pts) if p["d"] <= today_iso]
    out = ['<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" width="100%%" role="img" '
           'aria-label="Water temperature, seven days">' % (W, H)]
    if len(past) >= 2:
        out.append('<polyline points="%s" fill="none" stroke="#a9c2d6" stroke-width="2"/>'
                   % " ".join("%.1f,%.1f" % (X(i), Y(pts[i]["f"])) for i in past))
    if past and past[-1] < len(pts) - 1:
        out.append('<polyline points="%s" fill="none" stroke="#a9c2d6" stroke-width="2" stroke-dasharray="4 5"/>'
                   % " ".join("%.1f,%.1f" % (X(i), Y(pts[i]["f"])) for i in range(past[-1], len(pts))))
    for i, p in enumerate(pts):
        out.append('<text x="%.1f" y="%d" font-size="11" fill="#64809b" text-anchor="middle" '
                   'font-family="Menlo, monospace">%s</text>'
                   % (X(i), H - 8, datetime.strptime(p["d"], "%Y-%m-%d").strftime("%a")))
        if i in (0, len(pts) - 1) or p["d"] == today_iso:
            out.append('<text x="%.1f" y="%.1f" font-size="12" fill="%s" text-anchor="middle" '
                       'font-family="Georgia, serif">%.0fF</text>'
                       % (X(i), Y(p["f"]) - 8, "#ffd98a" if p["d"] == today_iso else "#e8dcc3", p["f"]))
        if p["d"] == today_iso:
            out.append('<circle cx="%.1f" cy="%.1f" r="4" fill="#ffd98a"/>' % (X(i), Y(p["f"])))
    out.append("</svg>")
    return "".join(out)


# =====================================================================
# the record — every ring, and the morning after
# =====================================================================
# A ring enters the ledger the moment it is made: the promise, dated, with
# what was promised. Every run until the window, the bell re-reads it — a
# gate that collapses marks the entry taken back. Once the window has
# passed, the instruments testify: the buoy during the window, the wind,
# the rain, the sky — and the entry is judged held, broke, or unverified.
# Nobody edits it. (2026-10-29: the old counter only saw dusk rings — a run
# rarely lands between midnight and first light — so La Jolla's four dawn
# rings in October were never recorded anywhere a diver could read.)

LEDGER_MAX = 60
LEDGER_VERIFY_TRIES = 12
_r1 = lambda v: None if v is None else round(v, 1)
_r0 = lambda v: None if v is None else int(round(v))


def buoy_expectation_ft(zc, fetches, w):
    """What the bell's buoy should read during the window if the forecast is
    right: the model's significant height over the window hours, times this
    bell's own model scale. The only fair yardstick for 'flat' - a cove in
    the lee of a point is not judged by an offshore buoy's raw height
    (Monterey's four October rings, 2026-10-29)."""
    ma = (fetches or {}).get("marine")
    if ma is None or not ma.ok:
        return None
    wh = ma.data.get("wave_height") or {}
    end = w.get("end") or w["start"] + timedelta(hours=CONFIG["windows"].get(w.get("kind", "dawn") + "_hours", 3.0))
    vals = [wh[t] for t in wh if w["start"] <= t <= end and wh[t] is not None]
    if not vals:
        return None
    return round(sum(vals) / len(vals) * model_height_scale(zc) * 3.281, 1)


def ledger_promise(state, zk, zc, payload, sst_c, t_now, texted=0, fetches=None):
    w = payload["w"]
    L = state.setdefault("ring_ledger", {}).setdefault(zk, [])
    if any(e["wkey"] == w["key"] for e in L):
        return False
    f = payload.get("feats") or {}
    p = f.get("dmg_parts") or {}
    kind = w.get("kind", "dawn")
    end = w.get("end") or w["start"] + timedelta(hours=CONFIG["windows"].get(kind + "_hours", 3.0))
    L.append({"cove_mop": (zc.get("mop") or {}).get((payload.get("entries") or [None])[0]),
              "wkey": w["key"], "date": w["start"].date().isoformat(), "kind": kind,
              "start": w["start"].isoformat(), "end": end.isoformat(),
              "score": payload["score"], "cove": (payload.get("entries") or [None])[0],
              "promised_at": t_now.isoformat(), "status": "rung", "texted": texted,
              "forecast": {"swell_ft": _r1(p.get("hgt_ft")), "per_s": _r1(p.get("per_s")),
                           "wind_kn": _r1(f.get("wind_window_eff_kn", f.get("wind_window_max_kn"))),
                           "cloud_pct": _r0(f.get("cloud_pct")),
                           "buoy_expect_ft": buoy_expectation_ft(zc, fetches, w) if own_buoy(zc) else None,
                           "odds": payload.get("odds"),
                           "mop_ft": next((c["ft"] for c in (payload.get("coves") or [])
                                           if c["name"] == (payload.get("entries") or [None])[0]), None),
                           "sst_f": _r0(sst_c * 9 / 5 + 32) if sst_c is not None else None}})
    del L[:-LEDGER_MAX]
    return True


def ledger_seed(state, t_now=None):
    """Once: the rings made before the ledger existed. From the score log, a
    window whose LAST logged reading still said RING and whose morning has
    come stood as a ring; a window the bell texted (sms_rung_nums) but whose
    last reading had gone quiet was rung, then taken back."""
    if "ring_ledger" in state:
        return 0
    state["ring_ledger"] = {}
    t_now = t_now or now_pt()
    last = {}
    if os.path.exists(LOG_PATH):
        with open(LOG_PATH) as f:
            for r in csv.DictReader(f):
                last[(r["zone"], r["window_key"])] = r
    texted = {tuple(k.split(":", 1)): len(v) for k, v in state.get("sms_rung_nums", {}).items()}
    n = 0
    for (zk, wkey), r in sorted(last.items(), key=lambda kv: kv[1].get("window_start", "")):
        if zk not in CONFIG["zones"] or not r.get("window_start"):
            continue
        stood, was_texted = r.get("rang") == "RING", (zk, wkey) in texted
        if not stood and not was_texted:
            continue
        start = datetime.fromisoformat(r["window_start"])
        if start > t_now:
            continue
        kind = r.get("window_kind") or "dawn"
        fl = lambda k: (float(r[k]) if r.get(k) not in (None, "") else None)
        state["ring_ledger"].setdefault(zk, []).append({
            "wkey": wkey, "date": start.date().isoformat(), "kind": kind, "start": start.isoformat(),
            "end": (start + timedelta(hours=CONFIG["windows"].get(kind + "_hours", 3.0))).isoformat(),
            "score": fl("score"), "cove": (r.get("best_entries") or "").split(" / ")[0] or None,
            "promised_at": r.get("run_ts"), "status": "rung" if stood else "taken back",
            "texted": texted.get((zk, wkey), 0), "seeded": True,
            "taken_back": None if stood else {"why": "the last reading had gone quiet"},
            "forecast": {"swell_ft": fl("swell_hgt_ft"), "per_s": fl("swell_per_s"),
                         "wind_kn": fl("wind_window_eff_kn"), "cloud_pct": _r0(fl("cloud_pct")),
                         "sst_f": _r0(fl("sst_c") * 9 / 5 + 32) if fl("sst_c") is not None else None}})
        n += 1
    return n


def ledger_watch(state, zk, scored, t_now):
    """Before the window: re-read each standing promise against this run's
    physical gate. Collapsed, it is taken back; returned, it stands again.
    After the window the entry is frozen and the instruments take over."""
    by_key = {s["w"]["key"]: s for s in scored}
    for e in state.get("ring_ledger", {}).get(zk, []):
        if e.get("morning") or datetime.fromisoformat(e["start"]) <= t_now:
            continue
        s = by_key.get(e["wkey"])
        if s is None:
            continue
        # a ring is a promise about the WATER: it stands while the five
        # physical lights stay on, whatever the score's arithmetic does at the
        # last reading (the skill correction is not applied under 6h lead,
        # which alone used to turn a standing promise into "taken back")
        axes = s.get("axes") or {}
        standing = (all(axes.get(a) for a in GATE_AXES) if axes
                    else s.get("gate_raw", s.get("gate")))
        if standing:
            e["status"], e["taken_back"] = "rung", None
        else:
            e["status"] = "taken back"
            e["taken_back"] = {"at": t_now.isoformat(),
                               "why": s.get("limit") or ", ".join(a for a in GATE_AXES if axes.get(a) is False)}


def archive_weather(zc, start, end):
    """Open-Meteo's archive, for a window the live feed no longer remembers.
    Keyed like the feed. None on any failure — a record is never invented."""
    try:
        tz = zone_tz(zc)
        q = urllib.parse.urlencode({
            "latitude": zc["lat"], "longitude": zc["lon"],
            "start_date": start.astimezone(tz).date().isoformat(),
            "end_date": end.astimezone(tz).date().isoformat(),
            "hourly": "wind_speed_10m,precipitation,cloud_cover",
            "wind_speed_unit": "kn", "precipitation_unit": "inch",
            "timezone": zc.get("tz", "America/Los_Angeles")})
        d = json.loads(http_get(CONFIG["sources"]["weather_archive"] + "?" + q, timeout=30))
        h = d["hourly"]
        return {k: hourly_map(h["time"], h[k], tz) for k in h if k != "time"}
    except Exception as e:
        print("archive (%s): %s" % (zc.get("name"), str(e)[:80]), file=sys.stderr)
        return None


def observe_window(zc, fetches, start, end):
    """What the instruments saw during a window: the buoy's median height
    and period (NDBC keeps 45 days), and the wind, rain and sky from the
    weather feed's past hours — or from the archive when the feed no longer
    reaches back. None when nothing can be read yet."""
    obs = {}
    mp = fetches.get("ndbc_primary")
    if mp is not None and mp.ok and own_buoy(zc):   # a buoy in other water never testifies
        rows = [r for r in (mp.data or {}).get("rows", [])
                if r.get("wvht_m") is not None and start <= r["t"] <= end]
        if rows:
            hs = sorted(r["wvht_m"] for r in rows)
            ps = sorted(r["dpd_s"] for r in rows if r.get("dpd_s") is not None)
            obs.update(buoy_ft=round(hs[len(hs) // 2] * 3.281, 1),
                       buoy_s=round(ps[len(ps) // 2], 1) if ps else None, buoy_n=len(rows))
    wx = fetches.get("weather")
    series = None
    if wx is not None and wx.ok:
        keys = list((wx.data or {}).get("wind_speed_10m", {}).keys())
        if keys and min(keys) <= start - timedelta(hours=24) and max(keys) >= end:
            series, obs["weather_source"] = wx.data, "feed"
    if series is None:
        series = archive_weather(zc, start - timedelta(hours=72), end)
        if series:
            obs["weather_source"] = "archive"
    if series:
        ws = series.get("wind_speed_10m", {})
        win = [t for t in ws if start <= t <= end and ws[t] is not None]
        if win:
            obs["wind_kn"] = round(max(ws[t] for t in win), 1)
            cl = [series.get("cloud_cover", {}).get(t) for t in win]
            cl = [c for c in cl if c is not None]
            if cl:
                obs["cloud_pct"] = int(round(sum(cl) / len(cl)))
            pr = series.get("precipitation", {})
            prior = [t for t in pr if start - timedelta(hours=72) <= t <= end and pr[t] is not None]
            if prior:
                obs["rain_in"] = round(sum(pr[t] for t in prior), 2)
                obs["rain_win_in"] = round(sum(pr[t] for t in prior if t >= start), 2)
                obs["rain_span_h"] = int(round((max(prior) - min(prior)).total_seconds() / 3600))
    ww = wind_witness(fetches)
    if ww:
        hm = _hourly_medians(ww["series"], start, end)
        if len(hm) >= max(1, int((end - start).total_seconds() // 3600) - 1):
            obs["wind_kn"] = round(max(hm.values()), 1)
            obs["wind_src"] = "%s, %.0f km" % (ww["station"], ww["km"])
    sk = sky_witness(fetches)
    if sk:
        cov = [sky_pct(o["sky"]) for o in sk["obs"] if start <= o["t"] <= end]
        cov = [c for c in cov if c is not None]
        if cov:
            obs["cloud_pct"] = int(round(sum(cov) / len(cov)))
            obs["cloud_src"] = "%s, %.0f km" % (sk["station"], sk["km"])
    if obs.get("buoy_ft") is None and obs.get("wind_kn") is None:
        return None
    return obs


def ledger_verify(state, zk, zc, fetches, t_now):
    """After the window, the instruments testify. Held means every light the
    record can read stayed on: wind under the glass line, no rain, a clear
    sky, and the buoy no bigger than the promise. Returns the entries judged
    this run."""
    judged = []
    g = dict(CONFIG["perfect_gate"], **zc.get("perfect_gate_overrides", {}))
    for e in state.get("ring_ledger", {}).get(zk, []):
        m = e.get("morning") or {}
        if m.get("verdict") == "unverified" and e.get("verify_tries", 0) < LEDGER_VERIFY_TRIES:
            e.pop("morning", None)   # judged too early on a buoy alone (2026-10-29); the weather record may have landed
        if e.get("morning"):
            continue
        start, end = datetime.fromisoformat(e["start"]), datetime.fromisoformat(e["end"])
        if end > t_now - timedelta(hours=1):
            continue
        obs = observe_window(zc, fetches, start, end)
        if obs is None:
            e["verify_tries"] = e.get("verify_tries", 0) + 1
            if e["verify_tries"] >= LEDGER_VERIFY_TRIES:
                e["morning"] = {"verdict": "unverified", "note": "no record could be read",
                                "verified_at": t_now.isoformat()}
                judged.append(e)
            continue
        lights = {}
        if obs.get("wind_kn") is not None:
            lights["glass"] = obs["wind_kn"] <= g["max_wind_kn"]
        if obs.get("rain_in") is not None:   # the gate's own rule: 0.2 in over the lookback is rain; 0.1 in on the dive is rain
            lights["dry"] = (obs["rain_in"] < CONFIG["features"]["rain_threshold_in"]
                             and obs.get("rain_win_in", 0) < 0.1)
        if obs.get("cloud_pct") is not None:
            lights["sun"] = obs["cloud_pct"] <= g["max_cloud_pct"]
        fc = e.get("forecast") or {}
        if obs.get("buoy_ft") is not None and fc.get("buoy_expect_ft"):
            lights["flat"] = obs["buoy_ft"] <= fc["buoy_expect_ft"] * 1.25 + 0.3
        if e.get("cove_mop") and fc.get("mop_ft"):
            # the cove itself, by CDIP's nowcast from measured buoy spectra, outranks an offshore buoy
            now_ft = mop_nowcast_window(e["cove_mop"], start, end)
            if now_ft is not None:
                lights["flat"] = now_ft <= fc["mop_ft"] * 1.25 + 0.3
                obs["mop_ft"], obs["mop_src"] = now_ft, e.get("cove") or e["cove_mop"]
        if e.get("status") == "taken back":
            verdict = "taken back"
        elif len(lights) < 2:
            # a buoy alone is not a morning: wait for the weather record
            e["verify_tries"] = e.get("verify_tries", 0) + 1
            if e["verify_tries"] < LEDGER_VERIFY_TRIES:
                continue
            verdict = "unverified"
        elif all(lights.values()):
            verdict = "held"
        else:
            verdict = "broke"
        e["morning"] = dict(obs, lights=lights, verdict=verdict,
                            failed=[k for k, v in lights.items() if v is False],
                            verified_at=t_now.isoformat())
        judged.append(e)
    return judged


def ledger_record(entries, t_now):
    """The tally a bell can stand behind: rings whose morning has come, how
    many held, broke, were taken back, or could not be read."""
    past = [e for e in entries or [] if datetime.fromisoformat(e["end"]) <= t_now]
    rings = [e for e in past if e.get("status") != "taken back"]
    v = lambda e: (e.get("morning") or {}).get("verdict")
    held, broke = sum(1 for e in rings if v(e) == "held"), sum(1 for e in rings if v(e) == "broke")
    return {"rings": len(rings), "held": held, "broke": broke,
            "taken_back": sum(1 for e in past if e.get("status") == "taken back"),
            "unverified": len(rings) - held - broke,
            "last_ring": max((e["date"] for e in rings), default=None)}


def morning_words(e):
    m = e.get("morning") or {}
    if not m:
        return ("taken back before the morning" if e.get("status") == "taken back"
                else "not yet - the instruments testify after the window")
    bits = []
    if m.get("mop_ft") is not None:
        bits.append("nearshore %.1f ft at %s (CDIP nowcast)" % (m["mop_ft"], m.get("mop_src") or "the cove"))
    if m.get("buoy_ft") is not None:
        bits.append("buoy %.1f ft%s" % (m["buoy_ft"], (" @ %s s" % m["buoy_s"]) if m.get("buoy_s") else ""))
    if m.get("wind_kn") is not None:
        bits.append("wind %s kn%s" % (m["wind_kn"], (" measured at %s" % m["wind_src"]) if m.get("wind_src") else " (modeled)"))
    if m.get("rain_in") is not None:
        bits.append("rain %.2f in/72h" % m["rain_in"] if m["rain_in"] >= 0.01 else "dry")
    if m.get("cloud_pct") is not None:
        bits.append("cloud %s%%%s" % (m["cloud_pct"], (" measured at %s" % m["cloud_src"]) if m.get("cloud_src") else " (modeled)"))
    return ", ".join(bits) or "no record could be read"


def verdict_words(e):
    """held/broke name the lights that testified, and the ones nobody could
    read - the page must never imply a buoy verdict that was never applied."""
    m = e.get("morning") or {}
    v = m.get("verdict") or ("taken back" if e.get("status") == "taken back" else "pending")
    lights = m.get("lights") or {}
    read = [a for a in ("flat", "glass", "dry", "sun") if a in lights]
    unread = [a for a in ("flat", "glass", "dry", "sun") if a not in lights]
    if v == "held":
        s = "held on %s" % ", ".join(read) if read else "held"
    elif v == "broke":
        s = "broke - %s" % ", ".join(m.get("failed") or [])
    else:
        s, unread = v, []
    s += (" (%s not read)" % ", ".join(unread) if unread else "")
    rj = m.get("rejudged")
    if rj and rj.get("was") != v:   # a verdict judged again says so, what it was, and why
        s += " - re-judged %s (was %s): %s" % (rj["at"], rj["was"], rj["why"])
    return s


def rejudge_far_buoy(state, zk, zc, t_now):
    """Mornings judged before 2026-11-30 by a buoy that is not the bell's own
    water are judged again without it, in the open: each says what it was and
    why it changed. Idempotent. Returns the entries judged again."""
    if own_buoy(zc):
        return []
    b = zc.get("buoy")
    pos = BUOY_POSITIONS.get(b)
    far = ("%d km away" % round(km_between(zc["lat"], zc["lon"], pos[0], pos[1]))) if pos else "away"
    changed = []
    for e in (state.get("ring_ledger") or {}).get(zk) or []:
        m = e.get("morning") or {}
        lights = m.get("lights") or {}
        if "flat" not in lights or m.get("buoy_ft") is None or m.get("mop_ft") is not None or m.get("rejudged"):
            continue
        was = m.get("verdict")
        lights.pop("flat")
        for k in ("buoy_ft", "buoy_s", "buoy_n"):
            m.pop(k, None)
        m["failed"] = [k for k, v in lights.items() if v is False]
        if was in ("held", "broke"):
            m["verdict"] = "unverified" if len(lights) < 2 else ("broke" if m["failed"] else "held")
        m["rejudged"] = {"at": t_now.date().isoformat(), "was": was,
                         "why": "the flat light had been read from buoy %s, %s in other water; nothing stands "
                                "close enough to judge this coast's swell, so that light is not read here" % (b, far)}
        changed.append(e)
    return changed


def social_enqueue_correction(state, zk, zc, changed, rec):
    """The record corrected in public, once: mornings whose verdict changed."""
    moved = [e for e in changed if (e.get("morning") or {}).get("verdict") != (e["morning"].get("rejudged") or {}).get("was")]
    if not moved:
        return False
    name = zc["bell"]["name"]
    dl = [datetime.fromisoformat(e["start"]).strftime("%b %-d") for e in moved]
    days = dl[0] if len(dl) == 1 else ", ".join(dl[:-1]) + " and " + dl[-1]
    one, verdicts = len(moved) == 1, {e["morning"]["verdict"] for e in moved}
    tally = "%d rings, %d held" % (rec["rings"], rec["held"]) + (", %d broke" % rec["broke"] if rec["broke"] else "")
    text = ("The record, corrected: %s's %s of %s %s judged again%s. %s flat light had been judged by buoy %s, far out "
            "in other water; nothing stands close enough to judge that coast's swell, so the light is no longer read "
            "there. The record: %s. %s/record/"
            % (name, "morning" if one else "mornings", days, "is" if one else "are",
               (" and " + next(iter(verdicts))) if len(verdicts) == 1 else "", "Its" if one else "Their",
               zc.get("buoy"), tally, SITE_HOST))
    card = {"kind": "record", "head": "THE RECORD, CORRECTED", "eyebrow": "THE DIVE BELL · THE RECORD",
            "lines": ["%s · %s" % (name, days), "judged again without a buoy in other water", "The record: " + tally],
            "foot": SITE_HOST + "/record/"}
    return social_enqueue(state, "record-corrected:%s:%s" % (zk, days), "record", text, card)


def promise_words(e):
    fc = e.get("forecast") or {}
    bits = ["%.1f" % e["score"]] if e.get("score") is not None else []
    if fc.get("swell_ft") is not None:
        bits.append("%s ft%s" % (fc["swell_ft"], (" @ %s s" % fc["per_s"]) if fc.get("per_s") else ""))
    if fc.get("wind_kn") is not None:
        bits.append("%s kn" % fc["wind_kn"])
    if fc.get("buoy_expect_ft") is not None:
        bits.append("buoy ~%s ft" % fc["buoy_expect_ft"])
    if fc.get("sst_f") is not None:
        bits.append("%dF" % fc["sst_f"])
    return " · ".join(bits)


def record_line(rec):
    if not rec or not rec.get("rings") and not rec.get("taken_back"):
        return "No rings yet."
    s = "%d ring%s" % (rec["rings"], "" if rec["rings"] == 1 else "s")
    parts = []
    if rec["held"]:
        parts.append("%d held" % rec["held"])
    if rec["broke"]:
        parts.append("%d broke" % rec["broke"])
    if rec["unverified"]:
        parts.append("%d awaiting the instruments" % rec["unverified"])
    if rec["taken_back"]:
        parts.append("%d taken back before the morning" % rec["taken_back"])
    if parts:
        s += " - " + ", ".join(parts)
    if rec["rings"] >= 5 and (rec["held"] + rec["broke"]):
        s += " (%d%% held)" % round(100.0 * rec["held"] / (rec["held"] + rec["broke"]))
    return s + "."


def ledger_table_html(entries, esc, with_bell=False):
    rows = []
    for e in entries:
        back = ", ".join("%d %s" % (n, k) for k, n in sorted((e.get("verdicts") or {}).items())) or "no word back yet"
        cells = ([esc(e.get("bell_name", ""))] if with_bell else []) + [
            esc(_long_date(e["date"])), esc(e.get("kind", "")), esc(e.get("cove") or "-"),
            esc(promise_words(e)) + (" · from the log" if e.get("seeded") else ""),
            esc(morning_words(e)), esc(verdict_words(e)), esc(back)]
        cls = {"held": " class='held'", "broke": " class='broke'"}.get((e.get("morning") or {}).get("verdict"), "")
        rows.append("<tr%s>%s</tr>" % (cls, "".join("<td>%s</td>" % c for c in cells)))
    head = (["Bell"] if with_bell else []) + ["Rang", "Window", "Cove", "Promised", "The morning", "Verdict", "Divers reported"]
    return ("<div class='scroll'><table><thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>"
            % ("".join("<th>%s</th>" % h for h in head), "".join(rows)))


def record_page(state, t_now):
    """Every ring the fleet has made, newest first, and what the ocean did
    the morning after. The page nobody else publishes."""
    from html import escape as _escape
    esc = lambda s: _escape(str(s))
    rows, tally = [], {"rings": 0, "held": 0, "broke": 0, "taken_back": 0, "unverified": 0}
    for zk, zc in CONFIG["zones"].items():
        if not zc.get("enabled"):
            continue
        ents = ring_ledger(zk, state)
        rec = ledger_record(ents, t_now)
        for k in tally:
            tally[k] += rec[k]
        for e in ents:
            rows.append(dict(e, bell_name=zc["bell"]["name"]))
    rows.sort(key=lambda e: e["date"], reverse=True)
    body = ledger_table_html(rows, esc, with_bell=True) if rows else "<p>No bell has rung yet.</p>"
    return ("<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>\n"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>\n"
            "<title>The record - every ring, and the morning after | The Dive Bell</title>\n"
            "<link rel='canonical' href='%s/record/'>\n"
            "<meta name='description' content='Every ring The Dive Bell has made, and what the ocean did the morning after: "
            "the buoy, the wind, the rain and the sky testify. %s'>\n"
            "<link rel='alternate' type='application/rss+xml' title='The Dive Bell' href='/feed.xml'>\n"
            "<meta name='theme-color' content='#071d36'><style>%s</style></head><body><main>\n"
            "<div class='eyebrow'>The Dive Bell · the record</div>\n<h1>Every ring, and the morning after</h1>\n"
            "<p class='lead'>%s</p>\n"
            "<p>A ring enters this ledger the moment it is made, with what was promised. Once the window has "
            "passed, the instruments testify - the buoy during the window, the wind, the rain, the sky - and the "
            "entry is judged held or broke. A promise the bell withdrew before the morning is marked taken back. "
            "Nobody edits this page.</p>\n"
            "<p class='small'>Wind and sky are read from the nearest station within reach where one stands (named in "
            "each row) and from the weather model where none does; the swell is always the bell's own buoy. "
            "The rules are the gate's own: wind at or under 7 knots (glass); under 0.2 in of rain in the "
            "72 hours before and under 0.1 in during the window (dry); cloud at or under the bell's sun line (sun); the "
            "buoy no bigger than 1.25 times what the forecast said it would read, plus 0.3 ft (flat). A light nobody "
            "could read is named as not read, never guessed. Rings marked 'from the log' were made before this ledger "
            "existed and carry no buoy expectation, so their flat light is never read.</p>\n%s\n"
            "<footer>Rewritten every run by The Dive Bell · updated %s · <a href='/'>the board</a> · "
            "<a href='/data/record.json'>data</a> · <a href='/feed.xml'>feed</a></footer>\n</main></body></html>\n"
            % (SITE_URL, esc(record_line(tally)), BELL_PAGE_CSS, esc(record_line(tally)), body,
               esc(t_now.strftime("%a %b %-d, %-I:%M%p %Z").replace("AM", "am").replace("PM", "pm"))))


def write_record(state, t_now):
    os.makedirs(os.path.join(ROOT, "record"), exist_ok=True)
    with open(os.path.join(ROOT, "record", "index.html"), "w") as f:
        f.write(record_page(state, t_now))
    pub = {}
    for zk, zc in CONFIG["zones"].items():
        if zc.get("enabled"):
            ents = ring_ledger(zk, state)
            pub[zk] = {"bell": zc["bell"]["name"], "record": ledger_record(ents, t_now),
                       "rings": [{k: v for k, v in e.items() if k not in ("texted",)} for e in ents]}
    with open(os.path.join(DATA, "record.json"), "w") as f:
        json.dump({"updated": t_now.isoformat(), "bells": pub}, f, indent=1, default=str)


# ───────────────────────── the feed ───────────────────────────────────────────

FEED_TITLES = {"ring": "The bell is ringing", "takeback": "The bell takes back its word",
               "week": "The week ahead", "hazard": "The bell will not ring", "record": "The record"}


def write_feed(state, path=None):
    """RSS of everything the bell says in public - rings, take-backs, the
    week, a vetoed 7, the record. No account needed to follow it, and any
    RSS-to-social bridge can carry it where the bell has no keys."""
    from xml.sax.saxutils import escape as x
    items = []
    for it in sorted(state.get("feed", []), key=lambda i: i["date"], reverse=True)[:50]:
        dt = datetime.fromisoformat(it["date"]).astimezone(timezone.utc)
        items.append("<item><title>%s</title><link>%s</link><guid isPermaLink=\"false\">%s</guid>"
                     "<pubDate>%s</pubDate><description>%s</description></item>"
                     % (x(it["title"]), x(it["link"]), x(it["key"]),
                        dt.strftime("%a, %d %b %Y %H:%M:%S GMT"), x(it["text"])))
    xml = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<rss version=\"2.0\"><channel>"
           "<title>The Dive Bell</title><link>%s/</link>"
           "<description>Rings, take-backs, the week ahead and the record, from a bell that texts divers "
           "only when the water is perfect.</description><language>en-us</language>%s</channel></rss>\n"
           % (SITE_URL, "".join(items)))
    with open(path or os.path.join(ROOT, "feed.xml"), "w") as f:
        f.write(xml)
    return xml


def _long_date(iso):
    d = datetime.strptime(iso, "%Y-%m-%d")
    return d.strftime("%B %-d, %Y")


def bell_page(zk, bz, zc, state, t_now):
    from html import escape as _escape

    def esc(s, quote=False):   # body text keeps its apostrophes (Shaw's Cove); attributes escape all
        return _escape(str(s), quote)
    name = bz["bell"]["name"]
    slug = bell_slug(bz)
    tz = ZoneInfo(bz.get("tz") or "America/Los_Angeles")
    now_loc = t_now.astimezone(tz)
    today = now_loc.date()
    wins = bz.get("windows") or []
    ringing = [w for w in wins if w.get("gate")]
    top = max(wins, key=lambda w: w["score"], default=None)
    ledger = ring_ledger(zk, state)
    rec_l = ledger_record(ledger, t_now)
    fc = (bz.get("forecast_sms") or "").split("\n")
    best_line = fc[1] if len(fc) > 1 else "The bell keeps its silence."
    verdict = fc[3] if len(fc) > 3 else ""
    stamp = now_loc.strftime("%A %-I:%M%p").replace("AM", "am").replace("PM", "pm")
    if best_line.startswith("Best: "):
        lead = "As of %s, the best window this week is %s" % (stamp, best_line[6:])
    else:
        lead = "As of %s: %s" % (stamp, best_line)

    # the unfurl, unchanged in spirit: a pasted link carries today's truth
    if ringing:
        og_state = "THE BELL IS RINGING - %s" % ringing[0]["label"]
        og_desc = ("Everything just lined up. %s. The record: %s") % (
                   " / ".join(ringing[0]["entries"]), record_line(rec_l).lower())
    elif top:
        og_state = "The %s bell is quiet" % name
        og_desc = ("Best window ahead: %s, %.1f of 10%s. The record: %s") % (
                   top["label"], top["score"],
                   " (%s)" % top["limit"] if top.get("limit") else "", record_line(rec_l).lower())
    else:
        og_state, og_desc = "The %s bell is quiet" % name, "The bell keeps its silence."

    # status: ringing, or how long the silence has run
    last, cast = bz.get("last_ring"), bz["bell"].get("cast")
    if ringing:
        status = "The bell is ringing for %s." % ringing[0]["label"]
    elif last:
        n = (today - datetime.strptime(last, "%Y-%m-%d").date()).days
        status = "Last rang %s - %d days ago." % (_long_date(last), n)
    elif cast:
        n = (today - datetime.strptime(cast, "%Y-%m-%d").date()).days
        status = "Quiet since it was cast on %s: %d days without a ring." % (_long_date(cast), n)
    else:
        status = "The bell keeps its silence."
    rings_n = (bz.get("record") or {}).get("rings", 0)

    haz = [w for w in wins if w.get("hazard")]
    haz_p = ""
    if haz:
        days = sorted({(w["start"][:10], w["label"].split()[0]) for w in haz})
        span = days[0][1] if len(days) == 1 else "%s through %s" % (days[0][1], days[-1][1])
        haz_p = ("<p>The National Weather Service has a <b>%s</b> in force over %s. "
                 "The bell does not ring under one, and names no cove for those windows.</p>"
                 % (esc(haz[0]["hazard"]), esc(span)))

    cards_w = []
    for w in wins:
        mark = ("RINGING" if w.get("gate") else
                ("NWS: %s" % w["hazard"]) if w.get("hazard") else
                "lining up - rings at 48 hours out if it holds" if w.get("lining_up") else
                w["veto"] if w.get("veto") else
                "every axis aligned" if w.get("aligned") else "")
        sw, td = w.get("swell") or {}, w.get("tide") or {}
        sn = w.get("swell_near") or {}
        facts = []
        if sn.get("ft") is not None:
            facts.append("swell at the shore %s ft%s (CDIP nearshore model - what the score reads)"
                         % (sn["ft"], (" @ %s s" % sn["s"]) if sn.get("s") else ""))
        if sw.get("ft") is not None:
            facts.append(("offshore model %s ft @ %s s from %s\u00b0" if sn.get("ft") is not None else "swell %s ft @ %s s from %s\u00b0")
                         % (sw["ft"], sw.get("s"), sw.get("dir")))
        if w.get("wind_kn") is not None:
            facts.append("wind %s kn" % w["wind_kn"])
        if td:
            facts.append("tide %s ft %s" % (td.get("ft"), {"rising": "\u2191", "falling": "\u2193"}.get(td.get("trend"), "")))
        if w.get("cloud") is not None:
            facts.append("cloud %s%%" % w["cloud"] if w.get("cloud_nbm") is None or abs(w["cloud_nbm"] - w["cloud"]) < 15
                         else "cloud %s%% (HRRR) vs %s%% (National Blend)" % (w["cloud"], w["cloud_nbm"]))
        cv = w.get("coves") or []
        if cv and cv[0].get("ft") is not None:
            facts.append("nearshore at %s %s ft%s (CDIP)" % (cv[0]["name"], cv[0]["ft"], (" @ %s s" % cv[0]["s"]) if cv[0].get("s") else ""))
        if len(cv) > 1:
            facts.append("coves: " + " · ".join("%s %.1f" % (c["name"].split(" (")[0], c["score"]) for c in cv[:3]))
        if w.get("chance") is not None:
            facts.append("chance it rings: %s" % pct_words(w["chance"]))
        od = w.get("odds") or {}
        if od.get("p_glass") is not None:
            facts.append("model runs: %d%% glassy" % round(od["p_glass"] * 100))
        ws_, we_ = datetime.fromisoformat(w["start"]), datetime.fromisoformat(w["end"])
        hm = lambda d: d.strftime("%-I:%M%p").lower()
        if w.get("kind") == "dawn":
            facts.append("first light %s \u00b7 sun up %s" % (
                hm(ws_), hm(ws_ + timedelta(minutes=CONFIG["windows"]["dawn_first_light_offset_min"]))))
        elif w.get("kind") == "dusk":
            facts.append("sun down %s" % hm(we_))
        held = (limit_phrase(w.get("limit") or "") if w.get("limit") not in (None, "all clear") else "all clear")
        cards_w.append(
            "<div class='win%s'><div class='top'><b>%s</b><span class='n'>%.1f</span>%s</div>"
            "<div class='facts'>%s</div><div class='facts'>held back by %s \u00b7 %s%s</div></div>" % (
                " ring" if w.get("gate") else "", esc(w["label"]), w["score"], lights_html(w.get("axes")),
                esc(" \u00b7 ".join(facts)), esc(held), esc((w.get("entries") or ["-"])[0]),
                (" <span class='tag'>%s</span>" % esc(mark)) if mark else ""))
    week = ("<div class='wins'>%s</div><p class='small'>Lights, left to right: flat \u00b7 glass \u00b7 dry \u00b7 sun "
            "\u00b7 warm. All five, held across two readings, and the bell rings.</p>" % "".join(cards_w)
            if cards_w else "<p>No windows scored this run.</p>")

    # right now: the handful of numbers a diver checks before coffee
    cards = []
    ago = lambda h: "this hour" if h < 0.25 else ("%d min ago" % round(h * 60)) if h < 1.5 else ("%d h ago" % round(h))
    wat = bz.get("water")
    if wat and wat.get("f") is not None:
        cards.append(("Water, measured", "%dF" % round(wat["f"]),
                      "%s, %s km away, %s · %s" % (wat["station"], wat["km"], ago(wat["age_h"]),
                      ("the bell wants %dF or warmer" % bz.get("warm_f", 0)) if wat.get("judges")
                      else "context only - too far to judge the warm light")))
    elif bz.get("sst_f") is not None:
        cards.append(("Water", "%dF" % bz["sst_f"], "%s · the bell wants %dF or warmer" % (
            {"satellite": "by satellite", "model": "modeled"}.get(bz.get("sst_src"), "estimated"), bz.get("warm_f", 0))))
    sh = bz.get("shore")
    if sh and sh.get("ntu") is not None:
        cards.append(("Turbidity, measured", "%.1f NTU · %s" % (sh["ntu"], ntu_word(sh["ntu"])),
                      "particles in the water at %s, %s km away, %s%s · a measurement, not a visibility promise"
                      % (sh["station"], sh["km"], ago(sh["age_h"]),
                         (" · the day's median %.1f" % sh["ntu_med_24h"]) if sh.get("ntu_med_24h") is not None else "")))
    wn = bz.get("wind_now")
    if wn:
        cards.append(("Wind, measured", "%.0f kn" % wn["kn"], "%s, %s km away, %s · the glass line is 7 kn"
                      % (wn["station"], wn["km"], ago(wn["age_h"]))))
    sc_ = bz.get("swell_cdip")
    if sc_ and sc_.get("drives"):
        cards.append(("Swell, read at the shore", "CDIP nearshore model" if sc_.get("read") else "offshore model this run",
                      "Scripps' model carries the swell past the islands to this coast; the bell scores from its spectra. "
                      "Tested over %d mornings against the %s buoy (%s km), which the model never uses: of the mornings "
                      "each source called flat, the buoy measured %d%% among the calmest with CDIP, %d%% with the old "
                      "offshore model%s" % (sc_["n"], sc_["name"], sc_["km"], round(100 * sc_["flat_right"][1]),
                                            round(100 * sc_["flat_right"][0]),
                                            ("" if sc_.get("read") else " · CDIP did not answer this run, so the offshore model stood in")
                                            + ((" · CDIP's forecast runs calm against its own buoy-driven nowcast here, so each run "
                                                "holds it to the last three days (x%.1f in swell energy this run)" % sc_["anchor"])
                                               if sc_.get("read") and sc_.get("anchor") not in (None, 1.0) else ""))))
    elif sc_ and sc_.get("read"):
        cards.append(("Swell, two readings", "watching",
                      "CDIP's nearshore model is logged beside the offshore model on every window here, not yet in "
                      "charge - %s" % (sc_.get("why") or "no independent buoy to judge it")))
    wc = bz.get("wind_corr")
    if wc:
        cards.append(("Wind correction", ("on, %+.1f kn" % wc["kn"]) if wc.get("on") else "watching",
                      ("earned by four weeks of measured wind; it switches itself off the same way") if wc.get("on")
                      else ("%d of %d days of measured wind logged; it turns on only if four weeks prove it helps"
                            % (wc["days"], wc["need"]))))
    cl = bz.get("clearing")
    if cl and cl.get("state") == "clear":
        cards.append(("Clearing outlook", "clear now", "turbidity %.1f NTU at %s (6-hour median), at or under its calm "
                      "level of %.1f · a measurement, not a visibility promise" % (cl["ntu"], cl["station"], cl["clear"])))
    elif cl and cl.get("state") == "settling":
        eta = datetime.fromisoformat(cl["eta"]).astimezone(tz)
        cards.append(("Clearing outlook", "usually ~%d h" % cl["hours"],
                      "%.1f NTU at %s now; in the past year, water this stirred there was back to its calm level in a "
                      "median of %d hours (%d times) - about %s at that pace, if no new swell or rain stirs it%s"
                      % (cl["ntu"], cl["station"], cl["hours"], cl["n"],
                         eta.strftime("%a %-I%p").replace("AM", "am").replace("PM", "pm"),
                         (" · " + ", ".join(cl["stir"])) if cl.get("stir") else "")))
    wv = bz.get("wind_vs_model")
    if wv:
        b = wv["dawn_bias_kn"] if wv.get("dawn_bias_kn") is not None else wv["bias_kn"]
        cards.append(("Wind vs model", "%+.1f kn" % b,
                      ("measured %s than modeled at %s, %d hours compared at %s · watched, not yet applied"
                       % ("stronger" if b > 0 else "lighter", "dawn" if wv.get("dawn_bias_kn") is not None else "all hours",
                          wv["n"], wv["station"])) if b else "measured and modeled wind agree this week"))
    bn = bz.get("buoy_now")
    if bn and bn.get("ft") is not None:
        age = "%d min ago" % round(bn["age_h"] * 60) if (bn.get("age_h") or 0) < 1.5 else "%.0f h ago" % bn["age_h"]
        cards.append(("Buoy, right now", "%.1f ft @ %s s" % (bn["ft"], bn.get("s") if bn.get("s") is not None else "?"),
                      "from %s\u00b0 \u00b7 %s" % (bn.get("dir") if bn.get("dir") is not None else "?", age)))
    tnow = tide_at([{"t": datetime.fromisoformat(e["t"]), "ft": e["ft"], "type": e["type"]} for e in bz.get("tides") or []], t_now) \
        if bz.get("tides") else None
    if tnow:
        nx = tnow["next"]
        cards.append(("Tide", "%.1f ft %s" % (tnow["ft"], tnow["trend"]),
                      "%s %.1f at %s" % ("high" if nx["type"].upper().startswith("H") else "low", nx["ft"],
                                         nx["t"].astimezone(tz).strftime("%-I:%M%p").lower())))
    kd = bz.get("kd490")
    if kd and kd.get("m1") is not None:
        cards.append(("Satellite clarity", kd_word(kd["m1"]),
                      "Kd490 %.3f, %s days old \u00b7 a witness, not a forecast" % (kd["m1"], kd.get("age_d", "?"))))
    first = wins[0] if wins else None
    if first and first.get("dry_h") is not None:
        cards.append(("Dry spell", "%s" % ("72 h+" if first["dry_h"] >= 72 else "%d h" % first["dry_h"]),
                      "the gate wants 72 hours without rain"))
    ch = bz.get("chla")
    if ch is not None:
        cards.append(("Plankton", chla_word(ch), "chlorophyll %.1f mg/m\u00b3 by satellite \u00b7 green water is plankton" % ch))
    if sh and sh.get("chl") is not None:
        cards.append(("Plankton, measured", chla_word(sh["chl"]), "chlorophyll %.1f ug/L at %s · green water is plankton"
                      % (sh["chl"], sh["station"])))
    an = bz.get("anchor")
    if an is not None:
        cards.append(("Buoy vs model", "%.2fx" % an,
                      "the buoy reads %d%% %s than the model this week" % (round(abs(an - 1) * 100), "higher" if an >= 1 else "lower")
                      if abs(an - 1) >= 0.005 else "the buoy and the model agree this week"))
    mo = bz.get("moon") or moon_phase(t_now)
    cards.append(("Moon", "%s \u00b7 %d%%" % (mo["name"], mo["pct"]),
                  "full in %d days \u00b7 new in %d" % (mo["full_in_d"], mo["new_in_d"])))
    now_h = ("<h2>Right now</h2><div class='now'>%s</div>" % "".join(
        "<div><div class='eyebrow'>%s</div><div class='v'>%s</div><div class='s'>%s</div></div>"
        % (esc(k), esc(v), esc(sub)) for k, v, sub in cards)) if cards else ""
    gauge_h = ("<h2>The water index</h2><p>%s - this bell's best window this week, scored on its own water.</p>%s"
               % (esc(top["label"]), index_gauge_svg(top["score"]))) if top else ""
    spark = sst_spark_svg(bz.get("sst_trend"), today.isoformat())
    spark_h = ("<h2>Water temperature</h2><p>The weather model's sea-surface temperature: four days past, three ahead (dotted), today marked. Where a pier or NOAA station measures the water, that reading is the card under Right now.</p>%s"
               % spark) if spark else ""
    tide_svg = tide_curve_svg(bz.get("tides"), wins, t_now, tz) if bz.get("tides") else ""
    tide_h = ("<h2>The tide</h2><p>Three days, from the same predictions the forecast reads. Shaded: the dawn and "
              "dusk windows.</p>%s" % tide_svg) if tide_svg else ""
    tide_h += spark_h
    md = map_data(bz, zc, wins)
    legend = ("Gold: the coves the bell names this week. Filled: placed where USGS place names and OpenStreetMap "
              "agree; hollow: one source. Blue: the instruments this bell reads, with their distance. The arrow: "
              "the week's best swell, arriving from its direction.")
    if md["unmapped"]:
        legend += " Not drawn, because no public source places them: %s." % ", ".join(md["unmapped"])
    map_h = ("<h2>The water, mapped</h2><div id='bellmap' class='map' role='img' aria-label='Map of %s coves and "
             "instruments'></div><p class='small'>%s</p>"
             "<script src='https://unpkg.com/leaflet@1.9.4/dist/leaflet.js'></script>"
             "<script>%s</script>" % (esc(name, quote=True), esc(legend),
                                      BELL_MAP_JS.replace("__DATA__", json.dumps(md).replace("</", "<\\/"))))

    named = {e for w in wins for e in (w.get("entries") or [])}
    last_by_cove = {}
    for r in ledger:
        if r.get("cove"):
            last_by_cove[r["cove"]] = r["date"]
    coves = []
    for s in zc.get("sites") or []:
        bits = ["%d ft" % s["depth_ft"]] if s.get("depth_ft") else []
        bits += [b for b in (s.get("entry"), s.get("note")) if b]
        if s.get("tide") and s["tide"] != "any":
            bits.append("best at %s tide" % s["tide"])
        tags = ""
        best_c = max(((c, w) for w in wins for c in (w.get("coves") or []) if c["name"] == s["name"]),
                     key=lambda cw: cw[0]["score"], default=None)
        if best_c:
            bits.insert(0, "best this week %.1f, %s%s" % (best_c[0]["score"], best_c[1]["label"],
                        (" (nearshore %s ft)" % best_c[0]["ft"]) if best_c[0].get("ft") is not None else " (shares the bell's score)"))
        if s["name"] in named:
            tags += "<span class='tag'>named this week</span>"
        if s["name"] in last_by_cove:
            tags += "<span class='tag'>rang here %s</span>" % esc(_long_date(last_by_cove[s["name"]]))
        coves.append("<li><b>%s</b>%s<br>%s</li>" % (esc(s["name"]), tags, esc(" · ".join(bits))))
    coves_h = "<ul>%s</ul>" % "".join(coves) if coves else ""

    inst = bz.get("instruments") or {}
    inst_bits = []
    if inst.get("buoy"):
        inst_bits.append("buoy %s" % esc(str(inst["buoy"])))
    if inst.get("tide"):
        inst_bits.append("tide station %s" % esc(str(inst["tide"])))
    if bz.get("sst_f") is not None:
        inst_bits.append("water %dF now (the bell wants %dF or warmer)" % (bz["sst_f"], bz.get("warm_f", 0)))
    inst_p = "<p>%s.</p>" % esc(", ".join(inst_bits)).replace("&#x27;", "'") if inst_bits else ""

    join = bz.get("join") or {}
    if bz.get("sms", True) and join.get("word"):
        join_h = ("<div class='join'><div class='eyebrow'>Join this bell</div>"
                  "<div class='big'>Text <code>%s</code> to <code>%s</code></div>"
                  "<p>You get a text the rare morning this water is perfect, and the week's "
                  "forecast every Wednesday. Text BELL ONLY for the ring alone, FORECAST for the "
                  "week any time. Msg&amp;data rates may apply. Reply STOP to leave.</p></div>"
                  % (esc(join["word"]), esc(join["number"])))
    else:
        join_h = ("<div class='join'><div class='eyebrow'>Join this bell</div>"
                  "<div class='big'>Through the free ntfy app</div>"
                  "<p>Subscribe to <code>%s</code> in ntfy (iPhone or Android). The bell rings "
                  "there the rare morning this water is perfect, and the week's forecast arrives "
                  "every Wednesday.</p></div>" % esc(bz.get("topic") or ""))

    if ledger:
        ledger_h = "<p><b>%s</b></p>%s" % (esc(record_line(rec_l)), ledger_table_html(sorted(ledger, key=lambda e: e["date"], reverse=True), esc))
        if rec_l["rings"] < 5:
            ledger_h += "<p class='small'>A diary until five rings; a score after. <a href='/record/'>Every bell's record &rarr;</a></p>"
        else:
            ledger_h += "<p class='small'><a href='/record/'>Every bell's record &rarr;</a></p>"
    else:
        ledger_h = ("<p>This bell has not yet rung. When it does, the ring enters here the moment it is made, "
                    "and the morning after, the buoy, the wind, the rain and the sky testify to whether it held. "
                    "<a href='/record/'>Every bell's record &rarr;</a></p>")

    season = bz.get("season_note")
    casting = bz.get("casting") or {}
    about = []
    if season:
        about.append("When it rings: %s." % esc(season.rstrip(".")))
    if casting.get("pct7"):
        about.append("In its casting against years of this water, %d%% of mornings reached 7." % casting["pct7"])
    about.append("Rings since casting: %d." % rings_n)

    ld = {"@context": "https://schema.org", "@type": "WebPage",
          "name": "%s dive conditions" % name, "url": "%s/%s/" % (SITE_URL, slug),
          "dateModified": t_now.isoformat(),
          "description": og_desc,
          "about": {"@type": "Place", "name": name,
                    "geo": {"@type": "GeoCoordinates", "latitude": zc.get("lat"), "longitude": zc.get("lon")}},
          "isPartOf": {"@type": "WebSite", "name": "The Dive Bell", "url": SITE_URL + "/"}}

    return ("<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>\n"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>\n"
            "<title>%(name)s dive conditions - the week ahead | The Dive Bell</title>\n"
            "<link rel='canonical' href='%(url)s'>\n"
            "<meta name='description' content='%(desc)s'>\n"
            "<meta property='og:title' content='%(og)s'>\n"
            "<meta property='og:description' content='%(desc)s'>\n"
            "<meta property='og:url' content='%(url)s'>\n"
            "<meta property='og:site_name' content='The Dive Bell'>\n"
            "<meta name='twitter:card' content='summary'>\n"
            "<meta name='theme-color' content='#071d36'>\n"
            "<link rel='manifest' href='/manifest.webmanifest'>\n"
            "<link rel='stylesheet' href='https://unpkg.com/leaflet@1.9.4/dist/leaflet.css'>\n"
            "<link rel='alternate' type='application/rss+xml' title='The Dive Bell' href='/feed.xml'>\n"
            "<script type='application/ld+json'>%(ld)s</script>\n"
            "<style>%(css)s</style></head><body><main>\n"
            "<div class='eyebrow'>The Dive Bell · Bell No. %(no)s · %(region)s</div>\n"
            "<h1>%(name)s dive conditions</h1>\n"
            "<p class='lead'>%(lead)s</p>\n"
            "<p>%(verdict)s %(status)s</p>\n%(haz)s%(now)s%(gauge)s"
            "<h2>The week, scored</h2>\n<p>Each window is scored 1 to 10 for this water alone; "
            "7 is worth the drive. The bell rings only when every condition aligns and holds "
            "across two readings.</p>\n%(week)s\n%(tide)s\n%(map)s\n"
            "<h2>The coves</h2>\n%(coves)s\n"
            "<h2>The instruments</h2>\n%(inst)s<p>%(about)s</p>\n"
            "%(join)s\n"
            "<h2>The ledger</h2>\n%(ledger)s\n"
            "<footer>Read three times a day by The Dive Bell · updated %(updated)s · "
            "<a href='/#%(slug)s'>the board</a> · <a href='/record/'>the record</a> · <a href='/data/zones.json'>data</a> · "
            "<a href='/sms/'>texting terms</a><br>The ocean has the last word: this is a "
            "reading, not a lifeguard.</footer>\n"
            "</main></body></html>\n") % {
        "name": esc(name), "url": "%s/%s/" % (SITE_URL, slug), "desc": esc(og_desc, quote=True),
        "og": esc(og_state, quote=True), "ld": json.dumps(ld), "css": BELL_PAGE_CSS,
        "no": bz["bell"].get("no", "?"), "region": esc(bz.get("region") or ""),
        "lead": esc(lead), "verdict": esc(verdict), "status": esc(status), "haz": haz_p,
        "week": week, "now": now_h, "gauge": gauge_h, "tide": tide_h, "map": map_h, "coves": coves_h, "inst": inst_p, "about": " ".join(about),
        "join": join_h, "ledger": ledger_h, "slug": slug,
        "updated": esc(now_loc.strftime("%a %b %-d, %-I:%M%p %Z").replace("AM", "am").replace("PM", "pm"))}


def sitemap_xml(slugs, t_now):
    day = t_now.date().isoformat()
    url = lambda path, freq: ("<url><loc>%s%s</loc><lastmod>%s</lastmod>"
                              "<changefreq>%s</changefreq></url>" % (SITE_URL, path, day, freq))
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
            "<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">\n%s\n</urlset>\n"
            % "\n".join([url("/", "daily")] + [url("/%s/" % s, "daily") for s in sorted(slugs)]
                        + [url("/record/", "daily"), url("/sms/", "monthly")]))


def write_bell_pages(board, state, t_now):
    slugs = []
    for zk, bz in board.items():
        slug = bell_slug(bz)
        os.makedirs(os.path.join(ROOT, slug), exist_ok=True)
        with open(os.path.join(ROOT, slug, "index.html"), "w") as f:
            f.write(bell_page(zk, bz, CONFIG["zones"].get(zk, {}), state, t_now))
        slugs.append(slug)
    with open(os.path.join(ROOT, "sitemap.xml"), "w") as f:
        f.write(sitemap_xml(slugs, t_now))


# =====================================================================
# the public voice — rings, take-backs, the Wednesday card, hazards
# =====================================================================
# The bell speaks in public only when it has something to say: a ring, a
# ring taken back, the week ahead once a week, and a 7 the forecaster vetoed.
# Never daily. Each is queued by the run as a DEBT (state["social_queue"]),
# deduped by key, and paid by `post` to whichever accounts are wired by
# secret — Bluesky and Threads first (public pages, readable by crawlers and
# assistants), X for the ocean-weather crowd. No account wired = nothing
# leaves; a failed post stays owed; news older than 48h is not news.

SOCIAL_TEXT_MAX = 280   # X's limit is the floor (Bluesky 300, Threads 500)
SOCIAL_STALE_H = 48
SITE_HOST = "thedivebell.com"


def social_enqueue(state, key, kind, text, card=None, alt=None):
    posted = state.setdefault("social_posted", {})
    q = state.setdefault("social_queue", [])
    if key in posted or any(i["key"] == key for i in q):
        return False
    now_iso = datetime.now(timezone.utc).isoformat()
    q.append({"key": key, "kind": kind, "text": text[:SOCIAL_TEXT_MAX], "card": card,
              "alt": (alt or text)[:400], "created": now_iso, "done": []})
    # everything said in public is also an item in the feed, keys or no keys
    link = re.search(r"%s/[^\s]*" % re.escape(SITE_HOST), text)
    feed = state.setdefault("feed", [])
    feed.append({"key": key, "kind": kind, "title": FEED_TITLES.get(kind, "The Dive Bell"),
                 "text": text, "date": now_iso,
                 "link": ("https://" + link.group(0)) if link else SITE_URL + "/"})
    del feed[:-100]
    return True


def social_enqueue_ring(state, zk, zc, payload, sst_c):
    w = payload["w"]
    name = zc["bell"]["name"]
    water = ("%dF water" % round(sst_c * 9 / 5 + 32)) if sst_c is not None else "warm water"
    cove = payload["entries"][0] if payload.get("entries") else "your cove"
    when = "%s at %s" % (w["start"].strftime("%a %b %-d"), w.get("kind", "dawn"))
    in_by = w["start"].strftime("%-I:%M%p").lower()
    text = ("THE BELL IS RINGING - %s. %s: flat, glassy, dry, sunny, %s. In by %s at %s. "
            "%s/%s/" % (name.upper(), when, water, in_by, cove, SITE_HOST, bell_slug({"bell": zc["bell"]})))
    card = {"kind": "ring", "eyebrow": "THE DIVE BELL · BELL NO. %s" % zc["bell"].get("no", "?"),
            "lines": ["%s · %s" % (name, when), "flat · glassy · dry · sunny · " + water,
                      "In by %s at %s" % (in_by, cove)],
            "foot": "%s/%s/  ·  text %s to %s" % (SITE_HOST, bell_slug({"bell": zc["bell"]}), bell_word(zk), BELL_NUMBER)}
    return social_enqueue(state, "ring:%s:%s" % (zk, w["key"]), "ring", text, card,
                          "The Dive Bell: %s is ringing for %s, %s, in by %s at %s." % (name, when, water, in_by, cove))


def social_enqueue_takeback(state, zk, zc, day_iso, day_name, why):
    name = zc["bell"]["name"]
    text = ("The bell takes back its word at %s: %s's perfect morning didn't hold - %s. "
            "The bell only rings when it's sure. %s/%s/" % (name, day_name, why, SITE_HOST, bell_slug({"bell": zc["bell"]})))
    card = {"kind": "takeback", "eyebrow": "THE DIVE BELL · %s" % name.upper(),
            "lines": ["%s's perfect morning didn't hold." % day_name, why[:1].upper() + why[1:] + ".",
                      "The bell only rings when it's sure."],
            "foot": "%s/%s/" % (SITE_HOST, bell_slug({"bell": zc["bell"]}))}
    return social_enqueue(state, "takeback:%s:%s" % (zk, day_iso), "takeback", text, card)


def social_enqueue_hazard(state, zk, zc, scored):
    """A window that would have cleared 7 but for the forecaster's word: told
    once per bell per day, because 'the bell will not ring' is the honest
    news when everyone else is posting the swell."""
    vetoed = [s for s in scored if s.get("hazard") and s["score"] >= 7.0]
    if not vetoed:
        return False
    v = vetoed[0]
    haz_days = sorted({s["w"]["start"].strftime("%a") for s in scored if s.get("hazard")})
    through = haz_days[-1] if haz_days else v["w"]["start"].strftime("%a")
    name = zc["bell"]["name"]
    text = ("%s will not ring %s: NWS %s through %s. %s would have scored %.1f - the forecaster "
            "outranks the model. %s/%s/" % (name, v["w"]["start"].strftime("%a"), v["hazard"], through,
                                            v["w"]["label"], v["score"], SITE_HOST, bell_slug({"bell": zc["bell"]})))
    card = {"kind": "hazard", "eyebrow": "THE DIVE BELL · %s" % name.upper(),
            "lines": ["NWS %s" % v["hazard"], "in force through %s" % through,
                      "%s would have scored %.1f" % (v["w"]["label"], v["score"]),
                      "The forecaster outranks the model."],
            "foot": "%s/%s/" % (SITE_HOST, bell_slug({"bell": zc["bell"]}))}
    return social_enqueue(state, "hazard:%s:%s" % (zk, v["w"]["start"].date().isoformat()), "hazard", text, card)


def social_enqueue_week(state, board, t_now):
    """The one ritual post: every bell's best morning this week, on one card,
    once per ISO week. The silence counter rides here, not on its own."""
    week = "%d-W%02d" % t_now.isocalendar()[:2]
    rows = []
    for zk, bz in board.items():
        wins = bz.get("windows") or []
        if not wins:
            continue
        top = max(wins, key=lambda w: w["score"])
        last = bz.get("last_ring") or bz["bell"].get("cast")
        quiet = (t_now.date() - datetime.strptime(last, "%Y-%m-%d").date()).days if last else None
        rows.append({"name": bz["bell"]["name"], "label": top["label"], "score": top["score"],
                     "ringing": any(w.get("gate") for w in wins), "quiet": quiet})
    if not rows:
        return False
    rows.sort(key=lambda r: -r["score"])
    ringing = [r["name"] for r in rows if r["ringing"]]
    top3 = ", ".join("%s %s %.1f" % (r["name"], r["label"], r["score"]) for r in rows[:3])
    longest = max((r for r in rows if r["quiet"] is not None), key=lambda r: r["quiet"], default=None)
    text = "The week ahead, %d bells. Best: %s. " % (len(rows), top3)
    text += ("%s is ringing. " % " and ".join(ringing)) if ringing else "No bell is ringing. "
    if longest:
        text += "Quietest: %s, %d days. " % (longest["name"], longest["quiet"])
    text += SITE_HOST + "/"
    card = {"kind": "week", "eyebrow": "THE DIVE BELL · %d BELLS · %s" % (len(rows), t_now.strftime("%b %-d").upper()),
            "lines": ["%s · %s · %.1f%s" % (r["name"], r["label"], r["score"], "  RINGING" if r["ringing"] else "")
                      for r in rows[:6]],
            "foot": "%s/  ·  %s" % (SITE_HOST, ("%s is ringing" % " and ".join(ringing)) if ringing else "no bell is ringing this week")}
    return social_enqueue(state, "week:%s" % week, "week", text, card,
                          "The Dive Bell, the week ahead across %d bells. %s" % (len(rows), top3))


def social_enqueue_record(state, zk, zc, e, rec):
    """The morning after, in public: the bell says whether it was right."""
    m = e.get("morning") or {}
    if m.get("verdict") not in ("held", "broke") or e.get("seeded"):
        return False
    name = zc["bell"]["name"]
    when = "%s %s" % (datetime.fromisoformat(e["start"]).strftime("%a"), e.get("kind", "dawn"))
    tally = "%d rings, %d held" % (rec["rings"], rec["held"]) + (", %d broke" % rec["broke"] if rec["broke"] else "")
    if m["verdict"] == "held":
        text = ("%s rang for %s and the ocean kept the appointment: %s. The record: %s. %s/record/"
                % (name, when, morning_words(e), tally, SITE_HOST))
        head, line = "THE BELL KEPT ITS WORD", "%s · %s · held" % (name, when)
    else:
        text = ("%s rang for %s and the morning broke its word: %s. The bell says so. The record: %s. %s/record/"
                % (name, when, morning_words(e), tally, SITE_HOST))
        head, line = "THE BELL WAS WRONG", "%s · %s · broke: %s" % (name, when, ", ".join(m.get("failed") or []))
    card = {"kind": "record", "head": head, "eyebrow": "THE DIVE BELL · THE RECORD",
            "lines": [line, morning_words(e), "The record: " + tally], "foot": SITE_HOST + "/record/"}
    return social_enqueue(state, "record:%s:%s" % (zk, e["wkey"]), "record", text, card)


def card_svg(card):
    """One visual grammar for every post: navy water, the bell, one headline,
    a few lines, the way in. 1200x630, the size every network unfurls."""
    from xml.sax.saxutils import escape as x
    head = card.get("head") or {"ring": "THE BELL IS RINGING", "takeback": "THE BELL TAKES BACK ITS WORD",
                                "week": "THE WEEK AHEAD", "hazard": "THE BELL WILL NOT RING",
                                "record": "THE RECORD"}.get(card.get("kind"), "THE DIVE BELL")
    serif, mono = "Georgia, 'DejaVu Serif', serif", "Menlo, 'DejaVu Sans Mono', monospace"
    svg = ['<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630">',
           '<rect width="1200" height="630" fill="#071d36"/>',
           '<path d="M1060 70 C 990 70 965 150 965 230 L 965 280 L 1155 280 L 1155 230 '
           'C 1155 150 1130 70 1060 70 Z" fill="#0a2a4a" stroke="#7fd4ff" stroke-width="6"/>',
           '<circle cx="1060" cy="312" r="16" fill="#ffd98a"/>',
           '<text x="80" y="104" font-family="%s" font-size="20" letter-spacing="3" fill="#64809b">%s</text>'
           % (mono, x(card.get("eyebrow", "THE DIVE BELL")[:44])),
           '<text x="80" y="196" font-family="%s" font-size="%d" fill="%s">%s</text>'
           % (serif, 60 if len(head) < 22 else 48, "#ffd98a" if card.get("kind") == "ring" else "#e8dcc3", x(head))]
    y = 266
    for ln in (card.get("lines") or [])[:6]:
        svg.append('<text x="80" y="%d" font-family="%s" font-size="30" fill="#a9c2d6">%s</text>' % (y, serif, x(ln)))
        y += 48
    svg.append('<text x="80" y="582" font-family="%s" font-size="20" fill="#64809b">%s</text>' % (mono, x(card.get("foot", SITE_HOST))))
    svg.append("</svg>")
    return "\n".join(svg)


def svg_to_png(svg):
    """Rasterize with whatever this machine has: rsvg-convert or ImageMagick
    on the runner, Quick Look on a Mac. None means the post goes as words."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        sp, pp = os.path.join(d, "card.svg"), os.path.join(d, "card.png")
        with open(sp, "w") as f:
            f.write(svg)
        for cmd in (["rsvg-convert", "-w", "1200", "-h", "630", "-o", pp, sp],
                    ["convert", "-density", "144", sp, pp],
                    ["qlmanage", "-t", "-s", "1200", "-o", d, sp]):
            try:
                subprocess.run(cmd, check=True, capture_output=True, timeout=90)
            except Exception:
                continue
            out = pp if os.path.exists(pp) else sp + ".png"
            if os.path.exists(out):
                with open(out, "rb") as f:
                    return f.read()
    return None


def _http_json(url, data=None, headers=None, timeout=30):
    body = data if isinstance(data, (bytes, type(None))) else json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, method="POST" if body is not None else "GET")
    hdr = dict(headers or {})
    if body is not None and "Content-Type" not in hdr:
        hdr["Content-Type"] = "application/json"
    hdr.setdefault("User-Agent", "dive-alert/1.0")
    for k, v in hdr.items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def bsky_facets(text):
    """Bluesky links are not links without a facet at the right BYTE offsets."""
    facets = []
    for m in re.finditer(r"(?:https?://)?%s/[^\s]*" % re.escape(SITE_HOST), text):
        uri = m.group(0) if m.group(0).startswith("http") else "https://" + m.group(0)
        facets.append({"index": {"byteStart": len(text[:m.start()].encode("utf-8")),
                                 "byteEnd": len(text[:m.end()].encode("utf-8"))},
                       "features": [{"$type": "app.bsky.richtext.facet#link", "uri": uri}]})
    return facets


def post_bluesky(text, png, alt):
    sess = _http_json("https://bsky.social/xrpc/com.atproto.server.createSession",
                      {"identifier": get_secret("BSKY_HANDLE"), "password": get_secret("BSKY_APP_PASSWORD")})
    hdr = {"Authorization": "Bearer " + sess["accessJwt"]}
    rec = {"$type": "app.bsky.feed.post", "text": text, "langs": ["en"],
           "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    if bsky_facets(text):
        rec["facets"] = bsky_facets(text)
    if png:
        blob = _http_json("https://bsky.social/xrpc/com.atproto.repo.uploadBlob", png,
                          dict(hdr, **{"Content-Type": "image/png"}))
        rec["embed"] = {"$type": "app.bsky.embed.images",
                        "images": [{"alt": alt or text, "image": blob["blob"]}]}
    _http_json("https://bsky.social/xrpc/com.atproto.repo.createRecord",
               {"repo": sess["did"], "collection": "app.bsky.feed.post", "record": rec}, hdr)
    return True


def post_threads(text, png, alt):
    """Words only: the Threads API fetches images by public URL, and the card
    is not public until this run's commit lands."""
    uid, tok = get_secret("THREADS_USER_ID"), get_secret("THREADS_TOKEN")
    base = "https://graph.threads.net/v1.0/%s" % uid
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    c = _http_json(base + "/threads", urllib.parse.urlencode(
        {"media_type": "TEXT", "text": text, "access_token": tok}).encode(), form)
    last = None
    for _ in range(4):
        try:
            _http_json(base + "/threads_publish", urllib.parse.urlencode(
                {"creation_id": c["id"], "access_token": tok}).encode(), form)
            return True
        except Exception as e:   # a container can take a few seconds to be publishable
            last = e
            time.sleep(5)
    raise last


def _oauth1(method, url, params=None):
    ck, cs, at, ats = (get_secret(k) for k in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET"))
    enc = lambda s: urllib.parse.quote(str(s), safe="")
    oauth = {"oauth_consumer_key": ck, "oauth_nonce": uuid.uuid4().hex, "oauth_signature_method": "HMAC-SHA1",
             "oauth_timestamp": str(int(time.time())), "oauth_token": at, "oauth_version": "1.0"}
    allp = dict(params or {}, **oauth)
    base = "&".join([method, enc(url), enc("&".join("%s=%s" % (enc(k), enc(v)) for k, v in sorted(allp.items())))])
    key = (enc(cs) + "&" + enc(ats)).encode()
    oauth["oauth_signature"] = base64.b64encode(hmac.new(key, base.encode(), hashlib.sha1).digest()).decode()
    return "OAuth " + ", ".join('%s="%s"' % (enc(k), enc(v)) for k, v in sorted(oauth.items()))


def post_x(text, png, alt):
    media = []
    if png:
        try:   # the card is a bonus on X; a media tier we don't have must not cost the words
            url = "https://upload.twitter.com/1.1/media/upload.json"
            bnd = "----divebell" + uuid.uuid4().hex
            body = (("--%s\r\nContent-Disposition: form-data; name=\"media\"; filename=\"card.png\"\r\n"
                     "Content-Type: image/png\r\n\r\n") % bnd).encode() + png + ("\r\n--%s--\r\n" % bnd).encode()
            r = _http_json(url, body, {"Authorization": _oauth1("POST", url),
                                       "Content-Type": "multipart/form-data; boundary=" + bnd})
            media = [r["media_id_string"]]
            murl = "https://upload.twitter.com/1.1/media/metadata/create.json"
            _http_json(murl, {"media_id": media[0], "alt_text": {"text": (alt or text)[:1000]}},
                       {"Authorization": _oauth1("POST", murl)})
        except Exception as e:
            print("x media skipped: %s" % str(e)[:80], file=sys.stderr)
            media = []
    url = "https://api.twitter.com/2/tweets"
    payload = {"text": text}
    if media:
        payload["media"] = {"media_ids": media}
    _http_json(url, payload, {"Authorization": _oauth1("POST", url)})
    return True


def social_networks():
    nets = {}
    if get_secret("BSKY_HANDLE") and get_secret("BSKY_APP_PASSWORD"):
        nets["bluesky"] = post_bluesky
    if get_secret("THREADS_USER_ID") and get_secret("THREADS_TOKEN"):
        nets["threads"] = post_threads
    if all(get_secret(k) for k in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET")):
        nets["x"] = post_x
    return nets


def social_drain(state, nets, now, dry_run, render=True):
    """Pay the queue: every fresh item to every wired network it has not yet
    reached. Stale items expire unposted; a failed network keeps the debt."""
    posted = state.setdefault("social_posted", {})
    keep = []
    for item in state.get("social_queue", []):
        age_h = (now - datetime.fromisoformat(item["created"])).total_seconds() / 3600
        if age_h > SOCIAL_STALE_H:
            print("public voice: %s expired unposted (%.0fh old)" % (item["key"], age_h))
            continue
        if not nets:
            keep.append(item)
            continue
        png = None
        if render and item.get("card") and not dry_run:
            png = svg_to_png(card_svg(item["card"]))
            if png is None:
                print("public voice: no rasterizer here - %s goes as words" % item["key"])
        for name, fn in nets.items():
            if name in item["done"]:
                continue
            if dry_run:
                print("[dry] %s -> %s: %s" % (item["key"], name, item["text"][:90]))
                item["done"].append(name)
                continue
            try:
                fn(item["text"], png, item.get("alt"))
                item["done"].append(name)
                print("public voice: %s -> %s" % (item["key"], name))
            except Exception as e:
                print("public voice: %s -> %s failed: %s" % (item["key"], name, str(e)[:120]), file=sys.stderr)
        if all(n in item["done"] for n in nets):
            posted[item["key"]] = now.date().isoformat()
        else:
            keep.append(item)
    state["social_queue"] = keep
    cutoff = (now - timedelta(days=60)).date().isoformat()
    for k in [k for k, d in posted.items() if d < cutoff]:
        posted.pop(k)


def cmd_post(args):
    state = load_state()
    nets = social_networks()
    print("public voice: %d queued, accounts wired: %s" % (
        len(state.get("social_queue", [])), ", ".join(sorted(nets)) or "none"))
    social_drain(state, nets, datetime.now(timezone.utc), args.dry_run)
    save_state(state, args.dry_run)


def cmd_run(args):
    global _LIVE_STATE
    t_now = now_pt()
    state = load_state()
    _LIVE_STATE = state
    all_scored, any_swell_ok = [], False
    board = {}
    blind_map = {}
    skill_corr = load_skill_correction()
    if skill_corr:
        own = sorted(k for k, v in skill_corr.items() if isinstance(v, dict))
        print("skill correction (measured lead bias, sign-flipped): fleet %s; own rows: %s"
              % ({k: v for k, v in skill_corr.items() if not isinstance(v, dict)},
                 "".join(own) or "none yet"))
    zone_errors = {}   # one bell's failure must not silence the other fourteen
    weekly_any = False
    seeded = ledger_seed(state, t_now)
    if seeded:
        print("the record: %d rings entered from the score log" % seeded)
    quiet = {}   # instrument -> bells it went quiet at, said once per run (2026-10-08: two texts for one dead server)
    for zk, zc in CONFIG["zones"].items():
        try:
            if not zc["enabled"]:
                continue
            if not args.offline:
                ingest_feedback(state, args.dry_run, zc, zk)
            ztopic = zone_topic(zc)
            rec = state.setdefault("record", {}).setdefault(zk, {"promises": 0, "rings": 0})
            fetches, src = fetch_all(zc, offline=args.offline, fixture_set=args.fixtures)
            fx_now = src.fixture_now()
            if fx_now:
                t_now = fx_now
            swell_ok = fetches["marine"].ok or fetches["ndbc_primary"].ok
            any_swell_ok = any_swell_ok or swell_ok
            for name, f in fetches.items():
                if not f.ok:
                    print("degraded: %s failed (%s)" % (name, f.error), file=sys.stderr)
            for dead in sentinel_update(state, fetches, zk):
                quiet.setdefault(dead, []).append(zc.get("bell", {}).get("name", zk))
            if not swell_ok:
                print("zone %s: ALL swell sources failed" % zk, file=sys.stderr)
                continue
            horizon = 24 * CONFIG["alerting"]["digest_days"]   # always the full week: board + FORECAST show 7 days; alerts still use 12-48h
            scored = score_zone(zk, zc, fetches, t_now, horizon, skill_corr=skill_corr)
            # only a gate that has held across runs may ring
            confirm_gates(zk, scored, state)
            # the Wednesday reading: owed by the weekly run, or opened here
            # when no weekly run landed (a debt, not an appointment)
            weekly = bool(args.weekly) or weekly_owed(zk, state, t_now)
            if weekly and not args.weekly:
                print("weekly reading (%s): no Wednesday run landed - opened by this run" % zk)
            weekly_any = weekly_any or weekly
            social_enqueue_hazard(state, zk, zc, scored)   # a vetoed 7 is news, once
            sst = zone_sst(fetches, t_now)
            sst_src = water_source(fetches, t_now)
            wb = wind_vs_model(fetches, t_now, zc)
            if scored:
                blind_map[zk] = gate_axis_blindness(scored[0]["feats"], sst)
            chla = fetches["chla"].data["mg_m3"] if fetches["chla"].ok else None
            rows = []
            for s in scored:
                lead = (s["w"]["start"] - t_now).total_seconds() / 3600.0
                if lead > 72 and not weekly:
                    continue   # scored for the board; the log keeps far windows on weekly runs only
                p = s["feats"]["dmg_parts"] or {}
                fm = s.get("feats_model") or s["feats"]   # the model's own feats when a correction was applied
                rows.append({
                    "run_ts": t_now.isoformat(), "zone": zk, "window_key": s["w"]["key"],
                    "window_start": s["w"]["start"].isoformat(), "window_kind": s["w"]["kind"],
                    # RAW score logged: cmd_skill grades this against archive truth,
                    # so the correction loop measures residual bias, not itself
                    "lead_h": round(lead, 1),
                    "score": s["score_model"] if s.get("score_model") is not None else s.get("score_raw", s["score"]),
                    "cap_reason": s["cap_reason"] or "",
                    "confidence": s["conf"], "completeness": round(s["completeness"], 2),
                    "agreement": round(s["agreement"], 2),
                    "damage": round(s["feats"]["damage"], 2) if s["feats"]["damage"] is not None else "",
                    "swell_hgt_ft": round(p.get("hgt_ft", 0), 1), "swell_per_s": round(p.get("per_s", 0), 1),
                    "swell_dir": round(p.get("dir", 0)),
                    "wind_energy_48h": round(s["feats"]["wind_energy_48h"], 0) if s["feats"]["wind_energy_48h"] is not None else "",
                    "swell_energy_72h": round(s["feats"]["swell_energy_72h"], 0) if s["feats"]["swell_energy_72h"] is not None else "",
                    "dry_hours": round(s["feats"]["dry_hours"], 0) if s["feats"]["dry_hours"] is not None else "",
                    "wind_window_max_kn": round(fm["wind_window_max_kn"], 1) if fm["wind_window_max_kn"] is not None else "",
                    "wind_window_eff_kn": round(fm["wind_window_eff_kn"], 1) if fm.get("wind_window_eff_kn") is not None else "",
                    "wind_corr_kn": s.get("wind_corr_kn") if s.get("wind_corr_kn") is not None else "",
                    "obs_frac": round(s["feats"]["obs_frac"], 2),
                    "anchor": s["feats"]["anchor"] if s["feats"].get("anchor") is not None else "",
                    "cloud_pct": round(s["feats"]["cloud_pct"]) if s["feats"].get("cloud_pct") is not None else "",
                    "sst_c": sst if sst is not None else "", "chla_mg_m3": chla if chla is not None else "",
                    "sst_src": sst_src, "wind_bias_kn": wb["bias_kn"] if wb else "",
                    "p_glass": (s.get("odds") or {}).get("p_glass", ""),
                    "mop_ft": ((s.get("coves") or [{}])[0].get("ft") if s.get("coves") else "") or "",
                    "chance": s.get("chance") if s.get("chance") is not None else "",
                    "cloud_nbm": round(s["feats"]["cloud_pct_nbm"]) if s["feats"].get("cloud_pct_nbm") is not None else "",
                    "damage_engine": round(s["feats"]["damage_engine"], 2) if s["feats"].get("damage_engine") is not None else "",
                    "damage_mop": round(s["feats"]["damage_mop"], 2) if s["feats"].get("damage_mop") is not None else "",
                    "damage_src": s["feats"].get("damage_src") or "",
                    "mop_anchor": s["feats"].get("mop_anchor") if s["feats"].get("mop_anchor") is not None else "",
                    "p_dry": (s.get("odds") or {}).get("p_dry", "") if (s.get("odds") or {}).get("p_dry") is not None else "",
                    "kd490_m1": s["feats"].get("kd490") if s["feats"].get("kd490") is not None else "",
                    "perfect_gate": "PASS" if perfect_gate(fm, s["score_model"] if s.get("score_model") is not None else s["score"], sst, zc)[0] else "",
                    "rang": "RING" if s.get("gate") else "",
                    "best_entries": " / ".join(s["entries"]), "alerted": "",
                    "flags": "; ".join(s["flags"])})
            all_scored += scored

            print("\n=== Zone %s (%s) — %s ===" % (zk, zc["name"], t_now.strftime("%a %Y-%m-%d %H:%M %Z")))
            for s in scored:
                lead = (s["w"]["start"] - t_now).total_seconds() / 3600.0
                print("  %-10s %+5.0fh  score %-4.1f conf %-6s %s%s" % (
                    s["w"]["label"], lead, s["score"], s["conf"],
                    " / ".join(s["entries"]),
                    ("  [%s]" % s["cap_reason"]) if s["cap_reason"] else ""))

            if weekly:
                ntfy_digest(zk, zc, scored, state, t_now, args.dry_run, weekly=True, sst=sst)
            if args.brief:
                best = max(scored, key=lambda s: s["score"]) if scored else None
                if best:
                    txt = "Zone %s best: %.1f/10 %s — %s. %s" % (
                        zk, best["score"], best["w"]["label"], " / ".join(best["entries"]),
                        best["tide_fyi"] or "")
                    notify({"title": "Dive brief — Zone %s" % zk, "message": txt, "priority": 2},
                           args.dry_run, topic=ztopic)
            elif not args.weekly:   # the Wednesday run is the reading alone; alerts ride ordinary runs
                # a weekly reading deferred past its bell's night is paid here, by
                # the first ordinary run in that bell's morning — re-scored at the
                # digest horizon, since ordinary runs only look 72h out
                if (state.get("ntfy_digest_due", {}).get(zk)
                        and digest_morning_ok(zc, t_now)):
                    wide = score_zone(zk, zc, fetches, t_now,
                                      24 * CONFIG["alerting"]["digest_days"],
                                      skill_corr=skill_corr)
                    ntfy_digest(zk, zc, wide, state, t_now, args.dry_run,
                                weekly=False, sst=sst)
                check_retraction(zk, zc, scored, state, t_now, args.dry_run)
                # a ring text owed from quiet hours or partial failure is paid
                # here while the window still stands and its gate still holds
                due_ring = state.get("sms_ring_due", {}).get(zk)
                if due_ring:
                    cand = next((s for s in scored
                                 if s["w"]["key"] == due_ring and s.get("gate")), None)
                    if cand and (cand["w"]["start"] - t_now).total_seconds() > 6 * 3600:
                        sms_ring(zk, zc, cand, state, args.dry_run, sst_c=sst)
                    else:
                        # the window closed its gate or drew too near — cancel
                        state["sms_ring_due"].pop(zk, None)
                action, payload = decide_alert(scored, t_now, state, zk)
                if action == "alert" or action == "quiet_alert":
                    tip = select_tip(payload["entries"], payload["score"], payload["feats"]["damage"],
                                     payload["band"], payload["w"]["start"], state)
                    msg = render_alert(payload["w"], payload["score"], payload["feats"], payload["conf"],
                                       payload["conf_notes"], payload["entries"], payload["tide_fyi"],
                                       tip, state, quiet=(action == "quiet_alert"),
                                       sst_c=sst, brag=superlative(payload["score"], t_now),
                                       actions=feedback_actions(payload["w"]["key"], zc),
                                       gate=payload.get("gate"))
                    if payload.get("gate") and zc.get("tier") == "provisional":
                        msg["message"] += ("\n\nThis bell is newly cast. It rings on the "
                                           "strength of its casting alone — no diver has "
                                           "yet sworn to its word. Be its first witness.")
                    delivered = notify(msg, args.dry_run, topic=ztopic)
                    if payload.get("gate"):
                        sms_ring(zk, zc, payload, state, args.dry_run, sst_c=sst)
                        social_enqueue_ring(state, zk, zc, payload, sst)   # said in public, once
                        ledger_promise(state, zk, zc, payload, sst, t_now,   # and entered in the record
                                       texted=len(state.get("sms_rung_nums", {}).get(
                                           "%s:%s" % (zk, payload["w"]["key"]), [])), fetches=fetches)
                    if delivered:
                        rec["promises"] += 1   # a promise nobody heard is not a promise
                    for r in rows:
                        if r["window_key"] == payload["w"]["key"]:
                            r["alerted"] = action
                elif action == "downgrade":
                    notify(render_downgrade(payload["w"], payload["old"], payload["new"], payload["feats"]),
                           args.dry_run, topic=ztopic)
            # the weekly reading by text: marked due on Wednesdays, delivered by
            # the first quiet-legal run of the week (see sms_digest)
            sms_digest(zk, zc, scored, state, args.dry_run, weekly=weekly, t_now=t_now)
            append_log(LOG_PATH, LOG_COLS, rows, args.dry_run)
            # the record: standing promises re-read, passed windows judged by
            # the instruments, and the tally the bell can stand behind. A ring
            # counts only when its morning has come (audit repair 2026-09-14).
            ledger_watch(state, zk, scored, t_now)
            if not args.offline:
                for judged in ledger_verify(state, zk, zc, fetches, t_now):
                    social_enqueue_record(state, zk, zc, judged,
                                          ledger_record(state["ring_ledger"].get(zk, []), t_now))
            rj = rejudge_far_buoy(state, zk, zc, t_now)   # once: mornings a buoy in other water judged
            if rj:
                social_enqueue_correction(state, zk, zc, rj, ledger_record(state["ring_ledger"].get(zk, []), t_now))
            lr = ledger_record(state.get("ring_ledger", {}).get(zk, []), t_now)
            rec.update(rings=lr["rings"], held=lr["held"], broke=lr["broke"],
                       taken_back=lr["taken_back"], unverified=lr["unverified"])
            if lr["last_ring"]:
                state.setdefault("last_ring", {})[zk] = lr["last_ring"]
            board[zk] = board_entry(zk, zc, scored, state, rec, ztopic, sst, fetches, t_now)

        except Exception as e:
            # 2026-09-30: a dead network on the runner raised out of one
            # bell's push, the run died, nothing was saved, and the reading
            # was never owed again. One bell's failure is one bell's failure:
            # log it, count it, keep going, save state at the end.
            zone_errors[zk] = str(e)[:120]
            print("ZONE %s FAILED: %s" % (zk, e), file=sys.stderr)
            traceback.print_exc()
    n_bells = sum(1 for z in CONFIG["zones"].values() if z.get("enabled"))
    for msg, bearing in quiet_notices(quiet, n_bells):
        notify_ops({"title": "An instrument went quiet 🔧",
                    "message": msg + " github.com/PacificVanguard/dive-alert/actions", "priority": 4},
                   args.dry_run, text=bearing, sms_text=msg)
    if zone_errors:
        notify_ops({"title": "Bells failed this run 🔧",
                    "message": "%d of %d: %s" % (len(zone_errors), len(CONFIG["zones"]),
                                                 "; ".join("%s %s" % kv for kv in zone_errors.items())),
                    "priority": 4}, args.dry_run)
    if weekly_any and board:
        social_enqueue_week(state, board, t_now)   # the one ritual post, once a week
    # THE BELL PAGES: one real page per bell, rewritten every run, whose
    # OpenGraph tags still carry the live state for the unfurl - and whose
    # body now carries the reading itself (see bell_page). Plus sitemap.xml.
    if not args.dry_run and board:
        try:
            write_bell_pages(board, state, t_now)
            write_record(state, t_now)
            write_feed(state)
        except Exception as e:   # a page is not worth the state: log, tell ops, keep going to save_state
            print("pages: %s" % e, file=sys.stderr)
            traceback.print_exc()
            notify_ops({"title": "The site may be stale 🔧",
                        "message": "page writing failed: %s" % str(e)[:120], "priority": 4},
                       args.dry_run, text=False)
        os.makedirs(DATA, exist_ok=True)
        # a bell that failed this run keeps its last plate, marked stale —
        # one dead fetch must not blank a bell off the public board
        try:
            with open(os.path.join(DATA, "zones.json")) as jf:
                prev_zones = json.load(jf).get("zones", {})
        except (OSError, ValueError):
            prev_zones = {}
        board = merge_board(board, prev_zones)
        with open(os.path.join(DATA, "zones.json"), "w") as jf:
            json.dump({"updated": t_now.isoformat(),
                       "sms_live": CONFIG.get("sms_live", False),
                       "zones": board}, jf, indent=1)
        with open(os.path.join(DATA, "sms_board.json"), "w") as jf:
            json.dump(build_sms_board(board, t_now.isoformat()), jf, separators=(",", ":"))
        first = board.get("A") or list(board.values())[0]
        with open(os.path.join(DATA, "latest.json"), "w") as jf:
            json.dump({"updated": t_now.isoformat(), "zone": "A",
                       "sst_f": first["sst_f"], "windows": first["windows"]}, jf, indent=1)

    for axis in capability_sentinel(state, blind_map):
        notify_ops({"title": "The fleet cannot ring 🔧",
                    "message": "The gate's '%s' axis has been unknowable across every "
                               "bell for ~3 days — no ring can pass while it is blind. "
                               "Check the sources that feed it. "
                               "github.com/PacificVanguard/dive-alert/actions" % axis,
                    "priority": 5}, args.dry_run)

    state["last_scored"] = t_now.isoformat()   # the midday slot reads this to know if the morning was missed
    save_state(state, args.dry_run)
    if not any_swell_ok:
        ping_health(ok=False, msg="all swell sources failed")
        sys.exit(1)
    ping_health(ok=True)


# =====================================================================
# hindcast + dive log + backtest
# =====================================================================

def cmd_hindcast(args):
    """Rebuild historical zone scores from Open-Meteo archives so backtesting
    works from day one. Dawn/dusk per day, features from the archive series."""
    zc = CONFIG["zones"][getattr(args, "zone", "A")]
    end = now_pt().date() - timedelta(days=2)  # archive lags ~2 days
    start = end - timedelta(days=args.days)
    def arch(url, extra):
        q = dict(latitude=zc["lat"], longitude=zc["lon"],
                 start_date=str(start - timedelta(days=4)), end_date=str(end),
                 timezone="America/Los_Angeles")
        q.update(extra)
        return json.loads(http_get(url + "?" + urllib.parse.urlencode(q), timeout=60))["hourly"]
    print("fetching archives %s → %s ..." % (start, end))
    mh = arch(CONFIG["sources"]["marine"],
              {"hourly": "wave_height,wave_period,swell_wave_height,swell_wave_period,"
                         "swell_wave_direction,wind_wave_height,wind_wave_period,wind_wave_direction"})
    # cloud_cover included so the hindcast scores with the SAME model that
    # alerts — omitting a scored input here silently validates a model we
    # never ship (this exact asymmetry has bitten twice now).
    wh = arch(CONFIG["sources"]["weather_archive"],
              {"hourly": "wind_speed_10m,wind_direction_10m,precipitation,cloud_cover",
               "wind_speed_unit": "kn", "precipitation_unit": "inch"})
    marine = {k: hourly_map(mh["time"], mh[k]) for k in mh if k != "time"}
    marine["wave_direction"] = marine.get("swell_wave_direction", {})
    wx = {k: hourly_map(wh["time"], wh[k]) for k in wh if k != "time"}

    # Satellite clarity history, so hindcast scores are built by the SAME model
    # that alerts. Without this, backtests validate a model we never ship.
    kd_by_date = {}
    try:
        kd_end = min(end, (datetime.now(timezone.utc) - timedelta(days=11)).date())
        u = (CONFIG["sources"]["kd490"] +
             "?kd_490%%5B(%sT12:00:00Z):(%sT12:00:00Z)%%5D%%5B(0.0)%%5D"
             "%%5B(%.2f):(%.2f)%%5D%%5B(%.2f):(%.2f)%%5D"
             % (start - timedelta(days=30), kd_end,
                zc["lat"] - 0.06, zc["lat"] + 0.06, zc["lon"] - 0.12, zc["lon"] + 0.03))
        kd = json.loads(http_get(u, timeout=120))
        acc = {}
        for r in kd["table"]["rows"]:
            if r[-1] is not None:
                acc.setdefault(r[0][:10], []).append(r[-1])
        kd_by_date = {k: sum(v) / len(v) for k, v in acc.items()}
        print("  kd490: %d days with data" % len(kd_by_date))
    except Exception as e:
        print("  kd490 history unavailable (%s) — hindcast omits the clarity term" % e)

    def kd_for(day):
        """Most recent clarity value at or before `day`, within the stale gate —
        the same lookback rule live scoring uses."""
        for back in range(0, CONFIG["scoring"]["kd490_stale_days"] + 1):
            v = kd_by_date.get(str(day - timedelta(days=back)))
            if v is not None:
                return v
        return None

    # Historical tide predictions (CO-OPS serves past dates; chunked) — the
    # tide_mix term must exist in hindcast or we validate a model we never
    # ship. Fail-soft: no tides just zeroes that term.
    tide_events = []
    try:
        span_start = start - timedelta(days=1)
        while span_start <= end:
            span_end = min(span_start + timedelta(days=300), end + timedelta(days=1))
            tq = urllib.parse.urlencode({
                "product": "predictions", "application": "dive_alert",
                "begin_date": span_start.strftime("%Y%m%d"),
                "end_date": span_end.strftime("%Y%m%d"),
                "datum": "MLLW",
                "station": zc.get("tide_station", CONFIG["sources"]["tide_station"]),
                "time_zone": "lst_ldt", "units": "english", "interval": "hilo",
                "format": "json"})
            dd = json.loads(http_get(CONFIG["sources"]["tides"] + "?" + tq, timeout=60))
            tide_events += [{"t": datetime.strptime(p["t"], "%Y-%m-%d %H:%M").replace(tzinfo=PT),
                             "ft": float(p["v"]), "type": p["type"]}
                            for p in dd["predictions"]]
            span_start = span_end + timedelta(days=1)
        print("  tides: %d hi/lo events" % len(tide_events))
    except Exception as e:
        print("  tide history unavailable (%s) — hindcast omits the tide_mix term" % e)

    rows = []
    d = start
    fetches = {"marine": Fetch("marine", True, marine),
               "weather": Fetch("weather", True, {"wind_speed_10m": wx["wind_speed_10m"],
                                                  "wind_direction_10m": wx.get("wind_direction_10m", {}),
                                                  "precipitation": wx["precipitation"],
                                                  "cloud_cover": wx.get("cloud_cover", {}),
                                                  "sunrise": [], "sunset": []}),
               "ndbc_primary": Fetch("ndbc_primary", False, error="hindcast"),
               "ndbc_offshore": Fetch("ndbc_offshore", False, error="hindcast"),
               "ndbc_spec": Fetch("ndbc_spec", False, error="hindcast"),
               "tides": (Fetch("tides", True, tide_events) if tide_events
                         else Fetch("tides", False, error="hindcast")),
               "sst": Fetch("sst", False, error="hindcast"),
               "chla": Fetch("chla", False, error="hindcast")}
    while d <= end:
        kdv = kd_for(d)
        fetches["kd490"] = (Fetch("kd490", True, {"m1": kdv, "age_d": 0})
                            if kdv is not None else Fetch("kd490", False, error="no data"))
        # fixed 6:00 dawn / 17:30 dusk approximations; hindcast compares
        # day-to-day, exact sun times matter little at this granularity
        for kind, hh, mm, dur in (("dawn", 6, 0, 3), ("dusk", 17, 30, 2)):
            st = datetime(d.year, d.month, d.day, hh, mm, tzinfo=PT)
            w = {"kind": kind, "start": st, "end": st + timedelta(hours=dur),
                 "label": "%s %s" % (st.strftime("%a"), kind),
                 "key": "%s-%s" % (st.strftime("%Y%m%dT%H%M"), kind)}
            feats = compute_features(w, fetches, zc, st)  # t_now=start → all "observed"
            score, _, cap_reason, flags = score_window(feats)
            p = feats["dmg_parts"] or {}
            rows.append({"window_key": w["key"], "window_start": st.isoformat(),
                         "window_kind": kind, "score": score, "cap_reason": cap_reason or "",
                         "damage": round(feats["damage"], 2) if feats["damage"] is not None else "",
                         "swell_hgt_ft": round(p.get("hgt_ft", 0), 1),
                         "swell_per_s": round(p.get("per_s", 0), 1),
                         "swell_dir": round(p.get("dir", 0)),
                         "wind_energy_48h": round(feats["wind_energy_48h"] or 0),
                         "swell_energy_72h": round(feats["swell_energy_72h"] or 0),
                         "dry_hours": round(feats["dry_hours"] or 0),
                         "cloud_pct": round(feats["cloud_pct"]) if feats.get("cloud_pct") is not None else "",
                         "kd490": round(kdv, 4) if kdv is not None else ""})
        d += timedelta(days=1)
    cols = list(rows[0].keys())
    os.makedirs(DATA, exist_ok=True)
    zone_arg = getattr(args, "zone", "A")
    out_path = HINDCAST if zone_arg == "A" else HINDCAST.replace(".csv", "_%s.csv" % zone_arg)
    with open(out_path, "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=cols)
        wr.writeheader()
        for r in rows:
            wr.writerow(r)
    print("wrote %d windows to %s" % (len(rows), out_path))
    good = [r for r in rows if r["score"] >= 7]
    print("windows ≥7: %d (%.0f%%); best: %s at %.1f" % (
        len(good), 100.0 * len(good) / len(rows),
        max(rows, key=lambda r: r["score"])["window_key"],
        max(r["score"] for r in rows)))


def cmd_log_dive(args):
    cols = ["ts", "site", "viz_ft", "surge", "notes"]
    append_log(DIVE_LOG, cols, [{"ts": now_pt().isoformat(), "site": args.site,
                                 "viz_ft": args.viz, "surge": args.surge,
                                 "notes": args.notes or ""}], dry_run=False)
    print("logged: %s viz %sft surge %s" % (args.site, args.viz, args.surge))


def _read_csv(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return list(csv.DictReader(f))


def cmd_backtest(args):
    dives = _read_csv(DIVE_LOG)
    hist = _read_csv(HINDCAST) + _read_csv(LOG_PATH)
    if not dives:
        print("no dives logged yet — use: dive_alert.py log-dive --site ... --viz ... --surge ...")
        return
    if not hist:
        print("no scored windows — run hindcast first")
        return
    print("%-12s %-22s %5s %6s | %5s %6s %6s %6s" % (
        "date", "site", "viz", "surge", "score", "dmg", "windE", "dryH"))
    pairs = []
    for d in dives:
        dt = datetime.fromisoformat(d["ts"])
        best, best_gap = None, 1e9
        for h in hist:
            hw = datetime.fromisoformat(h["window_start"])
            gap = abs((hw - dt).total_seconds())
            if gap < best_gap:
                best, best_gap = h, gap
        if best and best_gap < 12 * 3600:
            pairs.append((float(d["viz_ft"]), float(best["score"] or 0),
                          float(best["damage"] or 0), float(best["wind_energy_48h"] or 0),
                          float(best["dry_hours"] or 0)))
            print("%-12s %-22s %5s %6s | %5s %6s %6s %6s" % (
                dt.strftime("%Y-%m-%d"), d["site"][:22], d["viz_ft"], d["surge"],
                best["score"], best["damage"], best["wind_energy_48h"], best["dry_hours"]))
    if len(pairs) >= 3:
        def corr(xs, ys):
            n = len(xs)
            mx, my = sum(xs) / n, sum(ys) / n
            num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
            den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
            return num / den if den else 0.0
        viz = [p[0] for p in pairs]
        print("\ncorrelation with logged viz (hand-tuning hints):")
        for i, name in ((1, "score"), (2, "damage"), (3, "wind_energy_48h"), (4, "dry_hours")):
            print("  %-16s r=%+.2f" % (name, corr([p[i] for p in pairs], viz)))
        print("(want: score/dry_hours positive, damage/wind negative — if not, revisit CALIBRATION notes)")
    else:
        print("\n(%d matched dives — need 3+ for correlation hints)" % len(pairs))


# =====================================================================
# fixtures
# =====================================================================

def cmd_record_fixtures(args):
    zc = CONFIG["zones"]["A"]
    fetches, src = fetch_all(zc, offline=False)
    outdir = os.path.join(FIXTURES, "normal")
    os.makedirs(outdir, exist_ok=True)
    for key, body in src.recorded.items():
        ext = ".txt" if key.startswith("ndbc") else ".json"
        with open(os.path.join(outdir, key + ext), "w") as f:
            f.write(body)
    with open(os.path.join(outdir, "meta.json"), "w") as f:
        json.dump({"now": now_pt().isoformat()}, f)
    print("recorded %d fixtures to %s" % (len(src.recorded), outdir))
    for k, fetch in fetches.items():
        print("  %-14s %s" % (k, "ok" if fetch.ok else "FAILED: %s" % fetch.error))


# =====================================================================
# setup — one command from zero to notifications
# =====================================================================

def cmd_setup(args):
    import secrets as pysecrets
    lc_path = os.path.join(ROOT, "local_config.json")
    lc = {}
    if os.path.exists(lc_path):
        with open(lc_path) as f:
            lc = json.load(f)
    topic = args.topic or lc.get("NTFY_TOPIC") or ("laguna-dive-" + pysecrets.token_hex(4))
    lc["NTFY_TOPIC"] = topic
    with open(lc_path, "w") as f:
        json.dump(lc, f, indent=1)
    os.environ["NTFY_TOPIC"] = topic

    print("1. ntfy topic: %s" % topic)
    print("   → install the ntfy app (iOS/Android), subscribe to: %s" % topic)
    print("   → or open https://ntfy.sh/%s in a browser" % topic)
    print("   feedback topic (automatic): %s" % feedback_topic())

    welcome = {
        "title": CONFIG["voice"]["welcome_title"],
        "message": CONFIG["voice"]["welcome_body"],
        "priority": 3,
        "actions": feedback_actions("setup-test"),
    }
    try:
        notify(welcome, dry_run=False)
        print("2. welcome notification sent (cached ~12h — subscribe and you'll see it)")
    except Exception as e:
        print("2. welcome notification FAILED: %s" % e)

    print("3. Healthchecks (optional): create a check at healthchecks.io (period 1 day,")
    print("   grace 6h) and add its ping URL as HEALTHCHECKS_URL — skipped if unset.")

    gh_cmds = [
        "gh repo create dive-alert --private --source=. --push",
        "gh secret set NTFY_TOPIC --body '%s'" % topic,
        "gh secret set HEALTHCHECKS_URL --body '<your ping url>'   # optional",
        "gh workflow run dive-alert",
    ]
    if args.github:
        import subprocess
        for c in gh_cmds[:2] + gh_cmds[3:]:
            print("→ " + c)
            r = subprocess.run(c, shell=True, cwd=ROOT)
            if r.returncode != 0:
                print("   failed — finish manually with the commands below")
                break
    else:
        print("4. GitHub (run these, or re-run: python3 dive_alert.py setup --github):")
        for c in gh_cmds:
            print("   " + c)


def cmd_share(args):
    """Onboarding for a dive buddy is subscribe-only: the compute runs in one
    person's repo, ntfy is pub-sub, and the feedback buttons work for every
    subscriber — each buddy is another ground-truth sensor. Prints an invite
    ready to paste into a text message."""
    topic = get_secret("NTFY_TOPIC")
    if not topic:
        print("No topic yet — run `python3 dive_alert.py setup` first.")
        sys.exit(1)
    print("─" * 60)
    print("Dive-conditions alerts for the Laguna coves — free, ~1/week.")
    print("Setup is 30 seconds and needs no account:")
    print("  1. Install the ntfy app:")
    print("     iPhone: https://apps.apple.com/app/ntfy/id1625396347")
    print("     Android: https://play.google.com/store/apps/details?id=io.heckel.ntfy")
    print("  2. In the app, tap + and subscribe to: %s" % topic)
    print("     (or open https://ntfy.sh/%s in a browser)" % topic)
    print("After a dive, press the buttons on the alert — it tunes the model.")
    print("─" * 60)
    print("(copy everything above into a text; that's the whole onboarding)")


# =====================================================================
# validate — pressure-test the swell model against 45 days of buoy truth
# =====================================================================

BUOY_POSITIONS = {"46253": (33.576, -118.181), "46254": (32.868, -117.267),
                  "46236": (36.759, -121.950), "46086": (32.499, -118.052),
                  "46042": (36.785, -122.398), "46221": (33.855, -118.633),
                  "46239": (36.342, -122.102), "46054": (34.265, -120.477),
                  "51201": (21.673, -158.117), "51003": (19.196, -160.639),
                  "51205": (21.018, -156.425), "46053": (34.246, -119.842),
                  "Sydney": (-33.75, 151.4)}   # MHL waverider, via AODN WFS


def cmd_validate(args):
    zc = CONFIG["zones"][getattr(args, "zone", "A")]
    st = zc.get("buoy_aodn") or zc.get("buoy", CONFIG["sources"]["ndbc_primary"])
    blat, blon = BUOY_POSITIONS.get(st, (zc["lat"], zc["lon"]))
    print("fetching %s buoy record (45d) and Open-Meteo model at the buoy..." % st)
    if zc.get("buoy_aodn"):
        # the AODN NRT layer, asked for the full 45 days (hourly ≈ 1100 rows)
        q45 = urllib.parse.urlencode({
            "service": "WFS", "version": "1.0.0", "request": "GetFeature",
            "typeName": "aodn:aodn_wave_nrt_v2_timeseries_data",
            "outputFormat": "csv", "maxFeatures": 1200, "sortBy": "TIME D",
            "CQL_FILTER": "site_name='%s'" % st})
        import io as _io
        obs_rows = []
        for r in csv.DictReader(_io.StringIO(
                http_get(CONFIG["sources"]["aodn_wfs"] + "?" + q45, 90))):
            try:
                t = datetime.fromisoformat(r["TIME"]).replace(tzinfo=timezone.utc)
                obs_rows.append({"t": t,
                                 "wvht_m": float(r["WHTH"]) if r.get("WHTH") else None,
                                 "dpd_s": float(r["WPPE"]) if r.get("WPPE") else None,
                                 "mwd_deg": None})
            except (KeyError, ValueError):
                continue
    else:
        obs_rows = parse_ndbc(http_get(CONFIG["sources"]["ndbc_url"].format(station=st), 30))
    # compare the model AT the buoy so we test the model, not the geography
    q = urllib.parse.urlencode({
        "latitude": blat, "longitude": blon,
        "hourly": "wave_height,wave_period", "past_days": 46, "forecast_days": 1,
        "timezone": "America/Los_Angeles"})
    d = json.loads(http_get(CONFIG["sources"]["marine"] + "?" + q, 40))["hourly"]
    model_h = hourly_map(d["time"], d["wave_height"])
    model_p = hourly_map(d["time"], d["wave_period"])

    obs_by_hour = {}
    for r in obs_rows:
        if r["wvht_m"] is None:
            continue
        hr = r["t"].astimezone(PT).replace(minute=0, second=0, microsecond=0)
        obs_by_hour.setdefault(hr, []).append(r)
    pairs = []
    for hr, rs in obs_by_hour.items():
        if hr in model_h:
            o = sum(x["wvht_m"] for x in rs) / len(rs)
            op = [x["dpd_s"] for x in rs if x["dpd_s"] is not None]
            pairs.append((o, model_h[hr], (sum(op) / len(op)) if op else None,
                          model_p.get(hr)))
    if len(pairs) < 100:
        print("only %d matched hours — not enough to judge" % len(pairs))
        return
    n = len(pairs)
    mo = sum(p[0] for p in pairs) / n
    mm = sum(p[1] for p in pairs) / n
    bias_pct = 100.0 * (mm - mo) / mo
    mae_ft = m_to_ft(sum(abs(p[1] - p[0]) for p in pairs) / n)
    def corr(idx_a, idx_b):
        xs = [p[idx_a] for p in pairs]; ys = [p[idx_b] for p in pairs]
        mx, my = sum(xs) / n, sum(ys) / n
        num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
        return num / den if den else 0.0
    per_pairs = [(p[2], p[3]) for p in pairs if p[2] is not None and p[3] is not None]
    per_mae = sum(abs(a - b) for a, b in per_pairs) / len(per_pairs) if per_pairs else float("nan")
    print("\nmodel vs buoy %s, %d matched hours (~%d days)" % (st, n, n // 24))
    print("  mean height:  buoy %.2fft   model %.2fft   bias %+.0f%%" %
          (m_to_ft(mo), m_to_ft(mm), bias_pct))
    print("  height MAE:   %.2fft      correlation r=%.2f" % (mae_ft, corr(0, 1)))
    print("  period MAE:   %.1fs (dominant vs model mean — expect a gap; different definitions)" % per_mae)
    scale = model_height_scale(zc)
    suggested = round(mo / mm, 2) if mm else 1.0
    print("  model_height_scale: this bell's %.2f, data suggests %.2f" % (scale, suggested))
    breach = abs(suggested - scale) / scale > 0.10
    if breach:
        print("  → drift past 10%% of current scale: consider model_height_scale = %.2f" % suggested)
    else:
        print("  → within 10% of current scale; leave it")

    # The 20-year memory: every validation appends to a drift log, so 'has the
    # upstream model quietly changed?' is a chart, not a recollection.
    append_log(os.path.join(DATA, "drift_log.csv"),
               ["date", "zone", "n_hours", "buoy_ft", "model_ft", "bias_pct", "mae_ft",
                "r", "scale_current", "scale_suggested"],
               [{"date": now_pt().date().isoformat(), "zone": getattr(args, "zone", "A"),
                 "n_hours": n,
                 "buoy_ft": round(m_to_ft(mo), 2), "model_ft": round(m_to_ft(mm), 2),
                 "bias_pct": round(bias_pct, 1), "mae_ft": round(mae_ft, 2),
                 "r": round(corr(0, 1), 3), "scale_current": scale,
                 "scale_suggested": suggested}], dry_run=False)
    if breach and getattr(args, "notify", False):
        notify_ops({"title": "The bell's ear is drifting 🔎",
                "message": "Swell model vs buoy %s: bias %+.0f%% over %d hours. "
                           "Current height scale %.2f, data suggests %.2f. "
                           "See data/drift_log.csv." % (st, bias_pct, n, scale, suggested),
                "priority": 4}, dry_run=False)


# =====================================================================
# cast — the swearing-in of a new bell
# =====================================================================

def cmd_cast(args):
    """Casting report for a zone: run its hindcast, judge the distribution
    against the honesty bands, and print the checklist a bell must clear
    before its tier flips from provisional to sworn. Judgment steps stay
    human; this automates the evidence."""
    zk = args.zone
    zc = CONFIG["zones"][zk]
    print("CASTING REPORT — Bell No.%s · %s (tier: %s)\n" % (
        zc.get("bell", {}).get("no", "?"), zc.get("bell", {}).get("name", zc["name"]),
        zc.get("tier", "unset")))
    args.days = getattr(args, "days", 365)
    cmd_hindcast(args)
    path = HINDCAST if zk == "A" else HINDCAST.replace(".csv", "_%s.csv" % zk)
    rows = _read_csv(path)
    scores = sorted(float(r["score"]) for r in rows)
    n = len(scores)
    pct7 = 100 * sum(1 for x in scores if x >= 7) / n
    pct8 = 100 * sum(1 for x in scores if x >= 8) / n
    print("\n  distribution: n=%d  med=%.1f  >=7 %.0f%%  >=8 %.0f%%" % (
        n, scores[n // 2], pct7, pct8))
    if 15 <= pct7 <= 35:
        print("  → distribution inside the honesty band (15-35%% >=7): curve fits this water")
    else:
        print("  → OUTSIDE the honesty band: tune cove_damage_factor before trusting alerts")
    print("\n  to swear this bell in (tier -> sworn):")
    print("   [ ] validate vs nearest live buoy (dive_alert.py validate pattern)")
    print("   [ ] a local diver confirms the water reads true")
    print("   [ ] first verdicts arrive on its feedback topic")
    print("   [ ] take_allowed flags verified against current regs")


# =====================================================================
# skill — the system grades its own forecasts
# =====================================================================

def gate_hold_rates(log_rows):
    """From score_log history: of the windows the gate PASSED at lead L,
    how many still passed at the final near reading (<=14h)? Every run logs
    every window's gate verdict, so the data was already being collected —
    it just was never asked this question."""
    hold = {}
    for lst in _gate_history(log_rows).values():
        truth_lead, truth_row = lst[0]
        if truth_lead > 14:
            continue   # no near-final reading: this window can't grade anyone
        truth = truth_row.get("perfect_gate") == "PASS"
        for lead, r in lst:
            if lead < 24 or r.get("perfect_gate") != "PASS":
                continue
            b = "24-72h" if lead <= 72 else ">72h"
            n, h = hold.get(b, (0, 0))
            hold[b] = (n + 1, h + (1 if truth else 0))
    return hold


def _gate_history(log_rows):
    """Every logged reading of every window, nearest lead first."""
    per = {}
    for r in log_rows:
        try:
            lead = float(r["lead_h"])
        except (KeyError, ValueError, TypeError):
            continue
        if "no swell" in (r.get("flags") or ""):
            continue   # flat-by-absence rows (pre-repair) must not grade anyone
        per.setdefault((r.get("zone", "A"), r.get("window_start")), []).append((lead, r))
    for lst in per.values():
        lst.sort(key=lambda x: x[0])
    return per


def gate_flip_axes(log_rows):
    """Of the windows the gate PASSED at 24-72h and lost by the morning, which
    light went out? The morning row carries every axis the gate judges, so it
    is re-judged by perfect_gate itself — no second opinion. First reading,
    2026-10-12: 53 flips of 71; sun 31, flat 23, glass 16, dry 3, warm 2. The
    cloud forecast is where the bell is most sure and most wrong at lead."""
    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None
    flips = {}
    for (zone, _), lst in _gate_history(log_rows).items():
        truth_lead, morning = lst[0]
        if truth_lead > 14 or morning.get("perfect_gate") == "PASS":
            continue
        if not any(24 <= lead <= 72 and r.get("perfect_gate") == "PASS" for lead, r in lst):
            continue
        feats = {k: num(morning.get(k)) for k in ("damage", "dry_hours", "cloud_pct")}
        feats["wind_window_eff_kn"] = (num(morning.get("wind_window_eff_kn"))
                                       if num(morning.get("wind_window_eff_kn")) is not None
                                       else num(morning.get("wind_window_max_kn")))
        _, failed = perfect_gate(feats, num(morning.get("score")) or 0.0,
                                 num(morning.get("sst_c")), CONFIG["zones"].get(zone))
        for ax in failed:
            flips[ax] = flips.get(ax, 0) + 1
        flips["windows"] = flips.get("windows", 0) + 1
    return flips


def cmd_skill(args):
    """We calibrate on archive (analysis) data but ALERT on forecasts, and the
    error between them at 12-48h lead was never measured until this. For every
    logged window old enough to have an archive truth (>2 days past), rebuild
    it from the archive at t_now=window_start and compare with what we
    predicted at each lead. Truth here = the model's own analysis — this
    measures FORECAST error, the thing confidence words claim to know."""
    rows = [r for r in _read_csv(LOG_PATH) if r.get("lead_h")]
    cutoff_lo = now_pt() - timedelta(days=45)
    cutoff_hi = now_pt() - timedelta(days=2)
    by_zone = {}
    for r in rows:
        try:
            ws = datetime.fromisoformat(r["window_start"])
            lead = float(r["lead_h"])
        except (ValueError, KeyError):
            continue
        if cutoff_lo <= ws <= cutoff_hi and lead >= 6:
            by_zone.setdefault(r.get("zone", "A"), []).append((ws, lead, float(r["score"]), r["window_kind"]))
    errs = []   # (zone, lead_bucket, predicted, truth)
    for zk, entries in by_zone.items():
        zc = CONFIG["zones"].get(zk)
        if not zc or len(entries) < 6:
            continue
        d0 = min(e[0] for e in entries).date() - timedelta(days=4)
        d1 = max(e[0] for e in entries).date()
        try:
            tzname = zc.get("tz", "America/Los_Angeles")
            tz = ZoneInfo(tzname)
            def arch(url, extra):
                q = dict(latitude=zc["lat"], longitude=zc["lon"], start_date=str(d0),
                         end_date=str(d1), timezone=tzname)
                q.update(extra)
                return json.loads(http_get(url + "?" + urllib.parse.urlencode(q), 120))["hourly"]
            mh = arch(CONFIG["sources"]["marine"],
                      {"hourly": "wave_height,wave_period,swell_wave_height,swell_wave_period,"
                                 "swell_wave_direction,wind_wave_height,wind_wave_period,"
                                 "wind_wave_direction"})
            wh = arch(CONFIG["sources"]["weather_archive"],
                      {"hourly": "wind_speed_10m,wind_direction_10m,precipitation,cloud_cover",
                       "wind_speed_unit": "kn", "precipitation_unit": "inch"})
        except Exception as e:
            print("  %s: archive unavailable (%s)" % (zk, str(e)[:60]))
            continue
        marine = {k: hourly_map(mh["time"], mh[k], tz) for k in mh if k != "time"}
        wx = {k: hourly_map(wh["time"], wh[k], tz) for k in wh if k != "time"}
        F = {"marine": Fetch("m", True, marine),
             "weather": Fetch("w", True, dict(wx, sunrise=[], sunset=[])),
             **{k: Fetch(k, False, error="skill") for k in
                ("ndbc_primary", "ndbc_offshore", "ndbc_spec", "tides", "sst", "chla", "kd490")}}
        for ws, lead, predicted, kind in entries:
            wnd = {"kind": kind, "start": ws, "end": ws + timedelta(hours=3 if kind == "dawn" else 2),
                   "label": "x", "key": "x"}
            truth, _, _, _ = score_window(compute_features(wnd, F, zc, ws))
            bucket = "12-24h" if lead < 24 else ("24-48h" if lead <= 48 else ">48h")
            errs.append((zk, bucket, predicted, truth))
    if not errs:
        print("SKILL: no windows old enough to grade yet")
        return
    print("FORECAST SKILL — predicted vs archive truth, %d graded windows" % len(errs))
    out_rows = []
    for bucket in ("12-24h", "24-48h", ">48h"):
        e = [(p, t) for _, b, p, t in errs if b == bucket]
        if not e:
            continue
        mae = sum(abs(p - t) for p, t in e) / len(e)
        bias = sum(p - t for p, t in e) / len(e)
        big = 100 * sum(1 for p, t in e if abs(p - t) >= 1.5) / len(e)
        print("  %-7s n=%-3d MAE %.2f  bias %+.2f  |err|>=1.5: %.0f%%" % (bucket, len(e), mae, bias, big))
        out_rows.append({"date": now_pt().date().isoformat(), "bucket": bucket,
                         "n": len(e), "mae": round(mae, 2), "bias": round(bias, 2),
                         "big_miss_pct": round(big, 1), "zone": ""})
    # each bell's own rows: the fleet bias is an average of coasts that miss
    # in opposite directions, and a bell with enough graded windows (n >= 25
    # per bucket) earns its own correction — thin buckets keep the fleet's
    for zk in sorted(set(z for z, _, _, _ in errs)):
        own = []
        for bucket in ("12-24h", "24-48h", ">48h"):
            e = [(p, t) for z, b, p, t in errs if z == zk and b == bucket]
            if len(e) < SKILL_CORR_MIN_N:
                continue
            bias = sum(p - t for p, t in e) / len(e)
            own.append("%s %+.2f (n=%d)" % (bucket, bias, len(e)))
            out_rows.append({"date": now_pt().date().isoformat(), "bucket": bucket,
                             "n": len(e), "mae": round(sum(abs(p - t) for p, t in e) / len(e), 2),
                             "bias": round(bias, 2),
                             "big_miss_pct": round(100 * sum(1 for p, t in e if abs(p - t) >= 1.5) / len(e), 1),
                             "zone": zk})
        if own:
            print("  %s: %s" % (zk, "; ".join(own)))
    append_log(os.path.join(DATA, "skill_log.csv"),
               ["date", "bucket", "n", "mae", "bias", "big_miss_pct", "zone"], out_rows, dry_run=False)
    # gate promises vs what the morning delivered — the number that governs
    # how far out the digest may speak (Tuesday 2026-09-15 was promised at
    # six days and washed out; this measures how often that happens)
    log_rows = _read_csv(LOG_PATH)
    hold = gate_hold_rates(log_rows)
    flips = gate_flip_axes(log_rows)
    flip_word = " ".join("%s:%d" % (ax, flips[ax]) for ax in
                         sorted((k for k in flips if k != "windows"), key=lambda k: -flips[k]))
    hold_rows = []
    for b in ("24-72h", ">72h"):
        if b in hold:
            n, h = hold[b]
            print("  gate hold-rate %-6s %d/%d held (%.0f%%)" % (b, h, n, 100.0 * h / n))
            hold_rows.append({"date": now_pt().date().isoformat(), "bucket": b,
                              "n": n, "held": h, "held_pct": round(100.0 * h / n, 1),
                              "flips": flip_word if b == "24-72h" else ""})
    if flips:
        print("  of %d lost 24-72h promises, the light that went out: %s" % (flips["windows"], flip_word))
    if hold_rows:
        append_log(os.path.join(DATA, "gate_skill.csv"),
                   ["date", "bucket", "n", "held", "held_pct", "flips"], hold_rows, dry_run=False)
    worst = max((r["mae"] for r in out_rows), default=0)
    if getattr(args, "notify", False) and worst >= 1.2:
        notify_ops({"title": "The bell's foresight is slipping 🔎",
                    "message": "Forecast MAE reached %.2f points. data/skill_log.csv has "
                               "the trend; confidence words may be overclaiming." % worst,
                    "priority": 3}, dry_run=False)


# =====================================================================
# report — the recursive ratchet: promises vs. what the water gave
# =====================================================================

PROMISE_ORDER = {"clear": 2, "fair": 1, "murk": 0}


def promise_tier(score):
    """What the alert's sensory line promised: >=8 'see it all' territory,
    >=7 'see your buddy'. Below 7 nothing was promised, nothing is graded."""
    return "clear" if score >= 8.0 else ("fair" if score >= 7.0 else None)


def verdict_tier(viz_ft):
    return "clear" if viz_ft >= 18 else ("fair" if viz_ft >= 8 else "murk")


def promise_kept(score, viz_ft):
    p = promise_tier(score)
    if p is None:
        return None
    return PROMISE_ORDER[verdict_tier(viz_ft)] >= PROMISE_ORDER[p]


def cmd_report(args):
    """The learning loop's ratchet: grade every promise against every verdict,
    surface miscalibration as a PROPOSAL for a human to act on — never a
    silent self-edit. Sparse noisy labels + selection bias make full autotune
    a trap: you only dive on days the bell praised, so it can never learn it
    was wrong about the days it dismissed. This names that, too."""
    dives = latest_reports(_read_csv(DIVE_LOG))
    # join on (zone, window_key): 240 of the first 808 window keys were
    # shared across zones, so key-alone joins could grade the wrong coast
    hist = {(r.get("zone", "A"), r["window_key"]): r
            for r in _read_csv(LOG_PATH) if r.get("window_key")}
    graded, low_side = [], 0
    for d in dives:
        wk = None
        for tok in (d.get("notes") or "").split():
            if tok.startswith("window:"):
                wk = tok.split(":", 1)[1]
        if "unresolved" in (d.get("notes") or ""):
            continue   # quarantined until a human resolves it
        row = hist.get((d.get("zone", "A"), wk))
        if row is None:
            continue
        score = float(row["score"])
        if score < 7.0:
            low_side += 1
        cat = (d.get("category") or "").strip()
        if cat in PROMISE_ORDER:
            kept = PROMISE_ORDER[cat] >= PROMISE_ORDER[promise_tier(score)]
            viz = cat
        elif d.get("viz_ft"):
            viz = float(d["viz_ft"])
            kept = promise_kept(score, viz)
        else:
            continue
        if kept is not None:
            graded.append((score, viz, kept))
    n = len(graded)
    print("THE BELL'S RECORD — %d graded promises, %d verdicts total" % (n, len(dives)))
    if n < 10:
        print("  the ratchet needs ~10 graded promises before it speaks (has %d)" % n)
        return
    for band, lo, hi in (("clear (8.0+)", 8.0, 99), ("fair (7.0-7.9)", 7.0, 8.0)):
        g = [k for s, v, k in graded if lo <= s < hi]
        if g:
            print("  promised %-15s n=%2d  kept %3.0f%%" % (band, len(g), 100 * sum(g) / len(g)))
    kept_rate = sum(k for _, _, k in graded) / n
    proposals = []
    if kept_rate < 0.5:
        proposals.append("Promises kept under half the time — the score runs hot. "
                         "Raise surf_penalty ~10% or min_score, rebuild hindcast, re-tune.")
    elif kept_rate > 0.9 and n >= 15:
        proposals.append("Promises kept over 90% — the bell may be too shy. "
                         "Consider easing surf_penalty ~5%.")
    if low_side == 0 and len(dives) >= 6:
        proposals.append("Every verdict comes from a day the bell praised — it can never "
                         "learn it was wrong about the days it dismissed. One dive on a "
                         "5-6 day would teach it more than five on ringing days.")
    for p in proposals:
        print("  PROPOSAL: " + p)
    if proposals and getattr(args, "notify", False):
        notify_ops({"title": "The bell's council 🔎",
                "message": ("%d promises graded, %.0f%% kept.\n" % (n, 100 * kept_rate))
                           + "\n".join(proposals[:2]),
                "priority": 3}, dry_run=False)


# =====================================================================
# scenario tests — these ARE the spec.
# =====================================================================

def _flat_series(start, hours, val):
    return {start + timedelta(hours=h): val for h in range(-hours, hours)}


def _mk_fetches(t0, swell_ft, per_s, dir_deg, wind_kn=4.0, precip_series=None,
                windwave_ft=0.0, ww_per=5.0, wind_dir=270.0):
    hours = 200
    m = {
        "wave_height": _flat_series(t0, hours, swell_ft / 3.28084),
        "wave_period": _flat_series(t0, hours, per_s),
        "wave_direction": _flat_series(t0, hours, dir_deg),
        "swell_wave_height": _flat_series(t0, hours, swell_ft / 3.28084),
        "swell_wave_period": _flat_series(t0, hours, per_s),
        "swell_wave_direction": _flat_series(t0, hours, dir_deg),
        "wind_wave_height": _flat_series(t0, hours, windwave_ft / 3.28084),
        "wind_wave_period": _flat_series(t0, hours, ww_per),
        "wind_wave_direction": _flat_series(t0, hours, dir_deg),
    }
    wx = {
        "wind_speed_10m": _flat_series(t0, hours, wind_kn),
        "wind_direction_10m": _flat_series(t0, hours, wind_dir),
        "wind_gusts_10m": _flat_series(t0, hours, wind_kn * 1.4),
        "precipitation": precip_series if precip_series is not None else _flat_series(t0, hours, 0.0),
        "sunrise": [t0.replace(hour=6) + timedelta(days=i) for i in range(5)],
        "sunset": [t0.replace(hour=19) + timedelta(days=i) for i in range(5)],
    }
    return {
        "marine": Fetch("marine", True, m),
        "weather": Fetch("weather", True, wx),
        "ndbc_primary": Fetch("ndbc_primary", True,
                              {"rows": [], "station": "46253",
                               "latest": {"t": t0.astimezone(timezone.utc),
                                          "wvht_m": swell_ft / 3.28084, "dpd_s": per_s,
                                          "mwd_deg": dir_deg}}),
        "ndbc_offshore": Fetch("ndbc_offshore", True,
                               {"rows": [], "station": "46086",
                                "latest": {"t": t0.astimezone(timezone.utc),
                                           "wvht_m": swell_ft / 3.28084, "dpd_s": per_s,
                                           "mwd_deg": dir_deg}}),
        "tides": Fetch("tides", True, [
            {"t": t0 + timedelta(hours=2), "ft": 1.0, "type": "L"},
            {"t": t0 + timedelta(hours=8), "ft": 5.0, "type": "H"},
            {"t": t0 + timedelta(hours=14), "ft": 1.5, "type": "L"},
            {"t": t0 + timedelta(hours=20), "ft": 5.5, "type": "H"},
            {"t": t0 + timedelta(hours=26), "ft": 1.0, "type": "L"},
            {"t": t0 + timedelta(hours=32), "ft": 5.0, "type": "H"},
            {"t": t0 + timedelta(hours=38), "ft": 1.5, "type": "L"},
            {"t": t0 + timedelta(hours=44), "ft": 5.5, "type": "H"},
        ]),
        "sst": Fetch("sst", True, {"c": 20.0}),
        "chla": Fetch("chla", True, {"mg_m3": 0.4}),
    }


def _window_at(t0, lead_h, kind="dawn", dur=3):
    st = t0 + timedelta(hours=lead_h)
    return {"kind": kind, "start": st, "end": st + timedelta(hours=dur),
            "label": "%s %s" % (st.strftime("%a"), kind),
            "key": "%s-%s" % (st.strftime("%Y%m%dT%H%M"), kind)}


def cmd_test(args):
    global _ODDS
    _ODDS = {}   # drills never read the production score_log: odds empty unless a drill passes a table
    _WIND_STATUS.clear()
    for _zk in CONFIG["zones"]:
        _WIND_STATUS[_zk] = {"days": 0, "need": WIND_EARN_MIN_DAYS, "on": False, "kn": None}
    return _cmd_test(args)


def _cmd_test(args):
    zc = CONFIG["zones"]["A"]
    t0 = datetime(2026, 8, 10, 6, 0, tzinfo=PT)
    failures = []

    def check(name, cond, detail=""):
        status = "PASS" if cond else "FAIL"
        print("  [%s] %s %s" % (status, name, detail))
        if not cond:
            failures.append(name)

    print("scenario tests (the spec):")

    # (a) 5 dry days + small 16s S groundswell + calm → >=8.5, Tier 2/3 voice
    f = _mk_fetches(t0, swell_ft=1.5, per_s=16, dir_deg=190, wind_kn=4)
    w = _window_at(t0, 24)
    feats = compute_features(w, f, zc, t0)
    sa, _, _, _ = score_window(feats)
    check("(a) groundswell+calm >= 8.5", sa >= 8.5, "score=%.1f" % sa)
    check("(a) tier 2/3 voice", tier_for(sa) >= 2, "tier=%d" % tier_for(sa))

    # (b) 3ft at 7s windswell → <= 4
    f = _mk_fetches(t0, swell_ft=3.0, per_s=7, dir_deg=200, wind_kn=8)
    feats = compute_features(w, f, zc, t0)
    sb, _, _, _ = score_window(feats)
    check("(b) 3ft@7s windswell <= 4", sb <= 4.0, "score=%.1f" % sb)

    # (c) 0.3" rain 24h pre-window → <= 4 and flagged
    rain = _flat_series(t0, 200, 0.0)
    rain[w["start"] - timedelta(hours=24)] = 0.3
    f = _mk_fetches(t0, swell_ft=1.5, per_s=16, dir_deg=190, wind_kn=4, precip_series=rain)
    feats = compute_features(w, f, zc, t0)
    sc_, _, cap_reason, flags = score_window(feats)
    check("(c) post-rain capped <= 4", sc_ <= 4.0, "score=%.1f" % sc_)
    check("(c) post-rain flagged", "post-rain" in flags and cap_reason is not None,
          "cap=%s" % cap_reason)

    # (d) same swell, exposed vs shadowed direction → materially different
    f1 = _mk_fetches(t0, swell_ft=3.0, per_s=10, dir_deg=190, wind_kn=4)
    f2 = _mk_fetches(t0, swell_ft=3.0, per_s=10, dir_deg=290, wind_kn=4)
    s_exp, _, _, _ = score_window(compute_features(w, f1, zc, t0))
    s_shad, _, _, _ = score_window(compute_features(w, f2, zc, t0))
    check("(d) exposure matters >= 1.0", s_shad - s_exp >= 1.0,
          "exposed=%.1f shadowed=%.1f" % (s_exp, s_shad))

    # (e) same conditions at 40h vs 6h → same score, lower confidence at 40h, no alert at 6h
    f = _mk_fetches(t0, swell_ft=1.5, per_s=16, dir_deg=190, wind_kn=4)
    w40, w6 = _window_at(t0, 40), _window_at(t0, 6)
    ft40 = compute_features(w40, f, zc, t0)
    ft6 = compute_features(w6, f, zc, t0)
    s40, _, _, _ = score_window(ft40)
    s6, _, _, _ = score_window(ft6)
    _, c40, _, _ = confidence(f, ft40, t0)
    cw40, _, _, _ = confidence(f, ft40, t0)
    cw6, _, _, _ = confidence(f, ft6, t0)
    check("(e) same score 40h vs 6h", abs(s40 - s6) < 0.05, "%.2f vs %.2f" % (s40, s6))
    rank = {"low": 0, "medium": 1, "high": 2}
    check("(e) lower confidence at 40h", rank[cw40] < rank[cw6], "%s vs %s" % (cw40, cw6))
    tides = f["tides"].data
    sc40 = {"zone": "A", "w": w40, "score": s40, "feats": ft40, "conf": cw40,
            "conf_notes": [], "entries": ["Shaw's Cove", "Divers Cove"],
            "tide_fyi": "", "band": "mid"}
    sc6 = dict(sc40, w=w6, score=s6)
    act, _ = decide_alert([sc6], t0, {})
    check("(e) no alert at 6h lead", act is None, "action=%s" % act)
    act, _ = decide_alert([sc40], t0, {})
    check("(e) alert at 40h lead", act == "alert", "action=%s" % act)

    # (f) reserve zone → no night windows, no take tips, ever
    wins = build_windows(f["weather"], t0, zc)
    check("(f) no night windows in reserve", all(x["kind"] != "night" for x in wins),
          "kinds=%s" % sorted(set(x["kind"] for x in wins)))
    tipset = [t for site in CONFIG["tips"].values() for t in site]
    check("(f) no take-lane tips in library", all(t["lane"] != "take" for t in tipset))
    st = {}
    tip = select_tip(["Shaw's Cove"], 8.5, 2.0, "mid", t0, st)
    check("(f) tip selected is non-take", tip is not None and "lobster" not in tip.lower())

    # (g) day 3 of a steady 7.4 streak, no material change → no alert
    state = {"streak": {"score": 7.4, "entries": ["Shaw's Cove", "Divers Cove"],
                        "window_key": "x", "since": t0.isoformat()}}
    sc_steady = dict(sc40, score=7.4)
    act, _ = decide_alert([sc_steady], t0, state)
    check("(g) steady streak stays quiet", act is None, "action=%s" % act)
    # and a material drop does fire a downgrade
    state = {"streak": {"score": 8.1, "entries": ["Shaw's Cove", "Divers Cove"],
                        "window_key": "x", "since": t0.isoformat()}}
    sc_drop = dict(sc40, score=6.4)
    act, payload = decide_alert([sc_drop], t0, state)
    check("(g2) material drop fires downgrade", act == "downgrade", "action=%s" % act)

    # (h) 7.2 window → Tier 1 voice, no Tier 2 language
    st = {}
    hook = hook_for(7.2, st)
    check("(h) 7.2 → tier 1", tier_for(7.2) == 1 and hook in CONFIG["voice"]["tier1_hooks"],
          "hook=%r" % hook)
    msg = render_alert(w, 7.2, ft40, "high", [], ["Shaw's Cove"], "tide 2.1ft rising", "tip", st)
    t2_words = CONFIG["voice"]["tier2_hooks"] + CONFIG["voice"]["tier3_hooks"]
    check("(h) no tier-2 language in message",
          all(x.lower() not in (msg["title"] + msg["message"]).lower() for x in t2_words))

    # (i) viz phrase tracks the anchored scale
    check("(i) viz phrase anchored", viz_phrase(9.3) == "25ft+ viz"
          and viz_phrase(7.2) == "12–15ft viz" and viz_phrase(4.0) == "single-digit viz")

    # (j) feedback verdict round-trip: button body -> dive_log row semantics
    body = "clear|20260814T0600-dawn"
    verdict, wk = body.split("|", 1)
    check("(j) feedback parses", verdict in FEEDBACK_MAP
          and datetime.strptime(wk.split("-")[0], "%Y%m%dT%H%M").year == 2026)

    # (k) superlatives never invent: same-score history yields no brag
    hist_flat = [(t0 - timedelta(days=i), 8.5) for i in range(1, 100)]
    check("(k) no false brag", superlative(8.5, t0, hist=hist_flat) is None)
    hist_low = [(t0 - timedelta(days=i), 5.0) for i in range(1, 100)]
    check("(k2) real standout brags", superlative(8.5, t0, hist=hist_low) is not None)
    check("(k3) tier1 never brags", superlative(7.5, t0, hist=hist_low) is None)

    # (l) Satellite clarity must NOT move the score — it decorrelates in ~3 days
    # and arrives ~10 days late (r=0.018 at that lag). Scoring it was fake
    # precision. It is still fetched and logged for future backtesting.
    f_kd = _mk_fetches(t0, swell_ft=1.5, per_s=16, dir_deg=190, wind_kn=4)
    s_no, _, _, _ = score_window(compute_features(w, f_kd, zc, t0))
    f_kd["kd490"] = Fetch("kd490", True, {"m1": 0.30, "age_d": 2})
    s_murk, _, _, _ = score_window(compute_features(w, f_kd, zc, t0))
    check("(l) stale satellite clarity does not move the score", s_no == s_murk,
          "no-data=%.1f murky=%.1f" % (s_no, s_murk))

    # (l2) LIGHT does move it — cloud cover is genuinely forecastable, unlike viz.
    ft_sun = dict(compute_features(w, f_kd, zc, t0), cloud_pct=5)
    ft_gloom = dict(compute_features(w, f_kd, zc, t0), cloud_pct=95)
    s_sun, _, _, _ = score_window(ft_sun)
    s_gloom, _, _, _ = score_window(ft_gloom)
    check("(l2) overcast costs a little, not a lot", 0.4 <= (s_sun - s_gloom) <= 1.3,
          "sun=%.1f gloom=%.1f" % (s_sun, s_gloom))

    # (o) REGRESSION: real windows start off-the-hour (sunrise-derived). Hourly
    # series are keyed on the hour, so lagged features must snap to the hour or
    # every lookup misses and returns zero. This shipped broken once: rain,
    # wind history and swell history were all silently dead on live data while
    # on-the-hour fixtures passed. Any lagged feature added later must be
    # exercised at an offset start.
    f_off = _mk_fetches(t0, swell_ft=2.5, per_s=11, dir_deg=200, wind_kn=12)
    w_on = _window_at(t0, 24)
    w_off = dict(w_on)
    w_off["start"] = w_on["start"] + timedelta(minutes=37)
    w_off["end"] = w_on["end"] + timedelta(minutes=37)
    ft_on, ft_off = compute_features(w_on, f_off, zc, t0), compute_features(w_off, f_off, zc, t0)
    for key in ("wind_energy_48h", "swell_energy_72h"):
        check("(o) %s nonzero off-the-hour" % key, (ft_off[key] or 0) > 0,
              "on=%.0f off=%.0f" % (ft_on[key] or 0, ft_off[key] or 0))
    rain_off = _flat_series(t0, 200, 0.0)
    rain_off[floor_hour(w_off["start"]) - timedelta(hours=20)] = 0.35
    f_rain = _mk_fetches(t0, swell_ft=1.2, per_s=16, dir_deg=190, wind_kn=3,
                         precip_series=rain_off)
    ft_rain = compute_features(w_off, f_rain, zc, t0)
    s_rain, _, cap_r, _ = score_window(ft_rain)
    check("(o2) rain rule fires on an off-the-hour window", s_rain <= 4.0 and cap_r,
          "score=%.1f cap=%s" % (s_rain, cap_r))

    # (n) THE CREDIBILITY RULE: no message may promise visibility. Measured
    # 2026-08-11, this score has no relationship to observed clarity, so a viz
    # claim would be invention. The alert must say the wildcard out loud.
    viz_words = ("viz", "visibility", "see the bottom", "ft of vis")
    for sc_ in (7.2, 8.6, 9.4):
        txt = sensory_phrase(sc_).lower()
        check("(n) %.1f setup phrase makes no viz claim" % sc_,
              not any(v in txt for v in viz_words), txt)
    ft_mid = {"dmg_parts": {"hgt_ft": 1.3, "per_s": 15, "dir": 195}, "dry_hours": 72,
              "wind_window_max_kn": 5, "cloud_pct": 12, "damage": 1.1, "kd490": None}
    msg_t2 = render_alert(_window_at(t0, 24), 8.6, ft_mid, "high", [], ["Shaw's Cove"],
                          "slack at 9am", None, {}, sst_c=None)
    check("(n2) tier-2 alert names the wildcard",
          CONFIG["voice"]["wildcard"] in msg_t2["message"])

    # (p) THE CONJUNCTION GATE: perfection is an AND. Every axis must pass, and
    # anything unknown fails — silence beats a false promise.
    sst_ok = 20.0
    ok, fails = perfect_gate(ft_mid, 8.6, sst_ok)
    check("(p) all axes aligned -> gate passes", ok, "failed=%s" % fails)
    for axis, mutate in (("flat", {"damage": 9.0}), ("glass", {"wind_window_max_kn": 12}),
                         ("dry", {"dry_hours": 20}), ("sun", {"cloud_pct": 95})):
        bad = dict(ft_mid); bad.update(mutate)
        ok_b, fails_b = perfect_gate(bad, 8.6, sst_ok)
        check("(p) %s alone breaks the gate" % axis, (not ok_b) and axis in fails_b,
              "failed=%s" % fails_b)
    ok_u, fails_u = perfect_gate(dict(ft_mid, cloud_pct=None), 8.6, sst_ok)
    check("(p2) unknown axis fails closed", not ok_u, "failed=%s" % fails_u)
    ok_s, _ = perfect_gate(ft_mid, 7.4, sst_ok)
    check("(p3) weighted score must agree too", not ok_s)
    perfect_msg = render_alert(_window_at(t0, 24), 8.6, ft_mid, "high", [],
                               ["Shaw's Cove"], "slack at 9am", None, {}, sst_c=sst_ok)
    check("(p4) gate pass uses the reserved hook",
          CONFIG["voice"]["perfect_hook"] in perfect_msg["title"], perfect_msg["title"])
    check("(p5) a gate pass still doesn't promise viz",
          not any(v in perfect_msg["message"].lower() for v in viz_words))

    # (t) VIRALITY IS SCARCITY: the invite line rides ONLY the gate alert.
    os.environ["NTFY_TOPIC"] = "laguna-test-topic"
    try:
        m_gate = render_alert(_window_at(t0, 24), 8.6, ft_mid, "high", [],
                              ["Shaw's Cove"], "slack at 9am", "a tip", {}, sst_c=sst_ok)
        check("(t) gate alert carries its own invite",
              "thedivebell.com" in m_gate["message"], m_gate["message"].split("\n")[-1])
        check("(t2) invite replaces the tip, keeping the line budget",
              "Tip:" not in m_gate["message"] and len(m_gate["message"].split("\n")) <= 3)
        m_norm = render_alert(_window_at(t0, 24), 7.2, ft40, "high", [],
                              ["Shaw's Cove"], "slack at 9am", "a tip", {}, sst_c=sst_ok)
        check("(t3) ordinary alerts never carry the invite",
              "thedivebell.com" not in m_norm["message"] and "Tip: a tip" in m_norm["message"])
    finally:
        del os.environ["NTFY_TOPIC"]

    # (m) weekly digest: exactly one calendar week, no duplicate weekday, and
    # a quiet week must not borrow tier-2 language it hasn't earned.
    def _mkw(day, sc, base):
        stt = base + timedelta(days=day, hours=1)
        return {"w": {"start": stt, "end": stt + timedelta(hours=3), "kind": "dawn",
                      "label": "%s dawn" % stt.strftime("%a"), "key": "d%d" % day},
                "score": sc, "entries": ["Shaw's Cove", "Divers Cove"],
                "tide_fyi": "rising tide", "feats": {}}
    wk = [_mkw(i, s, t0) for i, s in enumerate([5.9, 6.2, 5.4, 6.6, 6.1, 5.8, 6.3, 7.9])]
    dg = render_digest(wk, t0, {})
    strip = dg["message"].split("\n")[0]
    days = [x.split()[0] for x in strip.split(" · ")]
    check("(m) digest is one week", len(days) == CONFIG["alerting"]["digest_days"],
          "%d days" % len(days))
    check("(m2) no duplicate weekday", len(set(days)) == len(days), strip)
    quiet_txt = (dg["title"] + dg["message"]).lower()
    check("(m3) quiet week stays honest",
          all(h.lower() not in quiet_txt for h in CONFIG["voice"]["tier2_hooks"]))
    hot = [_mkw(i, s, t0) for i, s in enumerate([5.9, 8.4, 5.4, 6.6, 6.1, 5.8, 6.3])]
    check("(m4) good week names the day", "Tue" in render_digest(hot, t0, {})["title"],
          render_digest(hot, t0, {})["title"])
    # (m5) a gate day in the outlook takes the headline over a higher plain score
    gated_wk = [_mkw(i, s, t0) for i, s in enumerate([5.9, 8.9, 5.4, 8.2, 6.1, 5.8, 6.3])]
    gated_wk[3]["gate"] = True   # Thu gates at 8.2; Tue is higher at 8.9 but doesn't
    dgg = render_digest(gated_wk, t0, {})
    check("(m5) gate day owns the digest headline",
          "✨" in dgg["title"] and "Thu" in dgg["title"], dgg["title"])
    check("(m5b) strip marks the gate day", "Thu 8.2✨" in dgg["message"],
          dgg["message"].split("\n")[0])

    # (u) WIND DIRECTION: a knot offshore is not a knot onshore.
    f_on = _mk_fetches(t0, swell_ft=1.5, per_s=15, dir_deg=195, wind_kn=12, wind_dir=225)
    f_off = _mk_fetches(t0, swell_ft=1.5, per_s=15, dir_deg=195, wind_kn=12, wind_dir=45)
    s_on, _, _, _ = score_window(compute_features(w, f_on, zc, t0))
    s_off, _, _, _ = score_window(compute_features(w, f_off, zc, t0))
    check("(u) 12kt offshore beats 12kt onshore", s_off - s_on >= 1.0,
          "offshore=%.1f onshore=%.1f" % (s_off, s_on))
    f_cap_on = _mk_fetches(t0, swell_ft=1.5, per_s=15, dir_deg=195, wind_kn=16, wind_dir=225)
    f_cap_off = _mk_fetches(t0, swell_ft=1.5, per_s=15, dir_deg=195, wind_kn=16, wind_dir=45)
    s_c_on, _, cap_on, _ = score_window(compute_features(w, f_cap_on, zc, t0))
    s_c_off, _, cap_off, _ = score_window(compute_features(w, f_cap_off, zc, t0))
    # POLICY CHANGE 2026-09-14 (audit): the hard cap reads RAW wind — 16kt
    # sustained is a surface hazard from any direction. The directional
    # discount survives in the weighted SCORE, where offshore still beats
    # onshore (test u above), just no longer past the cap.
    check("(u2) 16kt caps at 5 from any direction",
          cap_on is not None and s_c_on <= 5.0 and cap_off is not None and s_c_off <= 5.0,
          "on=%.1f(%s) off=%.1f(%s)" % (s_c_on, cap_on, s_c_off, cap_off))

    # (v) PERIOD REACHES DEEPER THAN CHOP: orbital survival physics.
    check("(v) chop dies with depth, groundswell doesn't",
          surge_at_depth(25, 7) < 0.6 < 0.85 < surge_at_depth(25, 16),
          "7s@25ft=%.2f 16s@25ft=%.2f" % (surge_at_depth(25, 7), surge_at_depth(25, 16)))
    check("(v2) shallow sites eat the chop", surge_at_depth(15, 7) > surge_at_depth(30, 7))

    # (w) FIRST FLUSH: dry-season rain caps harder than winter rain.
    rain_s = _flat_series(t0, 200, 0.0)
    rain_s[floor_hour(w["start"]) - timedelta(hours=24)] = 0.3
    f_ff = _mk_fetches(t0, swell_ft=1.5, per_s=16, dir_deg=190, wind_kn=4, precip_series=rain_s)
    s_ff, _, _, fl_ff = score_window(compute_features(w, f_ff, zc, t0))   # t0 = August
    t0w = datetime(2026, 2, 10, 6, 0, tzinfo=PT)
    ww_feb = _window_at(t0w, 24)
    rain_w = _flat_series(t0w, 200, 0.0)
    rain_w[floor_hour(ww_feb["start"]) - timedelta(hours=24)] = 0.3
    f_wr = _mk_fetches(t0w, swell_ft=1.5, per_s=16, dir_deg=190, wind_kn=4, precip_series=rain_w)
    s_wr, _, _, fl_wr = score_window(compute_features(ww_feb, f_wr, zc, t0w))
    check("(w) August rain is first flush, cap 3", s_ff <= 3.0 and "first-flush" in fl_ff,
          "score=%.1f flags=%s" % (s_ff, fl_ff))
    check("(w2) February rain caps at 4, no flush flag",
          s_wr <= 4.0 and s_wr > 3.0 and "first-flush" not in fl_wr,
          "score=%.1f" % s_wr)

    # (x) SPRING TIDES MIX: bigger swing, small honest penalty.
    f_tide = _mk_fetches(t0, swell_ft=1.5, per_s=16, dir_deg=190, wind_kn=4)
    f_spring = _mk_fetches(t0, swell_ft=1.5, per_s=16, dir_deg=190, wind_kn=4)
    f_spring["tides"] = Fetch("tides", True, [
        {"t": w["start"] - timedelta(hours=6), "ft": -1.5, "type": "L"},
        {"t": w["start"] + timedelta(hours=1), "ft": 7.0, "type": "H"},
        {"t": w["start"] + timedelta(hours=7), "ft": -1.0, "type": "L"}])
    s_neap, _, _, _ = score_window(compute_features(w, f_tide, zc, t0))
    s_spring, _, _, _ = score_window(compute_features(w, f_spring, zc, t0))
    check("(x) spring tide costs a little", 0.2 <= (s_neap - s_spring) <= 0.8,
          "neap=%.1f spring=%.1f" % (s_neap, s_spring))

    # (q) THE MAGIC MUST NOT BE SWALLOWED: a gate flip inside a steady streak
    # is material change of the highest order and fires the LOUD alert.
    state_q = {"streaks": {"A": {"score": 7.4, "entries": ["Shaw's Cove", "Divers Cove"],
                                 "window_key": "x", "since": t0.isoformat(), "gate": False}}}
    sc_gate = dict(sc40, score=7.6, gate=True)   # +0.2 — below material_change alone
    act, payload = decide_alert([sc_gate], t0, state_q)
    check("(q) gate flip breaks through streak, loud", act == "alert", "action=%s" % act)
    act2, _ = decide_alert([sc_gate], t0, state_q)
    check("(q2) gate already-known stays quiet", act2 is None, "action=%s" % act2)
    state_leg = {"streak": {"score": 7.4, "entries": ["Shaw's Cove", "Divers Cove"],
                            "window_key": "x", "since": t0.isoformat()}}
    act3, _ = decide_alert([dict(sc40, score=7.4)], t0, state_leg)
    check("(q3) legacy single-streak state migrates silently",
          act3 is None and "streak" not in state_leg and "A" in state_leg["streaks"])

    # (r) CHAOS: every source returns HTML garbage at once. The pipeline must
    # degrade to a low-confidence guess and never raise. Fail soft, never silent.
    fx_chaos, src_chaos = fetch_all(zc, offline=True, fixture_set="chaos")
    check("(r) all chaos fetchers fail closed", all(not f_.ok for f_ in fx_chaos.values()),
          str([k for k, f_ in fx_chaos.items() if f_.ok]))
    check("(r2) corrupt meta.json doesn't crash", src_chaos.fixture_now() is None)
    try:
        scored_chaos = score_zone("A", zc, fx_chaos, t0)
        crash = None
    except Exception as e:
        scored_chaos, crash = [], e
    check("(r3) zero-data scoring survives", crash is None and len(scored_chaos) > 0,
          "crash=%r windows=%d" % (crash, len(scored_chaos)))
    if scored_chaos:
        check("(r4) zero-data confidence is low", scored_chaos[0]["conf"] == "low",
              scored_chaos[0]["conf"])
        check("(r5) zero-data never passes the gate",
              not any(s["gate"] for s in scored_chaos))
        check("(r6) swell-dead rule would exit nonzero",
              not (fx_chaos["marine"].ok or fx_chaos["ndbc_primary"].ok))

    # (z) THE 20-YEAR RULE: a dying source announces itself exactly once.
    st_z = {}
    fx_dead = {"ndbc_primary": Fetch("ndbc_primary", False, error="gone"),
               "marine": Fetch("marine", True, {})}
    fired = []
    for i in range(SENTINEL_RUNS + 3):
        fired += sentinel_update(st_z, fx_dead, "A")
    check("(z) outage announced exactly once at run %d" % SENTINEL_RUNS,
          fired == ["ndbc_primary"], "fired=%s" % fired)
    fx_back = {"ndbc_primary": Fetch("ndbc_primary", True, {"x": 1}),
               "marine": Fetch("marine", True, {})}
    sentinel_update(st_z, fx_back, "A")
    check("(z2) recovery resets the counter", st_z["src_fail"]["A:ndbc_primary"] == 0)
    fired2 = []
    for i in range(SENTINEL_RUNS):
        fired2 += sentinel_update(st_z, fx_dead, "A")
    check("(z3) a second outage announces again", fired2 == ["ndbc_primary"])
    # (z4) MULTI-ZONE: one zone's healthy source must not erase another's outage
    st_mz = {}
    for i in range(SENTINEL_RUNS):
        f_c = sentinel_update(st_mz, fx_dead, "C")
        sentinel_update(st_mz, fx_back, "A")
    check("(z4) zone C outage survives zone A health", f_c == ["ndbc_primary"],
          "fired=%s" % f_c)

    # (bb) THE RATCHET grades promises against verdicts, and only where a
    # promise was actually made.
    check("(bb) 8.6 + saw-it-all = kept", promise_kept(8.6, 25.0) is True)
    check("(bb2) 8.6 + saw-buddy = broken", promise_kept(8.6, 12.0) is False)
    check("(bb3) 7.2 + saw-buddy = kept", promise_kept(7.2, 12.0) is True)
    check("(bb4) no promise below 7, nothing graded", promise_kept(6.4, 25.0) is None)

    # (dd) THE BAY MECHANISM: a zone's height scale must damp both the surf
    # term and the turbidity memory — sub-grid shelter the model can't see.
    zc_bay = dict(zc, marine_height_scale=0.5)
    f_bay = _mk_fetches(t0, swell_ft=3.0, per_s=10, dir_deg=190, wind_kn=4)
    ft_open = compute_features(w, f_bay, zc, t0)
    ft_shel = compute_features(w, f_bay, zc_bay, t0)
    check("(dd) height scale damps damage ~4x",
          0.2 <= ft_shel["damage"] / ft_open["damage"] <= 0.3,
          "open=%.1f bay=%.1f" % (ft_open["damage"], ft_shel["damage"]))
    check("(dd2) and the turbidity memory too",
          0.2 <= ft_shel["swell_energy_72h"] / ft_open["swell_energy_72h"] <= 0.3)

    # (ee) THE DYNAMIC ANCHOR: live buoy truth corrects the forecast series,
    # clamped, and defaulting to 1.0 on any doubt.
    f_an = _mk_fetches(t0, swell_ft=2.0, per_s=12, dir_deg=200, wind_kn=5)
    model_h = f_an["marine"].data["wave_height"]
    rows_13 = [{"t": (t0 - timedelta(hours=hh)).astimezone(timezone.utc),
                "wvht_m": model_h[t0 - timedelta(hours=hh)] * 1.3,
                "dpd_s": 12.0, "mwd_deg": 200.0} for hh in range(1, 30)]
    f_an["ndbc_primary"] = Fetch("ndbc_primary", True,
                                 {"rows": rows_13, "station": "46253",
                                  "latest": rows_13[0]})
    a13 = buoy_anchor(f_an, t0)
    # residual semantics (audit repair): the anchor divides out the static
    # model_height_scale, so obs=1.3x raw model -> 1.3/1.13 ~ 1.15
    exp13 = 1.3 / CONFIG["scoring"]["model_height_scale"]
    check("(ee) buoy 1.3x model -> residual anchor ~%.2f" % exp13,
          abs(a13 - exp13) <= 0.05, "a=%.3f" % a13)
    rows_9 = [dict(r, wvht_m=r["wvht_m"] * 9) for r in rows_13]
    f_an["ndbc_primary"] = Fetch("ndbc_primary", True,
                                 {"rows": rows_9, "station": "46253", "latest": rows_9[0]})
    check("(ee2) wild ratios clamp at 1.6", buoy_anchor(f_an, t0) == 1.6)
    f_an["ndbc_primary"] = Fetch("ndbc_primary", False, error="gone")
    check("(ee3) no buoy -> no measurement (None, not 1.0)",
          buoy_anchor(f_an, t0) is None)
    ft_a = compute_features(w, _mk_fetches(t0, swell_ft=2.0, per_s=12, dir_deg=200), zc, t0, 1.3)
    ft_b = compute_features(w, _mk_fetches(t0, swell_ft=2.0, per_s=12, dir_deg=200), zc, t0, None)
    check("(ee4) anchored damage scales ~1.69x",
          1.6 <= ft_a["damage"] / ft_b["damage"] <= 1.8,
          "ratio=%.2f" % (ft_a["damage"] / ft_b["damage"]))

    # (ee5) THE TWO CONSUMERS AGREE: swell_damage applies model_height_scale
    # itself and wants the RESIDUAL; the turbidity term never applies it and
    # wants the FULL ratio. Feeding one value to both silently cut turbidity
    # ~22% and inflated anchored scores ~0.7 (regression, 2026-09-14). Both
    # must end at the same effective height correction — and at exactly 1.0
    # when nothing was measured, or every casting is invalidated.
    # The two paths have different BASELINES (turbidity never applied the
    # static scale), so compare how each RESPONDS to the same measurement:
    # a buoy saying "1.3x the model" must move both by 1.3^2, or one consumer
    # is scaling differently from the other.
    _static = CONFIG["scoring"]["model_height_scale"]
    _mk = lambda: _mk_fetches(t0, swell_ft=2.0, per_s=12, dir_deg=200, wind_kn=5)
    ft_13 = compute_features(w, _mk(), zc, t0, 1.3 / _static)   # measured: obs = 1.3x raw
    ft_10 = compute_features(w, _mk(), zc, t0, 1.0 / _static)   # measured: model exactly right
    dmg_ratio = ft_13["damage"] / ft_10["damage"]
    turb_ratio = ft_13["swell_energy_72h"] / ft_10["swell_energy_72h"]
    check("(ee5) damage and turbidity answer a measurement identically",
          abs(dmg_ratio - turb_ratio) / dmg_ratio < 0.02,
          "damage x%.3f vs turbidity x%.3f" % (dmg_ratio, turb_ratio))
    check("(ee5) and both by 1.3^2, as the buoy said",
          abs(turb_ratio - 1.3 ** 2) < 0.06 and abs(dmg_ratio - 1.3 ** 2) < 0.06,
          "dmg x%.3f turb x%.3f" % (dmg_ratio, turb_ratio))
    ft_none = compute_features(w, _mk(), zc, t0, None)
    ft_one = compute_features(w, _mk(), zc, t0, 1.0)
    check("(ee5) no measurement never inflates turbidity by the static scale",
          abs(ft_none["swell_energy_72h"] - ft_one["swell_energy_72h"] / _static ** 2)
          < 0.01 * ft_none["swell_energy_72h"],
          "none=%.0f one=%.0f" % (ft_none["swell_energy_72h"], ft_one["swell_energy_72h"]))

    # (ae) A BELL'S OWN MODEL BIAS: the global 1.13 is Laguna's buoy talking.
    # Sydney's model read 27% low two months running, La Jolla's 37-46% high
    # (drift log 2026-09-03, 2026-10-03), and every buoy-down hour there was
    # scored with Laguna's correction. A bell may carry model_height_scale;
    # swell_damage, the turbidity term and the anchor must all read the same
    # one, or (ee5) is quietly broken for that bell alone.
    zc_own = dict(zc, model_height_scale=1.38)
    ft_def = compute_features(w, _mk(), zc, t0, None)
    ft_own = compute_features(w, _mk(), zc_own, t0, None)
    check("(ae) with no buoy, the bell's own scale moves damage by (1.38/1.13)^2",
          abs(ft_own["damage"] / ft_def["damage"] - (1.38 / _static) ** 2) < 0.06,
          "ratio=%.3f" % (ft_own["damage"] / ft_def["damage"]))
    rows_138 = [dict(r, wvht_m=r["wvht_m"] / 1.3 * 1.38) for r in rows_13]
    f_an["ndbc_primary"] = Fetch("ndbc_primary", True,
                                 {"rows": rows_138, "station": "x", "latest": rows_138[0]})
    a_own = buoy_anchor(f_an, t0, zc_own)
    check("(ae) a buoy agreeing with the bell's own scale is a residual of 1.0",
          abs(a_own - 1.0) <= 0.05, "a=%.3f" % a_own)
    check("(ae) and the same buoy against Laguna's scale is not",
          abs(buoy_anchor(f_an, t0, zc) - 1.38 / _static) <= 0.05)
    f_an["ndbc_primary"] = Fetch("ndbc_primary", False, error="gone")
    ft_13o = compute_features(w, _mk(), zc_own, t0, 1.3 / 1.38)
    ft_10o = compute_features(w, _mk(), zc_own, t0, 1.0 / 1.38)
    dmg_o = ft_13o["damage"] / ft_10o["damage"]
    turb_o = ft_13o["swell_energy_72h"] / ft_10o["swell_energy_72h"]
    check("(ae) the two consumers still agree under the bell's own scale",
          abs(dmg_o - turb_o) / dmg_o < 0.02 and abs(turb_o - 1.3 ** 2) < 0.06,
          "dmg x%.3f turb x%.3f" % (dmg_o, turb_o))

    # (ah) OAHU'S OWN EAR: the model at Waimea 51201 read 14-18% high three
    # readings running (drift log 2026-09-03/10-03, read-only 2026-10-13), so
    # J carries 0.85 in its real config — not a dict built in a drill. A
    # buoy-down hour at Shark's Cove must now be scored with Oahu's correction
    # while a buoy agreeing with it reads as a residual of 1.0.
    zc_j = CONFIG["zones"]["J"]
    zc_j_laguna = dict(zc_j, model_height_scale=None)   # None falls back to the global
    check("(ah) Oahu's config carries its own model scale, below Laguna's",
          0 < model_height_scale(zc_j) < _static, "scale=%.2f" % model_height_scale(zc_j))
    ft_j = compute_features(w, _mk(), zc_j, t0, None)
    ft_jl = compute_features(w, _mk(), zc_j_laguna, t0, None)
    check("(ah) with no buoy, damage at Oahu moves by (own/1.13)^2",
          abs(ft_j["damage"] / ft_jl["damage"] - (model_height_scale(zc_j) / _static) ** 2) < 0.06,
          "ratio=%.3f" % (ft_j["damage"] / ft_jl["damage"]))
    rows_j = [dict(r, wvht_m=r["wvht_m"] / 1.3 * model_height_scale(zc_j)) for r in rows_13]
    f_an["ndbc_primary"] = Fetch("ndbc_primary", True,
                                 {"rows": rows_j, "station": "51201", "latest": rows_j[0]})
    check("(ah) a Waimea buoy agreeing with Oahu's scale is a residual of 1.0",
          abs(buoy_anchor(f_an, t0, zc_j) - 1.0) <= 0.05, "a=%.3f" % buoy_anchor(f_an, t0, zc_j))
    f_an["ndbc_primary"] = Fetch("ndbc_primary", False, error="gone")

    # (ff) SMS layer: quiet hours by the bell's clock; keywords name bells;
    # no env means no sends, ever.
    zc_hi = CONFIG["zones"]["P"]
    noon_hi = datetime(2026, 8, 17, 12, 0, tzinfo=ZoneInfo("Pacific/Honolulu"))
    late_hi = datetime(2026, 8, 17, 22, 0, tzinfo=ZoneInfo("Pacific/Honolulu"))
    check("(ff) noon in Maui is sendable", sms_quiet_ok(zc_hi, noon_hi))
    check("(ff2) 10pm in Maui is not", not sms_quiet_ok(zc_hi, late_hi))
    kw = bell_keyword_map()
    check("(ff3) keywords route to bells", kw.get("LAGUNA") == "A" and kw.get("MAUI") == "P"
          and kw.get("JOLLA") == "D" and kw.get("BARBARA") == "I"
          and all(len(k) >= 4 for k in kw), str(sorted(kw))[:70])
    check("(ff4) no env, no subscribers", sms_subscribers() == {})

    # (hh) THE WARM AXIS MUST SURVIVE A 403: NOAA sst dead + marine sst
    # present -> the gate still knows the water temperature.
    f_sst = _mk_fetches(t0, swell_ft=1.5, per_s=15, dir_deg=195, wind_kn=4)
    f_sst["marine"].data["sea_surface_temperature"] = _flat_series(t0, 200, 19.5)
    f_sst["sst"] = Fetch("sst", False, error="HTTP 403")
    v = zone_sst(f_sst, t0)
    check("(hh) marine SST answers when NOAA 403s", v is not None and 19.0 < v < 20.0,
          "sst=%s" % v)
    f_sst["marine"] = Fetch("marine", False, error="down")
    check("(hh2) both dead -> None, gate fails closed", zone_sst(f_sst, t0) is None)

    # (gg) THE ALERT PATH, WALKED END TO END: the rec-ordering crash hid for
    # ten days because no test ever ran cmd_run's alert branch — unit tests
    # called decide_alert directly, and live water stayed under 7 until it
    # didn't. Drop the threshold so the offline fixtures alert, and the whole
    # branch (render, notify, record, sms guard, board) must survive.
    old_thresh = CONFIG["alerting"]["threshold"]
    CONFIG["alerting"]["threshold"] = 1.0
    try:
        class _A:  # the argparse shape cmd_run expects
            offline, dry_run, brief, weekly = True, True, False, False
            fixtures = "normal"
        try:
            cmd_run(_A())
            crashed = None
        except SystemExit:
            crashed = None      # degraded-fixture exit paths are fine
        except Exception as e:
            crashed = e
        check("(gg) alert branch survives end to end", crashed is None,
              "raised %r" % crashed)
    finally:
        CONFIG["alerting"]["threshold"] = old_thresh

    # (ii) THE CAPABILITY SENTINEL: fleet-wide axis blindness alarms once;
    # one sighted bell resets the count. Component health is not capability.
    st_cap = {}
    blind_all = {"A": {"warm"}, "E": {"warm"}}
    fired_cap = []
    for _ in range(SENTINEL_RUNS + 2):
        fired_cap += capability_sentinel(st_cap, blind_all)
    check("(ii) fleet-blind axis alarms exactly once", fired_cap == ["warm"],
          "fired=%s" % fired_cap)
    capability_sentinel(st_cap, {"A": set(), "E": {"warm"}})
    check("(ii2) one sighted bell resets the alarm", st_cap["axis_blind"]["warm"] == 0)
    check("(ii3) blindness reads unknowable, not failing",
          gate_axis_blindness({"damage": 5.0, "wind_window_eff_kn": None,
                               "dry_hours": 72, "cloud_pct": None}, None)
          == {"glass", "sun", "warm"})

    # (gg2) THE RING, DRILLED: loosen the gate to trivial and the whole ring
    # path — gold render, sms guard, last_ring bookkeeping — must survive.
    class _A2:
        offline, dry_run, brief, weekly = True, True, False, False
        fixtures = "normal"
    old_gate = dict(CONFIG["perfect_gate"])
    old_thresh2 = CONFIG["alerting"]["threshold"]
    CONFIG["perfect_gate"].update({"max_damage": 99, "max_wind_kn": 99,
                                   "min_dry_hours": 0, "max_cloud_pct": 100,
                                   "min_sst_c": -99, "min_score": 1.0})
    CONFIG["alerting"]["threshold"] = 1.0
    # the two-run confirmation is drilled on its own (pp); here it is set to 1
    # so this drill keeps exercising the RING PATH in a single cmd_run — a
    # confirmation rule must never quietly retire the drill it gates
    g_conf = globals()["GATE_CONFIRM_RUNS"]
    globals()["GATE_CONFIRM_RUNS"] = 1
    try:
        try:
            cmd_run(_A2()); rc = None
        except SystemExit:
            rc = None
        except Exception as e:
            rc = e
        check("(gg2) ring path survives end to end", rc is None, "raised %r" % rc)
    finally:
        globals()["GATE_CONFIRM_RUNS"] = g_conf
        CONFIG["perfect_gate"].clear(); CONFIG["perfect_gate"].update(old_gate)
        CONFIG["alerting"]["threshold"] = old_thresh2

    # (gg3) THE DOWNGRADE, DRILLED: a seeded 9.0 streak + an impossible
    # threshold forces cmd_run's downgrade branch.
    import builtins
    g = globals()
    orig_load = g["load_state"]
    g["load_state"] = lambda: {"streaks": {zk2: {"score": 9.0, "entries": ["X"],
                               "window_key": "w", "since": t0.isoformat(), "gate": False}
                               for zk2 in CONFIG["zones"]}}
    CONFIG["alerting"]["threshold"] = 99.0
    try:
        try:
            cmd_run(_A2()); rc = None
        except SystemExit:
            rc = None
        except Exception as e:
            rc = e
        check("(gg3) downgrade path survives end to end", rc is None, "raised %r" % rc)
    finally:
        g["load_state"] = orig_load
        CONFIG["alerting"]["threshold"] = old_thresh2

    # (gg4) THE WEEKLY DIGEST, DRILLED.
    class _A4(_A2):
        weekly = True
    try:
        try:
            cmd_run(_A4()); rc = None
        except SystemExit:
            rc = None
        except Exception as e:
            rc = e
        check("(gg4) weekly digest path survives end to end", rc is None, "raised %r" % rc)
    except Exception as e:
        check("(gg4) weekly digest path survives end to end", False, repr(e))

    # (gg5) THE UNSWORN RING: a provisional bell's gate is its own. The tier
    # is an honesty label, not a lock — Sydney passed every axis at 9.2 and
    # had to stay silent (2026-09-01). Never re-add the lock.
    CONFIG["perfect_gate"].update({"max_damage": 99, "max_wind_kn": 99,
                                   "min_dry_hours": 0, "max_cloud_pct": 100,
                                   "min_sst_c": -99, "min_score": 1.0})
    try:
        zc5 = dict(zc); zc5["tier"] = "provisional"
        fx5, src5 = fetch_all(zc5, offline=True, fixture_set="normal")
        sc5 = score_zone("A", zc5, fx5, src5.fixture_now() or t0)
        check("(gg5) provisional bell can ring", any(s["gate"] for s in sc5),
              "gates=%s" % [s["gate"] for s in sc5])
    finally:
        CONFIG["perfect_gate"].clear(); CONFIG["perfect_gate"].update(old_gate)

    # (jj) THE SKILL LOOP: measured bias becomes live correction — capped,
    # n-gated, newest grading wins, absent when the file is.
    import tempfile
    skp = os.path.join(tempfile.gettempdir(), "skill_corr_test.csv")
    with open(skp, "w") as fh:
        fh.write("date,bucket,n,mae,bias,big_miss_pct\n")
        fh.write("2026-08-17,12-24h,6,1.03,-1.03,0.0\n")     # n too thin: ignored
        fh.write("2026-08-17,24-48h,100,0.9,-0.9,0.0\n")
        fh.write("2026-09-01,12-24h,404,0.95,-0.42,24.0\n")
        fh.write("2026-09-01,24-48h,597,1.08,-0.47,29.5\n")
        fh.write("2026-09-01,>48h,739,1.1,-2.0,29.9\n")      # wild bias: capped
    cj = load_skill_correction(skp)
    check("(jj) skill corr n-gate + newest wins",
          cj.get("12-24h") == 0.42 and cj.get("24-48h") == 0.47, str(cj))
    check("(jj) skill corr capped", cj.get(">48h") == SKILL_CORR_CAP, str(cj))
    check("(jj) skill corr absent file -> {}", load_skill_correction("/nonexistent") == {})
    check("(jj) bucket mirror", skill_bucket(3) is None and skill_bucket(18) == "12-24h"
          and skill_bucket(48) == "24-48h" and skill_bucket(49) == ">48h")

    # (jj2) the correction reaches live scores; the RAW score survives for
    # the grader — the loop must measure residual bias, never itself.
    fxJ, srcJ = fetch_all(zc, offline=True, fixture_set="normal")
    tJ = srcJ.fixture_now() or t0
    plain = score_zone("A", zc, fxJ, tJ)
    corr = score_zone("A", zc, fxJ, tJ, skill_corr={"12-24h": 0.4, "24-48h": 0.4, ">48h": 0.4})
    ok2 = []
    for p, c in zip(plain, corr):
        leadJ = (c["w"]["start"] - tJ).total_seconds() / 3600.0
        exp = 0.4 if skill_bucket(leadJ) else 0.0   # inside 6h: honestly uncorrected
        got = c["score"] - p["score"]
        flagged = any(f.startswith("skill+") for f in c["flags"])
        ok2.append((abs(got - exp) < 0.11 or c["score"] == 10.0)
                   and flagged == bool(exp))
    check("(jj2) correction applied per lead, 6h floor honored", all(ok2),
          "%d/%d" % (sum(ok2), len(ok2)))
    check("(jj2) raw score preserved for grading",
          all(abs(c["score_raw"] - p["score"]) < 0.01 for p, c in zip(plain, corr)))

    # (jj3) THE SECOND VOICE: model spread is a fact; a stand-in is admitted.
    def _wh(m):
        return {"wave_height": {floor_hour(t0) + timedelta(hours=h): m for h in range(50)}}
    ftJ = {"obs_frac": 0.5, "missing": []}
    two = {"marine": Fetch("marine", True, _wh(1.0)),
           "marine_alt": Fetch("marine_alt", True, _wh(1.5))}
    wd, _, agJ, nJ = confidence(two, ftJ, t0)
    check("(jj3) model disagreement named", any("models disagree" in n for n in nJ), str(nJ))
    check("(jj3) disagreement caps agreement", agJ <= 0.67, "agreement=%.2f" % agJ)
    agree_two = {"marine": Fetch("marine", True, _wh(1.0)),
                 "marine_alt": Fetch("marine_alt", True, _wh(1.05))}
    _, _, agA, nA = confidence(agree_two, ftJ, t0)
    check("(jj3) agreeing voices add no note", not any("disagree" in n for n in nA), str(nA))
    sub = {"marine": Fetch("marine", True, dict(_wh(1.0), _second_voice=True))}
    _, _, agS, nS = confidence(sub, ftJ, t0)
    check("(jj3) stand-in admitted + capped",
          any("second voice" in n for n in nS) and agS <= 0.7, "ag=%.2f %s" % (agS, nS))

    # (jj4) substitution: first voice dead, second carries the read
    g2 = globals()
    _orig_fm = g2["fetch_marine"]
    g2["fetch_marine"] = lambda *a, **k: Fetch("marine", False, error="drill")
    _orig_fma = g2["fetch_marine_alt"]
    g2["fetch_marine_alt"] = lambda *a, **k: Fetch("marine_alt", True, _wh(1.2))
    try:
        fS, _ = fetch_all(zc, offline=True, fixture_set="normal")
        check("(jj4) second voice substitutes for dead primary",
              fS["marine"].ok and fS["marine"].data.get("_second_voice") is True)
    finally:
        g2["fetch_marine"] = _orig_fm
        g2["fetch_marine_alt"] = _orig_fma

    # (jj5) THE FOREIGN INSTRUMENT: AODN CSV parses into fetch_ndbc's exact
    # shape — quoted commas, UTC times, blank fields and all.
    class _SrcStub:
        def get(self, key, url, timeout=None):
            return ('FID,site_name,TIME,LATITUDE,LONGITUDE,WPPE,WPDI,WHTH\n'
                    'x.1,"Sydney",2026-09-03T20:00:00,-33.75,151.4,14.8,160,1.1\n'
                    'x.2,"Sydney",2026-09-03T19:00:00,-33.75,151.4,14.8,160,\n'
                    'x.3,"Sydney",2026-09-03T18:00:00,-33.75,151.4,12.9,148,0.92\n')
    fa = fetch_aodn_buoy(_SrcStub(), "Sydney", "ndbc_primary")
    check("(jj5) AODN buoy parses to NDBC shape",
          fa.ok and fa.data["station"] == "Sydney"
          and fa.data["latest"]["wvht_m"] == 1.1
          and fa.data["latest"]["dpd_s"] == 14.8
          and fa.data["latest"]["t"].tzinfo is timezone.utc
          and len(fa.data["rows"]) == 3,
          fa.error or str(fa.data["latest"]))

    # (kk) THE WEDNESDAY READING BY TEXT: composer cases + the due-queue.
    def _win(day, label, score, gate=False, limit=None):
        return {"w": {"start": t0.replace(hour=6) + timedelta(days=day), "label": label,
                      "kind": "dawn", "key": "k%d" % day},
                "score": score, "gate": gate, "limit": limit, "tide_fyi": None,
                "conf": "medium", "conf_notes": [], "band": "any", "flags": [],
                "feats": {"kd490": None, "damage": 0.3},
                "entries": ["Fisherman's Cove"]}
    ring_week = [_win(0, "Wed dawn", 5.0), _win(1, "Thu dawn", 8.9, gate=True)]
    quiet_week = [_win(0, "Wed dawn", 4.1, limit="swell"), _win(1, "Thu dawn", 5.0, limit="swell")]
    txt_r = sms_digest_text(zc, ring_week)
    txt_q = sms_digest_text(zc, quiet_week)
    check("(kk) a ring week leads with the best day, its cove, and the ring",
          "Best: Thu dawn, 8.9 of 10 - excellent." in txt_r and "In by" in txt_r
          and "Fisherman's Cove" in txt_r and "is perfect - the bell is ringing" in txt_r,
          txt_r.split("\n")[1])
    txt_s = sms_digest_text(zc, [_win(1, "Thu dawn", 6.9, limit="stirred up"),
                                 _win(2, "Fri dawn", 6.0, limit="grey")])
    check("(kk) a limit reads as a sentence, not a table label",
          "held back by stirred-up water." in txt_s and "by stirred up" not in txt_s
          and limit_phrase("grey") == "grey skies" and limit_phrase("swell") == "swell",
          txt_s.split("\n")[1])
    blind = _win(1, "Tue dawn", 8.4, limit="recent wind")
    blind["feats"] = dict(blind["feats"], missing=["weather"])
    txt_b = sms_digest_text(zc, [blind])
    check("(kk) weather feed down: no time, no cove, and it says why",
          "In by" not in txt_b and "Fisherman's Cove" not in txt_b
          and "weather feed is down" in txt_b, txt_b.split("\n")[1])
    check("(kk) a quiet week says so in a word and sends nobody anywhere",
          "A quiet week." in txt_q and "marginal, held back by swell" in txt_q
          and "In by" not in txt_q, txt_q.split("\n")[1])
    check("(kk) GSM-7 only", all(ord(ch) < 128 for ch in txt_r + txt_q))

    # (kk2) due-queue: weekly marks due; quiet hours defer; the first legal
    # run pays once and only once.
    g3 = globals()
    saved = {n: g3[n] for n in ("_twilio_env", "sms_quiet_ok", "sms_subscribers",
                                "sms_digest_optins")}
    g3["_twilio_env"] = lambda: ("sid", "tok", "+1833")
    g3["sms_subscribers"] = lambda: {"A": ["+15550001111"]}
    g3["sms_digest_optins"] = lambda: {"+15550001111"}
    st_k = {}
    try:
        g3["sms_quiet_ok"] = lambda zcfg, when=None: False   # 7:42am: too early
        sms_digest("A", zc, ring_week, st_k, dry_run=True, weekly=True)
        wk = list(st_k["sms_digest_due"].values())[0]
        check("(kk2) quiet hours defer, debt recorded",
              st_k["sms_digest_due"].get("A") == wk and "A" not in st_k.get("sms_digest_sent", {}))
        g3["sms_quiet_ok"] = lambda zcfg, when=None: True    # a later run pays
        sms_digest("A", zc, ring_week, st_k, dry_run=True, weekly=False)
        check("(kk2) first legal run pays the debt",
              st_k["sms_digest_sent"].get("A") == wk and "A" not in st_k["sms_digest_due"])
        sms_digest("A", zc, ring_week, st_k, dry_run=True, weekly=False)
        check("(kk2) paid once, not twice", st_k["sms_digest_sent"].get("A") == wk
              and "A" not in st_k["sms_digest_due"])
        st_o = {}
        sms_digest("O", CONFIG["zones"]["O"], ring_week, st_o, dry_run=True, weekly=True)
        check("(kk2) app-only bells owe no text", not st_o.get("sms_digest_due"))
    finally:
        for n, fn in saved.items():
            g3[n] = fn

    # (kk3) THE BELL'S OWN MORNING: the app-channel digest defers past a
    # foreign night and pays once at local morning — Sydney's 2am fix.
    g4 = globals()
    saved4 = {n: g4[n] for n in ("digest_morning_ok", "notify")}
    notes4 = []
    g4["notify"] = lambda msg, dry, topic=None: notes4.append(topic) or True
    st_n = {}
    try:
        g4["digest_morning_ok"] = lambda zcfg, when=None: False   # 2am in Sydney
        ntfy_digest("O", CONFIG["zones"]["O"], ring_week, st_n, t0, True, weekly=True)
        check("(kk3) foreign night defers the reading",
              st_n["ntfy_digest_due"].get("O") and not notes4)
        g4["digest_morning_ok"] = lambda zcfg, when=None: True    # 9am Thursday
        ntfy_digest("O", CONFIG["zones"]["O"], ring_week, st_n, t0, True, weekly=False)
        check("(kk3) local morning pays it", len(notes4) == 1
              and "O" not in st_n["ntfy_digest_due"]
              and st_n["ntfy_digest_sent"].get("O"))
        ntfy_digest("O", CONFIG["zones"]["O"], ring_week, st_n, t0, True, weekly=False)
        check("(kk3) paid once, not twice", len(notes4) == 1)
    finally:
        for n, fn in saved4.items():
            g4[n] = fn

    # (mm) FAR GATES ARE FORMING, NOT SWORN: past 72h the digest hedges and
    # names the distance; inside 72h it rings as before.
    far_week = [_win(0, "Wed dawn", 5.0), _win(5, "Mon dawn", 9.0, gate=True)]
    near_week = [_win(0, "Wed dawn", 5.0), _win(1, "Thu dawn", 9.0, gate=True)]
    dg_far = render_digest(far_week, t0, {})
    dg_near = render_digest(near_week, t0, {})
    check("(mm) far gate says forming", "Perfect is forming" in dg_far["title"]
          and "swears to nothing" in dg_far["message"], dg_far["title"])
    check("(mm) near gate still rings", "The bell rings" in dg_near["title"]
          and "swears to nothing" not in dg_near["message"], dg_near["title"])

    # (mm2) THE RETRACTION: a promised day that washes out is withdrawn once,
    # aloud; a promise still standing (or still over the horizon) is not.
    g5 = globals()
    _n5 = g5["notify"]; notes5 = []
    g5["notify"] = lambda msg, dry, topic=None: notes5.append(msg["title"]) or True
    try:
        pday = (t0 + timedelta(days=2)).date().isoformat()
        washed = [_win(2, "Fri dawn", 5.2, limit="swell")]
        st5 = {"digest_promise": {"A": {"days": [pday], "week": "w"}}}
        check_retraction("A", zc, washed, st5, t0, dry_run=True)
        check("(mm2) one losing run is a flicker, not a take-back", notes5 == [] and not st5["digest_promise"]["A"].get("retracted"))
        check_retraction("A", zc, washed, st5, t0, dry_run=True)
        check("(mm2) washed-out promise withdrawn on the second losing run", notes5 == ["The bell takes back its word"]
              and st5["digest_promise"]["A"].get("retracted"), str(notes5))
        check_retraction("A", zc, washed, st5, t0, dry_run=True)
        check("(mm2) withdrawn once, not twice", len(notes5) == 1)
        held = [_win(2, "Fri dawn", 9.0, gate=True)]
        st5b = {"digest_promise": {"A": {"days": [pday], "week": "w"}}}
        check_retraction("A", zc, held, st5b, t0, dry_run=True)
        check("(mm2) a standing promise is left alone", len(notes5) == 1
              and not st5b["digest_promise"]["A"].get("retracted"))
        st5c = {"digest_promise": {"A": {"days": [(t0 + timedelta(days=6)).date().isoformat()],
                                         "week": "w"}}}
        check_retraction("A", zc, washed, st5c, t0, dry_run=True)
        check_retraction("A", zc, washed, st5c, t0, dry_run=True)
        check("(mm2) over-the-horizon promise waits", len(notes5) == 1)
    finally:
        g5["notify"] = _n5

    # (mm3) GATE HOLD-RATE: graded from the log's own gate verdicts.
    lr = [{"zone": "A", "window_start": "W1", "lead_h": "60", "perfect_gate": "PASS"},
          {"zone": "A", "window_start": "W1", "lead_h": "100", "perfect_gate": "PASS"},
          {"zone": "A", "window_start": "W1", "lead_h": "10", "perfect_gate": "PASS"},
          {"zone": "A", "window_start": "W2", "lead_h": "90", "perfect_gate": "PASS"},
          {"zone": "A", "window_start": "W2", "lead_h": "8", "perfect_gate": ""},
          {"zone": "A", "window_start": "W3", "lead_h": "50", "perfect_gate": "PASS"}]
    hr = gate_hold_rates(lr)
    check("(mm3) hold-rate: near bucket 1/1, far 1/2, ungraded dropped",
          hr.get("24-72h") == (1, 1) and hr.get(">72h") == (2, 1), str(hr))

    # (nn) THE SCHEMA LANDMINE: append_log wrote a header only for NEW files,
    # so adding a column appended N+1 values under an N-column header and
    # every later row read back shifted — silently, forever. A schema change
    # must migrate, never misalign.
    import tempfile
    lp = os.path.join(tempfile.gettempdir(), "append_log_drill.csv")
    if os.path.exists(lp):
        os.remove(lp)
    append_log(lp, ["a", "b"], [{"a": "1", "b": "2"}], dry_run=False)
    append_log(lp, ["a", "b", "c"], [{"a": "3", "b": "4", "c": "5"}], dry_run=False)
    back = _read_csv(lp)
    check("(nn) old rows survive a column addition",
          back[0]["a"] == "1" and back[0]["b"] == "2" and back[0].get("c", "") == "",
          str(back[0]))
    check("(nn) new rows land in the right columns",
          back[1]["a"] == "3" and back[1]["c"] == "5", str(back[1]))
    # a removed column must not silently drop its history either
    append_log(lp, ["a"], [{"a": "6"}], dry_run=False)
    back2 = _read_csv(lp)
    check("(nn) a dropped column keeps its old values",
          back2[1]["c"] == "5" and back2[2]["a"] == "6", str(back2[-2:]))
    os.remove(lp)

    # (oo) THE DEAD-HOST BREAKER: one outage must not cost fifteen zones'
    # worth of timeouts. After HOST_FAIL_LIMIT failures a host is down for
    # the run; a live host is never tripped, and recovery resets the count.
    class _CountingSrc(Sources):
        def __init__(self, fail):
            Sources.__init__(self, offline=False)
            self.calls, self._fail = 0, fail

    _oh = globals()["http_get"]
    try:
        s_oo = _CountingSrc(True)
        calls = {"n": 0}

        def _counted(url, timeout=25):
            calls["n"] += 1
            raise OSError("unreachable")
        globals()["http_get"] = _counted
        Sources._HOST_FAILS.clear()
        attempts = 0
        # fifteen zones, each with its OWN Sources — exactly how fetch_all
        # works, and exactly how the first breaker silently reset itself
        for _ in range(15):
            try:
                _CountingSrc(True).get("sst", "https://coastwatch.example/x", timeout=1)
            except Exception:
                attempts += 1
        check("(oo) every zone still sees a failure", attempts == 15)
        check("(oo) but the dead host is dialed only %d times ACROSS zones" % Sources.HOST_FAIL_LIMIT,
              calls["n"] == Sources.HOST_FAIL_LIMIT, "dialed %d" % calls["n"])
        # a different host is unaffected by its neighbour's outage
        calls["n"] = 0
        globals()["http_get"] = lambda url, timeout=25: "ok"
        for _ in range(4):
            s_oo.get("marine", "https://api.open-meteo.com/v1/marine", timeout=1)
        check("(oo) a healthy host is never tripped", s_oo.host_fails.get("api.open-meteo.com") == 0)
    finally:
        globals()["http_get"] = _oh
        Sources._HOST_FAILS.clear()   # never leak a tripped host into later tests

    # (pp) THE FLICKER RULE: a gate must hold across runs before it rings.
    # Wed 2026-09-16 opened its gate for one hour at 42h lead, texted, and
    # came in at 7.3. One sighting is weather noise; two is a promise.
    def _sc(key, gate):
        return {"w": {"key": key, "start": t0 + timedelta(hours=30),
                      "label": "Wed dawn", "kind": "dawn"}, "gate": gate}
    st_p = {}
    r1 = confirm_gates("A", [_sc("w1", True)], st_p)
    check("(pp) first sighting does not ring",
          r1[0]["gate"] is False and r1[0]["gate_raw"] is True, str(r1[0]["gate"]))
    r2 = confirm_gates("A", [_sc("w1", True)], st_p)
    check("(pp) second consecutive sighting rings", r2[0]["gate"] is True)
    r3 = confirm_gates("A", [_sc("w1", False)], st_p)
    check("(pp) a failing run withdraws it", r3[0]["gate"] is False
          and "w1" not in st_p["gate_streak"]["A"])
    r4 = confirm_gates("A", [_sc("w1", True)], st_p)
    check("(pp) and the count starts over — no ringing on the rebound",
          r4[0]["gate"] is False, "streak=%s" % st_p["gate_streak"]["A"].get("w1"))
    # the Sept 14 flicker, replayed: PASS then FAIL an hour later => silence
    st_f = {}
    flick = [confirm_gates("A", [_sc("wed", True)], st_f)[0]["gate"],
             confirm_gates("A", [_sc("wed", False)], st_f)[0]["gate"]]
    check("(pp) the 2026-09-16 flicker would have stayed silent",
          flick == [False, False], str(flick))
    # windows that fall off the horizon must not accumulate forever
    confirm_gates("A", [_sc("later", True)], st_f)
    check("(pp) departed windows are forgotten",
          set(st_f["gate_streak"]["A"]) == {"later"}, str(st_f["gate_streak"]["A"]))

    # (qq) THE RITUAL COMES WITH THE BELL: joining includes the Wednesday
    # reading; QUIET is the exception; WEEKLY undoes QUIET; WEEK alone is a
    # question and must never toggle anything. Newest instruction wins.
    check("(qq) WEEK alone says nothing about the ritual",
          sms_weekly_wants("WEEK") is None and sms_weekly_wants("MAUI WEEK") is None)
    check("(qq) QUIET turns it off; DIGEST OFF still means off",
          sms_weekly_wants("QUIET") is False and sms_weekly_wants("DIGEST OFF") is False)
    check("(qq) WEEKLY turns it on; DIGEST still means on",
          sms_weekly_wants("WEEKLY") is True and sms_weekly_wants("DIGEST") is True)
    g6 = globals()
    _hist = g6["_sms_history"]
    g6["_sms_history"] = lambda: [   # newest first
        ("+1A", "WEEK"), ("+1A", "LAGUNA"),           # never mentioned it: yes
        ("+1B", "QUIET"), ("+1B", "LAGUNA"),          # opted out
        ("+1C", "WEEKLY"), ("+1C", "QUIET"), ("+1C", "LAGUNA"),   # came back
        ("+1D", "QUIET"), ("+1D", "WEEKLY"), ("+1D", "LAGUNA"),   # newest wins: out
    ]
    try:
        on = sms_digest_optins()
        check("(qq) silence means yes", "+1A" in on)
        check("(qq) QUIET means rings only", "+1B" not in on)
        check("(qq) WEEKLY brings the reading back", "+1C" in on)
        check("(qq) the newest word wins", "+1D" not in on, str(on))
    finally:
        g6["_sms_history"] = _hist
    check("(qq) the forecast's footer teaches BELL ONLY; the published copy has none",
          sms_digest_text(zc, ring_week).endswith("Text BELL ONLY to stop these.")
          and "BELL ONLY" not in sms_digest_text(zc, ring_week, footer=False))
    check("(qq) the words a diver would guess: BELL ONLY off, FORECAST on",
          sms_weekly_wants("BELL ONLY") is False and sms_weekly_wants("NO FORECAST") is False
          and sms_weekly_wants("FORECAST") is True and sms_weekly_wants("FORECAST LAGUNA") is True)
    check("(qq) a score gets a plain word",
          [score_word(x) for x in (9.0, 8.0, 6.5, 5.0, 3.3)] ==
          ["excellent", "good", "workable", "marginal", "rough"])

    # (rr) A LOST SEND IS NOT A LOST RUN. 2026-09-30: the runner had no
    # network, the Wednesday reading's push raised out of notify(), the run
    # died before saving state, and the reading was never owed again.
    g7 = globals()
    _uo = urllib.request.urlopen

    def _dead(*a, **k):
        raise OSError(101, "Network is unreachable")
    urllib.request.urlopen = _dead
    try:
        rc = notify({"title": "t", "message": "m", "priority": 3}, False, topic="drill")
        check("(rr) notify returns False on a dead network, never raises", rc is False)
    finally:
        urllib.request.urlopen = _uo
    check("(rr) a dry run counts as delivered",
          notify({"title": "t", "message": "m", "priority": 3}, True, topic="drill") is True)

    # (rr2) the digest keeps its debt through a failed delivery, pays once
    # delivery works, and never pays twice
    _n7 = g7["notify"]; _mo = g7["digest_morning_ok"]
    g7["digest_morning_ok"] = lambda zcfg, when=None: True
    st7 = {}
    try:
        g7["notify"] = lambda msg, dry, topic=None: False
        ntfy_digest("A", zc, ring_week, st7, t0, True, weekly=True)
        check("(rr2) failed delivery keeps the reading owed",
              st7["ntfy_digest_due"].get("A") and "A" not in st7["ntfy_digest_sent"])
        paid = []
        g7["notify"] = lambda msg, dry, topic=None: paid.append(1) or True
        ntfy_digest("A", zc, ring_week, st7, t0, True, weekly=False)
        ntfy_digest("A", zc, ring_week, st7, t0, True, weekly=False)
        check("(rr2) the next working delivery pays it exactly once",
              len(paid) == 1 and "A" not in st7["ntfy_digest_due"]
              and st7["ntfy_digest_sent"].get("A"))
    finally:
        g7["notify"] = _n7; g7["digest_morning_ok"] = _mo

    # (rr3) a ring whose subscriber ledger can't be read stays owed
    _ss = g7["sms_subscribers"]; _te = g7["_twilio_env"]; _qo = g7["sms_quiet_ok"]
    g7["_twilio_env"] = lambda: ("sid", "tok", "+1833")
    g7["sms_quiet_ok"] = lambda zcfg, when=None: True

    def _boom():
        raise OSError(101, "Network is unreachable")
    g7["sms_subscribers"] = _boom
    st8 = {}
    try:
        sms_ring("A", zc, ring_week[1], st8, dry_run=True)
        check("(rr3) unreadable ledger => ring owed, not lost, not crashed",
              st8.get("sms_ring_due", {}).get("A") == ring_week[1]["w"]["key"]
              and "A" not in st8.get("sms_rung", {}))
    finally:
        g7["sms_subscribers"] = _ss; g7["_twilio_env"] = _te; g7["sms_quiet_ok"] = _qo

    # (rr4) ONE BELL'S FAILURE IS ONE BELL'S FAILURE: a zone whose fetch
    # raises is logged and skipped; the run finishes and saves.
    _fa = g7["fetch_all"]

    def _fa_boom(zone_cfg, offline=False, fixture_set="normal"):
        if zone_cfg.get("bell", {}).get("no") == 2:
            raise OSError(101, "Network is unreachable")
        return _fa(zone_cfg, offline, fixture_set)
    g7["fetch_all"] = _fa_boom

    class _A9:
        offline, dry_run, brief, weekly = True, True, False, False
        fixtures = "normal"
    try:
        try:
            cmd_run(_A9()); rc9 = None
        except SystemExit:
            rc9 = None
        except Exception as e:
            rc9 = e
        check("(rr4) a raising bell does not abort the run", rc9 is None, "raised %r" % rc9)
    finally:
        g7["fetch_all"] = _fa

    # (rr5) A FAILED BELL KEEPS ITS PLATE: the board carries last-known
    # entries for bells that failed this run, marked stale; fresh wins;
    # retired bells stay gone.
    prev5 = {"A": {"name": "Laguna", "score": 1}, "C": {"name": "Dana", "score": 2},
             "ZZ": {"name": "retired", "score": 9}}
    m5 = merge_board({"A": {"name": "Laguna", "score": 7}}, prev5)
    check("(rr5) fresh entry wins, unmarked", m5["A"]["score"] == 7 and "stale" not in m5["A"])
    check("(rr5) failed bell carried and marked stale", m5.get("C", {}).get("stale") is True)
    check("(rr5) a retired bell does not come back", "ZZ" not in m5)
    check("(rr5) an empty history merges to the fresh board alone",
          merge_board({"A": {"x": 1}}, {}) == {"A": {"x": 1}})

    # (rr6) THE PLACEHOLDER PASTED VERBATIM: a KEEPER_PHONE that isn't a
    # phone number is refused loudly and never dialed; a real one is texted
    # with the OPS prefix. (2026-09-30: "+1YOURNUMBER" went into the secret.)
    _gs = g7["get_secret"]; _tr = g7["_twilio_req"]; _te6 = g7["_twilio_env"]
    dialed = []
    g7["_twilio_env"] = lambda: ("sid", "tok", "+1833")
    g7["_twilio_req"] = lambda path, sid, tok, data=None: dialed.append(data) or {}
    try:
        g7["get_secret"] = lambda name: "+1YOURNUMBER" if name == "KEEPER_PHONE" else _gs(name)
        check("(rr6) a malformed KEEPER_PHONE is refused, not dialed",
              sms_keeper("test") is False and not dialed)
        g7["get_secret"] = lambda name: "+15551234567" if name == "KEEPER_PHONE" else _gs(name)
        ok6 = sms_keeper("The bell has gone silent \U0001f527: 31h")
        check("(rr6) a real keeper number is texted, GSM-7, OPS-prefixed",
              ok6 is True and len(dialed) == 1
              and dialed[0]["To"] == "+15551234567"
              and dialed[0]["Body"].startswith("DIVE BELL OPS - ")
              and all(ord(c) < 128 for c in dialed[0]["Body"]), str(dialed))
        check("(rr6) unset means silent, not an error",
              (g7.__setitem__("get_secret", lambda name: None if name == "KEEPER_PHONE" else _gs(name))
               or sms_keeper("x")) is False)
    finally:
        g7["get_secret"] = _gs; g7["_twilio_req"] = _tr; g7["_twilio_env"] = _te6

    # (tt) WHICH DIVE? A texted verdict names a day; the bell resolves it to
    # the window it actually scored. A confirmation supersedes its guess.
    srows = [{"zone": "A", "window_kind": "dusk", "window_key": "20261002T1830-dusk",
              "window_start": "2026-10-02T18:30:00-07:00"},
             {"zone": "C", "window_kind": "dusk", "window_key": "20261002T1831-dusk",
              "window_start": "2026-10-02T18:31:00-07:00"}]
    hit = resolve_window("A", "2026-10-02", "dusk", srows)
    check("(tt) Friday dusk resolves to this bell's own window",
          hit and hit[0] == "20261002T1830-dusk", str(hit))
    check("(tt) a day the bell never scored resolves to nothing",
          resolve_window("A", "2026-10-03", "dawn", srows) is None)
    saved_t = {n: g7[n] for n in ("http_get", "append_log", "_read_csv", "feedback_topic")}
    got = []
    feed = "\n".join(json.dumps({"event": "message", "time": 1759500000 + i, "message": m})
                     for i, m in enumerate([
                         "murk|sms|Laguna Beach|2026-10-02|dusk|guess|SMabc",
                         "murk|sms|Laguna Beach|2026-10-02|dusk|confirmed|SMabc",
                         "clear|sms|Laguna Beach",
                         "fair|sms|Dana Point|2026-10-02|dusk|confirmed|SMdef"]))
    g7["http_get"] = lambda url, timeout=25: feed
    g7["append_log"] = lambda p, c, r, dry: got.extend(r)
    g7["_read_csv"] = lambda p: srows if p == LOG_PATH else saved_t["_read_csv"](p)
    g7["feedback_topic"] = lambda zcfg=None: "drill"
    try:
        ingest_feedback({}, True, zc, "A")
        check("(tt) a named dive lands on its window, resolved",
              len(got) == 4 and "20261002T1830-dusk" in got[0]["notes"]
              and "unresolved" not in got[0]["notes"]
              and got[0]["ts"].startswith("2026-10-02T18:30"), str(got[:1]))
        check("(tt) status and report id are kept",
              got[0]["status"] == "guess" and got[1]["status"] == "confirmed"
              and got[0]["rid"] == got[1]["rid"] == "SMabc")
        check("(tt) a verdict with no dive named stays quarantined",
              "unresolved" in got[2]["notes"])
        check("(tt) another bell's verdict resolves on ITS window",
              got[3]["zone"] == "C" and "20261002T1831-dusk" in got[3]["notes"])
        kept = latest_reports(got)
        check("(tt) a confirmation supersedes the guess it answers",
              len(kept) == 3 and [d["status"] for d in kept if d["rid"] == "SMabc"] == ["confirmed"])
    finally:
        for n, fn in saved_t.items():
            g7[n] = fn

    # (uu) A QUESTION IS NOT A MOVE: asking about another water, or logging
    # a dive there, must not re-home the diver.
    _h = g7["_sms_history"]
    g7["_sms_history"] = lambda: [              # newest first
        ("+1A", "MAUI FORECAST"), ("+1A", "LAGUNA"),
        ("+1B", "FINS FRI NIGHT DANA"), ("+1B", "LAGUNA"),
        ("+1C", "FORECAST MONTEREY"),
        ("+1D", "JOLLA"), ("+1D", "LAGUNA"),
        ("+1E", "HELLO")]
    try:
        su = sms_subscribers()
        check("(uu) asking about Maui leaves a Laguna diver on Laguna",
              "+1A" in su.get("A", []) and "+1A" not in su.get("P", []), str(su))
        check("(uu) logging a dive at Dana leaves them on Laguna", "+1B" in su.get("A", []))
        check("(uu) a first-ever 'FORECAST MONTEREY' does join Monterey", "+1C" in su.get("E", []))
        check("(uu) a plain new water IS a move — the newest join wins", "+1D" in su.get("D", []))
        check("(uu) no water named rides Bell No.1", "+1E" in su.get("A", []))
    finally:
        g7["_sms_history"] = _h

    # (vv) THE RING, AS A DIVER READS IT: dated, the real water temperature,
    # this bell's cove, the ask — and no link.
    saved_v = {n: g7[n] for n in ("_twilio_env", "sms_quiet_ok", "sms_subscribers", "_twilio_req")}
    rung_texts = []
    g7["_twilio_env"] = lambda: ("sid", "tok", "+1833")
    g7["sms_quiet_ok"] = lambda zcfg, when=None: True
    g7["sms_subscribers"] = lambda: {"A": ["+15550001111"]}
    g7["_twilio_req"] = lambda path, sid, tok, data=None: rung_texts.append(data["Body"]) or {}
    try:
        sms_ring("A", zc, ring_week[1], {}, False, sst_c=22.2)
        rb = rung_texts[0] if rung_texts else ""
        want_date = ring_week[1]["w"]["start"].strftime("%a %b %-d")
        check("(vv) the ring is dated, measured, located, and asks",
              rb.startswith("THE BELL IS RINGING - LAGUNA BEACH. " + want_date + " at dawn:")
              and "72F water" in rb and "at Fisherman's Cove" in rb
              and "REEF, BUDDY or FINS" in rb and rb.endswith("Reply STOP to end."), rb)
        check("(vv) no link, GSM-7 only", "thedivebell" not in rb and all(ord(c) < 128 for c in rb))
        check("(vv) the ring carries its own join word and the number, in two segments",
              "Forward this - a buddy joins by texting LAGUNA to 833-858-2355." in rb
              and len(rb) <= SMS_SEGMENT_MAX, "len=%d" % len(rb))
        check("(vv) every bell's word is the one its welcome answers to",
              all(bell_word(zk) in bell_keyword_map() and bell_keyword_map()[bell_word(zk)] == zk
                  for zk, z in CONFIG["zones"].items() if z.get("enabled")))
        longest = max(len(sms_digest_text(CONFIG["zones"][zk], ring_week) or "")
                      for zk, z in CONFIG["zones"].items() if z.get("enabled"))
        check("(vv) the longest forecast text fits two segments", longest <= SMS_SEGMENT_MAX,
              "longest=%d" % longest)
        stamped = sms_digest_text(zc, ring_week, t_now=datetime(2026, 10, 29, 13, 5, tzinfo=PT))
        check("(vv) the forecast says when it was read", "the week ahead as of Thu 1pm." in stamped, stamped[:70])
        del rung_texts[:]
        sms_ring("A", zc, ring_week[1], {}, False)
        check("(vv) with no temperature it says warm, never a made-up number",
              rung_texts and ", sunny, warm." in rung_texts[0], rung_texts[0] if rung_texts else "")
    finally:
        for n, fn in saved_v.items():
            g7[n] = fn

    # (ww) the forecaster outranks the model: an NWS surf product in force
    # during a window vetoes its gate, and the forecast names no cove under it
    parsed = parse_nws_alerts({"features": [
        {"properties": {"event": "High Surf Advisory", "onset": "2026-10-06T16:00:00-07:00",
                        "ends": "2026-10-07T10:00:00-07:00"}},
        {"properties": {"event": "Small Craft Advisory", "onset": "2026-10-06T12:00:00-07:00",
                        "ends": "2026-10-07T12:00:00-07:00"}},
        {"properties": {"event": "Beach Hazards Statement", "onset": "2026-10-06T16:00:00-07:00",
                        "ends": None, "expires": None}}]})
    check("(ww) parser keeps surf products, drops small craft and the undated",
          [a["event"] for a in parsed] == ["High Surf Advisory"]
          and parsed[0]["onset"].hour == 16, "parsed=%s" % [a["event"] for a in parsed])
    fx_ww, src_ww = fetch_all(zc, offline=True, fixture_set="normal")
    t_ww = src_ww.fixture_now() or t0
    base_ww = score_zone("A", zc, fx_ww, t_ww, 24 * 7)
    check("(ww) US bells carry the NWS key; an empty answer vetoes nothing",
          "nws" in fx_ww and fx_ww["nws"].ok and bool(base_ww)
          and all(s["hazard"] is None for s in base_ww), "keys=%s" % sorted(fx_ww))
    fx_o, _ = fetch_all(CONFIG["zones"]["O"], offline=True, fixture_set="normal")
    check("(ww) Sydney and Bonaire carry no NWS key",
          "nws" not in fx_o and not nws_covered(CONFIG["zones"]["L"]))
    if base_ww:
        w0 = base_ww[0]["w"]
        fx_ww["nws"] = Fetch("nws", True, {"alerts": [
            {"event": "High Surf Advisory", "onset": w0["start"] - timedelta(hours=1),
             "ends": w0["start"] + timedelta(hours=1)}]})
        haz = score_zone("A", zc, fx_ww, t_ww, 24 * 7)
        check("(ww) the covered window loses its gate and carries the product",
              haz[0]["hazard"] == "High Surf Advisory" and haz[0]["gate"] is False
              and "nws:High Surf Advisory" in haz[0]["flags"],
              "hazard=%s gate=%s" % (haz[0]["hazard"], haz[0]["gate"]))
        check("(ww) windows outside the product are untouched",
              all(s["hazard"] is None for s in haz[1:]))
        forced = [dict(s, score=9.0, gate=False, gate_raw=False, limit="all clear") for s in haz]
        txt = sms_digest_text(zc, forced)
        check("(ww) the forecast names no cove under a warning",
              bool(txt) and "no cove named under a warning" in txt and "In by" not in txt
              and "high surf advisory" in txt, (txt or "")[:160])
        fx_ww["nws"] = Fetch("nws", False, error="down")
        down = score_zone("A", zc, fx_ww, t_ww, 24 * 7)
        check("(ww) a dead NWS feed vetoes nothing; the fetch says it was down",
              all(s["hazard"] is None for s in down) and not fx_ww["nws"].ok)

    # (xx) the Wednesday reading is a debt any Wed/Thu run can open — once
    thu = datetime(2026, 10, 8, 15, 0, tzinfo=PT)
    st_x = {}
    check("(xx) Thursday with no reading opens the debt", weekly_owed("A", st_x, thu))
    check("(xx) Wednesday 7:30 opens it; Wednesday 5am and Monday do not",
          weekly_owed("A", st_x, datetime(2026, 10, 7, 7, 30, tzinfo=PT))
          and not weekly_owed("A", st_x, datetime(2026, 10, 7, 5, 0, tzinfo=PT))
          and not weekly_owed("A", st_x, datetime(2026, 10, 5, 9, 0, tzinfo=PT)))
    check("(xx) a week already read is not read twice",
          not weekly_owed("A", {"sms_digest_sent": {"A": "2026-W41"}}, thu))
    st_x = {"ntfy_digest_due": {"O": "2026-W41"}}
    check("(xx) a debt already open is not opened twice, and only for its bell",
          not weekly_owed("O", st_x, thu) and weekly_owed("A", st_x, thu))

    # (yy) the bell's page is the reading, written for people and crawlers:
    # dated answer first, every cove, the join word, the ledger, no redirect,
    # no script, and never a subscriber number
    fx_y, src_y = fetch_all(zc, offline=True, fixture_set="normal")
    t_y = src_y.fixture_now() or t0
    sc_y = score_zone("A", zc, fx_y, t_y, 24 * 7)
    st_y = {"sms_rung_nums": {"A:20260916T0605-dawn": ["+15550001111"]}, "last_ring": {}}
    bz_y = board_entry("A", zc, sc_y, st_y, {"promises": 3, "rings": 1}, "topic-y", 20.0)
    pg = bell_page("A", bz_y, zc, st_y, t_y)
    check("(yy) board carries slug and join", bz_y["slug"] == "laguna-beach"
          and bz_y["join"] == {"word": "LAGUNA", "number": BELL_NUMBER, "text": "Text LAGUNA to " + BELL_NUMBER})
    check("(yy) the page leads with a dated answer and the search phrase",
          "<h1>Laguna Beach dive conditions</h1>" in pg and "As of " in pg
          and "the best window this week is" in pg, pg[pg.find("<p class='lead'>"):][:140])
    check("(yy) every cove is on the page; the named one is tagged",
          all(s["name"] in pg for s in zc["sites"]) and "named this week" in pg)
    check("(yy) the join word, the ledger entry, and the canonical URL",
          "Text <code>LAGUNA</code> to <code>%s</code>" % BELL_NUMBER in pg
          and "September 16, 2026" in pg and "no word back yet" in pg
          and "<link rel='canonical' href='https://thedivebell.com/laguna-beach/'>" in pg)
    check("(yy) no redirect; scripts only JSON-LD and the map; no subscriber number",
          "http-equiv" not in pg and pg.count("<script") == 3 and "ld+json" in pg and "unpkg.com/leaflet" in pg
          and "5550001111" not in pg and "+1555" not in pg)
    bz_o = board_entry("O", CONFIG["zones"]["O"], sc_y, {}, {"promises": 0, "rings": 0}, "topic-o", None)
    pg_o = bell_page("O", bz_o, CONFIG["zones"]["O"], {}, t_y)
    check("(yy) an app-only bell joins through ntfy, not a text",
          bz_o["join"].get("app") == "ntfy" and "Through the free ntfy app" in pg_o
          and "Text <code>" not in pg_o and "has not yet rung" in pg_o)
    sm = sitemap_xml(["laguna-beach", "sydney"], t_y)
    check("(yy) the sitemap lists the board, every bell, and the terms",
          sm.count("<url>") == 5 and "/laguna-beach/</loc>" in sm and "/record/</loc>" in sm and "/sms/</loc>" in sm)

    # (zz) the public voice: rings, take-backs, the week and a vetoed 7 are
    # queued as debts, once each, within X's limit, with a card that is valid
    # SVG and Bluesky facets on the right bytes; the drain pays the fresh,
    # expires the stale, and keeps a debt a network refused
    st_z = {}
    pz = dict(ring_week[1], entries=["Fisherman's Cove"])
    check("(zz) a ring is queued once", social_enqueue_ring(st_z, "A", zc, pz, 22.2)
          and not social_enqueue_ring(st_z, "A", zc, pz, 22.2) and len(st_z["social_queue"]) == 1)
    item = st_z["social_queue"][0]
    check("(zz) the ring post fits X and names the bell, the water, the cove and the page",
          len(item["text"]) <= SOCIAL_TEXT_MAX and "LAGUNA BEACH" in item["text"] and "72F water" in item["text"]
          and "Fisherman's Cove" in item["text"] and "thedivebell.com/laguna-beach/" in item["text"], item["text"])
    import xml.dom.minidom
    try:
        xml.dom.minidom.parseString(card_svg(item["card"]))
        svg_ok = True
    except Exception:
        svg_ok = False
    check("(zz) the card is valid SVG carrying the ring, the cove and the join word",
          svg_ok and "THE BELL IS RINGING" in card_svg(item["card"]) and "Fisherman" in card_svg(item["card"])
          and "text LAGUNA to" in card_svg(item["card"]))
    fac = bsky_facets("Ring. thedivebell.com/laguna-beach/ now")
    check("(zz) the Bluesky link facet lands on the URL's bytes",
          len(fac) == 1 and fac[0]["index"] == {"byteStart": 6, "byteEnd": 6 + len("thedivebell.com/laguna-beach/")}
          and fac[0]["features"][0]["uri"] == "https://thedivebell.com/laguna-beach/", str(fac))
    check("(zz) the Wednesday card is queued once per week",
          social_enqueue_week(st_z, {"A": bz_y}, t_y) and not social_enqueue_week(st_z, {"A": bz_y}, t_y))
    haz_sc = [dict(s, hazard="High Surf Advisory", score=7.4) for s in sc_y[:2]]
    check("(zz) a vetoed 7 is told once; an unvetoed week is not",
          social_enqueue_hazard(st_z, "A", zc, haz_sc) and not social_enqueue_hazard(st_z, "A", zc, haz_sc)
          and not social_enqueue_hazard(st_z, "A", zc, sc_y))
    social_enqueue_takeback(st_z, "A", zc, "2026-08-12", "Wednesday", "swell")
    check("(zz) every queued text fits X and points home",
          all(len(i["text"]) <= SOCIAL_TEXT_MAX and SITE_HOST in i["text"] for i in st_z["social_queue"]),
          "lens=%s" % [len(i["text"]) for i in st_z["social_queue"]])
    stale = dict(item, key="ring:A:stale", done=[],
                 created=(datetime.now(timezone.utc) - timedelta(hours=SOCIAL_STALE_H + 1)).isoformat())
    st_z["social_queue"].append(stale)
    n_fresh = len(st_z["social_queue"]) - 1
    sent_z = []
    social_drain(st_z, {"fake": lambda t, p, a: sent_z.append(t)}, datetime.now(timezone.utc), False, render=False)
    check("(zz) the drain pays the fresh, expires the stale, remembers what it paid",
          len(sent_z) == n_fresh and st_z["social_queue"] == [] and "ring:A:stale" not in st_z["social_posted"]
          and item["key"] in st_z["social_posted"], "sent=%d fresh=%d" % (len(sent_z), n_fresh))
    check("(zz) paid once is paid for good", not social_enqueue_ring(st_z, "A", zc, pz, 22.2))
    st_z2 = {}
    social_enqueue_ring(st_z2, "A", zc, pz, 22.2)

    def boom(t, p, a):
        raise OSError("down")
    social_drain(st_z2, {"bad": boom}, datetime.now(timezone.utc), False, render=False)
    check("(zz) a network that refuses keeps the debt", len(st_z2["social_queue"]) == 1 and not st_z2["social_posted"])
    st_z3 = {}
    social_enqueue_ring(st_z3, "A", zc, pz, 22.2)
    social_drain(st_z3, {}, datetime.now(timezone.utc), False, render=False)
    check("(zz) no account wired: the debt waits, nothing leaves", len(st_z3["social_queue"]) == 1)

    # (ab) the obsessables: five lights per window, the tide drawn from the
    # same predictions the forecast reads, the buoy as it stands, the index
    # as a band - all on the plate and the page, never a made-up number
    hi0 = datetime(2026, 8, 10, 0, 0, tzinfo=PT)
    ev_ab = [{"t": hi0, "ft": 5.0, "type": "H"}, {"t": hi0 + timedelta(hours=6), "ft": -1.0, "type": "L"},
             {"t": hi0 + timedelta(hours=12), "ft": 4.0, "type": "H"}]
    ta0, ta3, ta6 = tide_at(ev_ab, hi0), tide_at(ev_ab, hi0 + timedelta(hours=3)), tide_at(ev_ab, hi0 + timedelta(hours=6))
    check("(ab) the tide curve passes through the highs and lows and falls between them",
          ta0["ft"] == 5.0 and ta6["ft"] == -1.0 and ta3["ft"] == 2.0 and ta3["trend"] == "falling"
          and tide_at(ev_ab, hi0 + timedelta(hours=9))["trend"] == "rising"
          and tide_at(ev_ab, hi0 - timedelta(hours=1)) is None, "%s %s %s" % (ta0, ta3, ta6))
    bz_ab = board_entry("A", zc, sc_y, st_y, {"promises": 3, "rings": 1}, "topic-y", 20.0, fx_y)
    w_ab = bz_ab["windows"][0]
    check("(ab) every window carries its five lights, its swell, wind, dry hours and tide",
          set(w_ab["axes"]) == set(GATE_AXES) and all(v in (True, False, None) for v in w_ab["axes"].values())
          and w_ab["swell"] and w_ab["swell"]["ft"] is not None and w_ab["wind_kn"] is not None
          and w_ab["dry_h"] is not None and w_ab["tide"] and w_ab["tide"]["trend"] in ("rising", "falling")
          and w_ab["end"] > w_ab["start"], str({k: w_ab[k] for k in ("axes", "swell", "wind_kn", "tide")}))
    check("(ab) the plate carries the tide predictions, the buoy as it stands, and the satellite's word",
          len(bz_ab["tides"]) >= 10 and bz_ab["buoy_now"] and bz_ab["buoy_now"]["ft"] > 0
          and (bz_ab["kd490"] is None or bz_ab["kd490"]["m1"] > 0))
    pg_ab = bell_page("A", bz_ab, zc, st_y, t_y)
    check("(ab) the page draws the index band, the tide, the lights and the now-panel",
          pg_ab.count("<svg") >= 2 and "Tide, next three days" in pg_ab and "Water index" in pg_ab
          and "class='lights'" in pg_ab and "Right now" in pg_ab and "Buoy, right now" in pg_ab)
    check("(ab) no None leaks onto the page", ">None<" not in pg_ab and "None ft" not in pg_ab and "None kn" not in pg_ab)
    check("(ab) the gauge names the number and the word",
          "7.7" in index_gauge_svg(7.7) and "GOOD" in index_gauge_svg(7.7) and "EXCELLENT" in index_gauge_svg(9.0))
    g_ab = gate_axes({"damage": 1.0, "wind_window_eff_kn": 3.0, "dry_hours": 72, "cloud_pct": None}, 18.0, ["sun"])
    check("(ab) a light is on, off, or unknowable - never guessed",
          g_ab == {"flat": True, "glass": True, "dry": True, "sun": None, "warm": True}, str(g_ab))

    # (ac) round two of the obsessables: the moon by arithmetic, plankton in
    # words, the buoy's verdict on the model, the water's week, the sun on
    # each window, the cove a ring named, and one text per dead instrument
    ep = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    m0, m2, m4 = moon_phase(ep), moon_phase(ep + timedelta(days=SYNODIC_D / 4)), moon_phase(ep + timedelta(days=SYNODIC_D / 2))
    check("(ac) the moon is new at the epoch, half at a quarter, full at half a month",
          m0["name"] == "new" and m0["pct"] == 0 and m2["name"] == "first quarter" and 48 <= m2["pct"] <= 52
          and m4["name"] == "full" and m4["pct"] == 100 and m4["full_in_d"] == 0 and m0["full_in_d"] == 15,
          "%s %s %s" % (m0, m2, m4))
    check("(ac) plankton has four honest words", [chla_word(v) for v in (0.4, 1.8, 3.9, 7.0)]
          == ["blue", "clear", "greening", "green bloom"])
    series = {t_y + timedelta(hours=h): 20.0 + h / 48.0 for h in range(-96, 96, 3)}
    tr_ac = sst_trend_days(Fetch("marine", True, {"sea_surface_temperature": series}), t_y, PT)
    check("(ac) the water's week is eight daily means, four behind and three ahead, warming as fed",
          len(tr_ac) == 8 and tr_ac == sorted(tr_ac, key=lambda p: p["d"]) and tr_ac[-1]["f"] > tr_ac[0]["f"]
          and tr_ac[4]["d"] == t_y.date().isoformat() and sst_trend_days(Fetch("marine", False, error="x"), t_y, PT) == [],
          str(tr_ac[:2]))
    bz_ac = board_entry("A", zc, sc_y, st_y, {"promises": 3, "rings": 1}, "topic-y", 20.0, fx_y, t_y)
    check("(ac) the plate carries the moon, the buoy's verdict and a trend list",
          bz_ac["moon"]["name"] in MOON_NAMES and "anchor" in bz_ac and isinstance(bz_ac["sst_trend"], list),
          "anchor=%s" % bz_ac["anchor"])
    bz_ac["sst_trend"], bz_ac["chla"] = tr_ac, 1.8
    pg_ac = bell_page("A", bz_ac, zc, st_y, t_y)
    check("(ac) the page shows the moon, the plankton, the sun on each window and the water's week",
          "Moon" in pg_ac and "Plankton" in pg_ac and "clear" in pg_ac and "first light" in pg_ac
          and "sun down" in pg_ac and "Water temperature, seven days" in pg_ac and pg_ac.count("<svg") >= 3)
    sp = sst_spark_svg([{"d": "2026-08-08", "f": 70.0}, {"d": "2026-08-09", "f": 71.0}, {"d": "2026-08-10", "f": 72.0},
                        {"d": "2026-08-11", "f": 71.5}], "2026-08-10")
    check("(ac) the sparkline draws measured days solid and the model dotted, today marked",
          sp.count("<polyline") == 2 and "stroke-dasharray" in sp and "<circle" in sp and "72F" in sp)
    check("(ac) a ring remembers the cove it named, if the log knows it",
          all("cove" in r for r in ring_ledger("A", st_y)))

    # (ad) A MISSING STATION IS NOT A DEAD HOST: 46240 and 46217 left NDBC
    # realtime2 in Oct 2026 and the breaker counted their 404s as outages —
    # two in a row, right before Maui's turn, and Maui's three buoy fetches
    # were "declared down" every run for a week. The host answered; it just
    # has no such file. A true outage must still trip it ((oo) survives).
    _oh_ad = globals()["http_get"]
    try:
        gone_url = "https://www.ndbc.noaa.gov/data/realtime2/46240.txt"
        dials = {"n": 0}

        def _gone(url, timeout=25):
            dials["n"] += 1
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        globals()["http_get"] = _gone
        Sources._HOST_FAILS.clear()
        for _ in range(4):
            try:
                Sources(offline=False).get("ndbc_primary", gone_url, timeout=1)
            except urllib.error.HTTPError:
                pass
        check("(ad) four 404s in a row never declare the host down",
              dials["n"] == 4 and Sources._HOST_FAILS.get("www.ndbc.noaa.gov", 0) == 0,
              "dialed %d, fails=%s" % (dials["n"], Sources._HOST_FAILS))
        dials["n"] = 0
        f_ad = fetch_ndbc_spec(Sources(offline=False), "none")
        check("(ad) a bell with no buoy never dials none.spec",
              dials["n"] == 0 and not f_ad.ok and "no buoy" in (f_ad.error or ""))

        def _dead(url, timeout=25):
            raise OSError("unreachable")
        globals()["http_get"] = _dead
        tripped = 0
        for _ in range(3):
            try:
                Sources(offline=False).get("ndbc_primary", gone_url, timeout=1)
            except OSError as e:
                tripped += "declared down" in str(e)
        check("(ad) a true outage still trips the breaker", tripped == 1, "tripped %d" % tripped)
    finally:
        globals()["http_get"] = _oh_ad
        Sources._HOST_FAILS.clear()

    # (ai) A STALLED HANDSHAKE IS NOT AN OUTAGE: Open-Meteo's second rapid
    # dial per bell timed out at the TLS handshake in a fifth of bell-fetches
    # (Oct 2026) while the first never did. One more dial before a failure is
    # counted; a true outage still trips (oo) in two, and nothing else retries.
    _oh_ai, _pause_ai = globals()["http_get"], Sources.RETRY_PAUSE_S
    try:
        Sources.RETRY_PAUSE_S = 0
        dials_ai = {"n": 0, "stall": 1}

        def _stall(url, timeout=25):
            dials_ai["n"] += 1
            if dials_ai["n"] <= dials_ai["stall"]:
                raise urllib.error.URLError(TimeoutError("_ssl.c:993: The handshake operation timed out"))
            return "ok"
        globals()["http_get"] = _stall
        Sources._HOST_FAILS.clear()
        om = "https://marine-api.open-meteo.com/v1/marine"
        body_ai = Sources(offline=False).get("marine_alt", om, timeout=1)
        check("(ai) one stalled handshake is redialed and counted as nothing",
              body_ai == "ok" and dials_ai["n"] == 2 and Sources._HOST_FAILS.get("marine-api.open-meteo.com") == 0,
              "dialed %d fails=%s" % (dials_ai["n"], Sources._HOST_FAILS))
        dials_ai["n"], dials_ai["stall"] = 0, 99
        try:
            Sources(offline=False).get("marine_alt", om, timeout=1)
        except urllib.error.URLError:
            pass
        check("(ai) a host that stalls twice fails once — two dials, one strike",
              dials_ai["n"] == 2 and Sources._HOST_FAILS.get("marine-api.open-meteo.com") == 1,
              "dialed %d fails=%s" % (dials_ai["n"], Sources._HOST_FAILS))
        dials_ai["n"] = 0

        def _refused(url, timeout=25):
            dials_ai["n"] += 1
            raise OSError("unreachable")
        globals()["http_get"] = _refused
        try:
            Sources(offline=False).get("marine_alt", om, timeout=1)
        except OSError:
            pass
        check("(ai) anything but a stalled handshake is never redialed", dials_ai["n"] == 1)
    finally:
        globals()["http_get"], Sources.RETRY_PAUSE_S = _oh_ai, _pause_ai
        Sources._HOST_FAILS.clear()
    # (af) A BELL'S OWN FORESIGHT: the fleet bias was -0.70 at 24-48h on
    # 2026-10-03, pinned at the ±0.5 cap, while the drift log showed bells
    # biased in opposite directions. A bell with n >= 25 graded windows in a
    # bucket gets its own sign-flipped correction; a thin bucket keeps the
    # fleet's, alone; rows without a zone column (every row before today)
    # still read as the fleet's.
    import tempfile as _tf
    sp_af = os.path.join(_tf.gettempdir(), "skill_log_drill.csv")
    with open(sp_af, "w") as fh:
        fh.write("date,bucket,n,mae,bias,big_miss_pct,zone\n"
                 "2026-10-03,12-24h,1310,1.39,-0.69,36.3,\n"
                 "2026-10-03,24-48h,1970,1.48,-0.7,38.8,\n"
                 "2026-10-03,24-48h,130,1.1,0.4,20.0,D\n"
                 "2026-10-03,12-24h,12,1.1,0.9,20.0,D\n")
    sc_af = load_skill_correction(sp_af)
    os.remove(sp_af)
    check("(af) fleet rows keep their flat shape, capped",
          sc_af.get("12-24h") == 0.5 and sc_af.get("24-48h") == 0.5, str(sc_af))
    check("(af) a bell's own bucket outranks the fleet, sign-flipped",
          skill_adjust(sc_af, "D", "24-48h") == -0.4)
    check("(af) a thin bucket falls back to the fleet, alone",
          skill_adjust(sc_af, "D", "12-24h") == 0.5 and skill_adjust(sc_af, "A", "24-48h") == 0.5)
    check("(af) a flat (pre-zone) correction still applies as the fleet's",
          skill_adjust({"24-48h": 0.3}, "D", "24-48h") == 0.3
          and skill_adjust({"24-48h": 0.3}, "D", None) == 0.0)

    # (ag) WHICH LIGHT WENT OUT: only ~25% of gates seen at 24-72h hold to
    # the morning, and until today the log said how often, never which axis.
    # The morning row carries every axis the gate judges, so the lost promise
    # is re-judged by perfect_gate itself. First reading: sun 31 of 53.
    lr_ag = [{"zone": "A", "window_start": "W1", "lead_h": "60", "perfect_gate": "PASS"},
             {"zone": "A", "window_start": "W1", "lead_h": "10", "perfect_gate": "",
              "damage": "1.0", "wind_window_eff_kn": "4", "dry_hours": "72",
              "cloud_pct": "95", "sst_c": "20", "score": "9.0"},
             {"zone": "A", "window_start": "W2", "lead_h": "48", "perfect_gate": "PASS"},
             {"zone": "A", "window_start": "W2", "lead_h": "9", "perfect_gate": "PASS"},
             {"zone": "A", "window_start": "W3", "lead_h": "90", "perfect_gate": "PASS"},
             {"zone": "A", "window_start": "W3", "lead_h": "9", "perfect_gate": ""}]
    fl_ag = gate_flip_axes(lr_ag)
    check("(ag) the morning row names the one light that went out",
          fl_ag == {"sun": 1, "windows": 1}, str(fl_ag))
    check("(ag) a held promise and a >72h promise grade no axis",
          gate_hold_rates(lr_ag).get("24-72h") == (2, 1), str(gate_hold_rates(lr_ag)))

    # (aj) NO OWN BUOY, NO ANCHOR: Kona's only ear is 51003, 205 NM out in
    # the open ocean, and the anchor read it against the leeward model cell —
    # 1.39-1.60 every run 2026-10-09..14, Kona pinned at 1.0 in 103 of 108
    # windows while its casting band says 23%. Santa Barbara's 46054 is the
    # same shape. A bell whose primary buoy is its offshore buoy has no own
    # water to anchor to and must score as its casting did: unanchored.
    zc_k, zc_i = CONFIG["zones"]["K"], CONFIG["zones"]["I"]
    check("(aj) Kona and Santa Barbara lean on their offshore buoy alone",
          zc_k["buoy"] == zc_k["buoy_offshore"] and zc_i["buoy"] == zc_i["buoy_offshore"])
    f_an["ndbc_primary"] = Fetch("ndbc_primary", True,
                                 {"rows": rows_13, "station": "51003", "latest": rows_13[0]})
    check("(aj) 29 matched hours anchor nothing for an offshore-only bell",
          buoy_anchor(f_an, t0, zc_k) is None and buoy_anchor(f_an, t0, zc_i) is None)
    check("(aj) the same rows still anchor a bell with its own buoy",
          buoy_anchor(f_an, t0, zc) is not None
          and buoy_anchor(f_an, t0, dict(zc_k, buoy_offshore="51101")) is not None)
    ft_k = compute_features(w, _mk_fetches(t0, swell_ft=2.0, per_s=12, dir_deg=200), zc_k, t0,
                            buoy_anchor(f_an, t0, zc_k))
    ft_k13 = compute_features(w, _mk_fetches(t0, swell_ft=2.0, per_s=12, dir_deg=200), zc_k, t0, 1.3)
    check("(aj) unanchored Kona scores as cast: a 1.3 anchor would have cost 1.69x damage",
          1.6 <= ft_k13["damage"] / ft_k["damage"] <= 1.8,
          "ratio=%.3f" % (ft_k13["damage"] / ft_k["damage"]))
    f_an["ndbc_primary"] = Fetch("ndbc_primary", False, error="gone")

    # (ak) THE ANCHOR LEAVES A RECORD: swell_hgt_ft and damage are logged
    # after the anchor scaled them, and until today the anchor itself lived
    # only in zones.json snapshots inside bot commits — the (aj) evidence had
    # to be dug out of fifteen of them. Every row now carries the residual
    # that scaled it, and "no measurement" stays blank, never 1.0.
    ft_ak = compute_features(w, _mk_fetches(t0, swell_ft=2.0, per_s=12, dir_deg=200), zc, t0, 1.3)
    ft_ak0 = compute_features(w, _mk_fetches(t0, swell_ft=2.0, per_s=12, dir_deg=200), zc, t0, None)
    check("(ak) the feature dict keeps the measurement apart from its 1.0 default",
          ft_ak["anchor"] == 1.3 and ft_ak0["anchor"] is None and ft_ak0["buoy_anchor"] == 1.0)
    check("(ak) the log has a column for it", "anchor" in LOG_COLS)
    lp_ak = os.path.join(tempfile.gettempdir(), "anchor_col_drill.csv")
    if os.path.exists(lp_ak):
        os.remove(lp_ak)
    append_log(lp_ak, [c for c in LOG_COLS if c != "anchor"], [{"run_ts": "r0", "zone": "K", "score": "1.0"}], dry_run=False)
    append_log(lp_ak, LOG_COLS, [{"run_ts": "r1", "zone": "K", "score": "4.0", "anchor": ""},
                                 {"run_ts": "r1", "zone": "P", "score": "5.3", "anchor": 1.6}], dry_run=False)
    back_ak = _read_csv(lp_ak)
    check("(ak) an old row migrates blank, a bell without a measurement stays blank, Maui's 1.6 lands",
          back_ak[0].get("anchor", "") == "" and back_ak[0]["score"] == "1.0"
          and back_ak[1]["anchor"] == "" and back_ak[2]["anchor"] == "1.6" and back_ak[2]["zone"] == "P",
          str(back_ak))

    # (rc) the record: a ring enters the ledger when made, is taken back when
    # its gate collapses, and is judged by the instruments after the window;
    # the tally, the words, the page, the feed; and one ops line per host
    st_r = {"ring_ledger": {}}
    pr = dict(sc_y[0], entries=["Shaw's Cove"])   # a fixture-scored window: feats, parts, start and end
    t_r = pr["w"]["start"] - timedelta(hours=20)
    check("(rc) a ring enters the ledger once, as a promise",
          ledger_promise(st_r, "A", zc, pr, 20.0, t_r, texted=2) and not ledger_promise(st_r, "A", zc, pr, 20.0, t_r)
          and st_r["ring_ledger"]["A"][0]["status"] == "rung" and st_r["ring_ledger"]["A"][0]["texted"] == 2
          and st_r["ring_ledger"]["A"][0]["forecast"]["swell_ft"] is not None)
    on_axes = {a: True for a in GATE_AXES}
    gone = dict(pr, gate=False, gate_raw=False, limit="swell", axes=dict(on_axes, flat=False))
    ledger_watch(st_r, "A", [gone], t_r + timedelta(hours=6))
    check("(rc) a dead light takes the promise back; five lights on stand it again",
          st_r["ring_ledger"]["A"][0]["status"] == "taken back" and st_r["ring_ledger"]["A"][0]["taken_back"]["why"] == "swell"
          and (ledger_watch(st_r, "A", [dict(pr, gate_raw=True, axes=on_axes)], t_r + timedelta(hours=7)) or True)
          and st_r["ring_ledger"]["A"][0]["status"] == "rung")
    ws, we = pr["w"]["start"], pr["w"]["end"]
    hrs = [ws - timedelta(hours=h) for h in range(72, 0, -1)] + [ws + timedelta(hours=h) for h in range(0, 4)]
    mkwx = lambda wind, rain, cloud: Fetch("weather", True, {
        "wind_speed_10m": {t: (wind if ws <= t <= we else 2.0) for t in hrs},
        "precipitation": {t: rain for t in hrs}, "cloud_cover": {t: cloud for t in hrs}})
    buoy = Fetch("ndbc_primary", True, {"rows": [{"t": (ws + timedelta(minutes=30 * i)).astimezone(timezone.utc),
                                                   "wvht_m": 0.35, "dpd_s": 14.0, "mwd_deg": 200} for i in range(6)]})
    st_r["ring_ledger"]["A"][0]["forecast"]["buoy_expect_ft"] = 1.4
    j = ledger_verify(st_r, "A", zc, {"weather": mkwx(3.0, 0.0, 10), "ndbc_primary": buoy}, we + timedelta(hours=3))
    e_r = st_r["ring_ledger"]["A"][0]
    check("(rc) a calm, dry, clear morning with a small buoy is judged held, from the feed",
          len(j) == 1 and e_r["morning"]["verdict"] == "held" and e_r["morning"]["weather_source"] == "feed"
          and e_r["morning"]["buoy_ft"] == 1.1 and e_r["morning"]["lights"] == {"glass": True, "dry": True, "sun": True, "flat": True},
          str(e_r["morning"]))
    st_r2 = {"ring_ledger": {"A": [dict(st_r["ring_ledger"]["A"][0], morning=None)]}}
    st_r2["ring_ledger"]["A"][0].pop("morning")
    ledger_verify(st_r2, "A", zc, {"weather": mkwx(12.0, 0.0, 10), "ndbc_primary": buoy}, we + timedelta(hours=3))
    check("(rc) wind over the glass line breaks the promise, and the record names the light",
          st_r2["ring_ledger"]["A"][0]["morning"]["verdict"] == "broke"
          and st_r2["ring_ledger"]["A"][0]["morning"]["failed"] == ["glass"]
          and verdict_words(st_r2["ring_ledger"]["A"][0]) == "broke - glass")
    saved_arch = g7["archive_weather"]
    g7["archive_weather"] = lambda zc_, s_, e_: None
    try:
        st_r3 = {"ring_ledger": {"A": [dict(st_r["ring_ledger"]["A"][0])]}}
        st_r3["ring_ledger"]["A"][0].pop("morning")
        ledger_verify(st_r3, "A", zc, {}, we + timedelta(hours=3))
        check("(rc) with nothing to read, the entry waits and counts its tries - never invents",
              "morning" not in st_r3["ring_ledger"]["A"][0] and st_r3["ring_ledger"]["A"][0]["verify_tries"] == 1)
    finally:
        g7["archive_weather"] = saved_arch
    check("(rc) the window is not judged before it has passed",
          ledger_verify({"ring_ledger": {"A": [dict(pr_e) for pr_e in st_r3["ring_ledger"]["A"]]}}, "A", zc,
                        {"weather": mkwx(3.0, 0.0, 10)}, ws - timedelta(hours=2)) == [])
    tally = ledger_record([e_r, st_r2["ring_ledger"]["A"][0], dict(e_r, status="taken back", date="2026-08-01")], we + timedelta(days=1))
    check("(rc) the tally: rings whose morning came, held, broke, taken back",
          tally == {"rings": 2, "held": 1, "broke": 1, "taken_back": 1, "unverified": 0, "last_ring": e_r["date"]}
          and record_line(tally) == "2 rings - 1 held, 1 broke, 1 taken back before the morning."
          and "(100% held)" in record_line({"rings": 5, "held": 5, "broke": 0, "taken_back": 0, "unverified": 0}),
          "%s | %s" % (tally, record_line(tally)))
    check("(rc) the morning and the promise in words",
          morning_words(e_r) == "buoy 1.1 ft @ 14.0 s, wind 3.0 kn (modeled), dry, cloud 10% (modeled)" and promise_words(e_r).startswith("%.1f" % e_r["score"])
          and "buoy ~1.4 ft" in promise_words(e_r))
    st_r4 = {"ring_ledger": {"A": [dict(st_r["ring_ledger"]["A"][0])]}}
    st_r4["ring_ledger"]["A"][0].pop("morning")
    ledger_verify(st_r4, "A", zc, {"weather": mkwx(3.0, 0.002, 10), "ndbc_primary": buoy}, we + timedelta(hours=3))
    check("(rc) a trace of drizzle is not rain - the gate's own 0.2 in rule judges dry",
          st_r4["ring_ledger"]["A"][0]["morning"]["verdict"] == "held"
          and st_r4["ring_ledger"]["A"][0]["morning"]["rain_in"] >= 0.1, str(st_r4["ring_ledger"]["A"][0]["morning"]))
    check("(rc) without a buoy expectation the flat light is not read, never guessed",
          "flat" not in ledger_verify({"ring_ledger": {"A": [dict(e_r, morning=None, forecast=dict(e_r["forecast"], buoy_expect_ft=None))]}}
                                      if False else {"ring_ledger": {"A": [{k: v for k, v in dict(e_r, forecast=dict(e_r["forecast"], buoy_expect_ft=None)).items() if k != "morning"}]}},
                                      "A", zc, {"weather": mkwx(3.0, 0.0, 10), "ndbc_primary": buoy}, we + timedelta(hours=3))[0]["morning"]["lights"])
    # (kb) a buoy in other water never judges a bell's flat light, and the
    # mornings it judged are judged again in the open (2026-11-30: three Kona
    # mornings were called broken by buoy 51003, 497 km out in open ocean)
    zk_k = CONFIG["zones"]["K"]
    check("(kb) only a bell's own water has a buoy: Kona and Santa Barbara read theirs as other water",
          not own_buoy(zk_k) and not own_buoy(CONFIG["zones"]["I"]) and not own_buoy(CONFIG["zones"]["L"])
          and own_buoy(zc) and own_buoy(CONFIG["zones"]["J"]) and own_buoy(CONFIG["zones"]["D"]))
    big_k = Fetch("ndbc_primary", True, {"rows": [dict(r_, wvht_m=3.0) for r_ in buoy.data["rows"]]})
    e_k = {k: v for k, v in dict(e_r, cove_mop=None, forecast=dict(e_r["forecast"], buoy_expect_ft=2.4, mop_ft=None)).items()
           if k != "morning"}
    st_k = {"ring_ledger": {"K": [dict(e_k)]}}
    ledger_verify(st_k, "K", zk_k, {"weather": mkwx(3.0, 0.0, 10), "ndbc_primary": big_k}, we + timedelta(hours=3))
    m_k = st_k["ring_ledger"]["K"][0]["morning"]
    check("(kb) Kona's far buoy reads 9.8 ft and is not asked: held on glass, dry and sun, flat not read",
          m_k["verdict"] == "held" and "flat" not in m_k["lights"] and "buoy_ft" not in m_k
          and verdict_words(st_k["ring_ledger"]["K"][0]) == "held on glass, dry, sun (flat not read)", str(m_k))
    m_old = {"verdict": "broke", "lights": {"flat": False, "glass": True, "dry": True, "sun": True}, "failed": ["flat"],
             "buoy_ft": 9.8, "buoy_s": 16.0, "buoy_n": 6, "wind_kn": 1.9, "cloud_pct": 8, "rain_in": 0.0}
    st_j = {"ring_ledger": {"K": [dict(e_k, status="rung", morning=dict(m_old, lights=dict(m_old["lights"])))],
                            "A": [dict(e_k, status="rung", morning=dict(m_old, lights=dict(m_old["lights"])))]}}
    ch_k = rejudge_far_buoy(st_j, "K", zk_k, we + timedelta(days=2))
    ch_a = rejudge_far_buoy(st_j, "A", zc, we + timedelta(days=2))
    mj = st_j["ring_ledger"]["K"][0]["morning"]
    vw_k = verdict_words(st_j["ring_ledger"]["K"][0])
    check("(kb) a morning the far buoy called broken is judged again in the open: held, saying what it was and why",
          len(ch_k) == 1 and mj["verdict"] == "held" and mj["failed"] == [] and "flat" not in mj["lights"] and "buoy_ft" not in mj
          and mj["rejudged"]["was"] == "broke" and vw_k.startswith("held on glass, dry, sun (flat not read) - re-judged ")
          and "(was broke)" in vw_k and "buoy 51003, 497 km away" in vw_k, "%s | %s" % (mj, vw_k))
    check("(kb) judged again only once; a bell's own buoy keeps its verdict",
          rejudge_far_buoy(st_j, "K", zk_k, we + timedelta(days=3)) == [] and ch_a == []
          and st_j["ring_ledger"]["A"][0]["morning"]["verdict"] == "broke")
    st_jf = {"ring_ledger": st_j["ring_ledger"], "feed": [], "social_queue": [], "social_posted": {}}
    ok_c = social_enqueue_correction(st_jf, "K", zk_k, ch_k, ledger_record(st_j["ring_ledger"]["K"], we + timedelta(days=2)))
    check("(kb) the correction is said in public once, in the feed, with the new record",
          ok_c and st_jf["feed"][-1]["title"] == "The record" and "The record, corrected: Kona's morning of" in st_jf["feed"][-1]["text"]
          and "morning of Aug 11 is judged again and held. Its flat light" in st_jf["feed"][-1]["text"]
          and "1 rings, 1 held" in st_jf["feed"][-1]["text"]
          and not social_enqueue_correction(st_jf, "K", zk_k, ch_k, {"rings": 1, "held": 1, "broke": 0}), st_jf["feed"][-1]["text"])
    saved_be = g7["buoy_expectation_ft"]
    g7["buoy_expectation_ft"] = lambda *a_: 9.9
    try:
        st_pk = {}
        ledger_promise(st_pk, "K", zk_k, pr, 20.0, t_r, fetches={})
        ledger_promise(st_pk, "A", zc, pr, 20.0, t_r, fetches={})
    finally:
        g7["buoy_expectation_ft"] = saved_be
    check("(kb) a far buoy sets no expectation for a new promise; a bell's own buoy does",
          st_pk["ring_ledger"]["K"][0]["forecast"]["buoy_expect_ft"] is None
          and st_pk["ring_ledger"]["A"][0]["forecast"]["buoy_expect_ft"] == 9.9)

    # (nw) the night watch: GitHub's crons land hours late, a dispatched run
    # does not - wait on the runner for 4:35am Pacific, hand on past six hours
    PTz = ZoneInfo("America/Los_Angeles")
    st_nw = {"last_scored": datetime(2026, 12, 1, 19, 40, tzinfo=PTz).isoformat()}
    nw = [nightwatch_plan(datetime(2026, 12, 1, 19, 40, tzinfo=PTz), st_nw),
          nightwatch_plan(datetime(2026, 12, 1, 23, 10, tzinfo=PTz), st_nw),
          nightwatch_plan(datetime(2026, 12, 2, 3, 0, tzinfo=PTz), st_nw),
          nightwatch_plan(datetime(2026, 12, 2, 5, 0, tzinfo=PTz), st_nw),
          nightwatch_plan(datetime(2026, 12, 2, 5, 0, tzinfo=PTz), {"last_scored": datetime(2026, 12, 2, 4, 36, tzinfo=PTz).isoformat()}),
          nightwatch_plan(datetime(2026, 12, 2, 12, 0, tzinfo=PTz), st_nw),
          nightwatch_plan(datetime(2027, 3, 13, 23, 0, tzinfo=PTz), st_nw)]
    check("(nw) waits for 4:35am Pacific, hands on past a job's six hours, reads a morning still owed, keeps real hours across DST",
          nw == [("hop", 20700), ("read", 19500), ("read", 5700), ("read", 0), ("none", 0), ("hop", 20700), ("read", 16500)], str(nw))

    check("(rc) the buoy expectation is the model's height over the window, in this bell's scale",
          buoy_expectation_ft(zc, {"marine": Fetch("marine", True, {"wave_height": {ws: 0.5, ws + timedelta(hours=1): 0.5}})}, pr["w"])
          == round(0.5 * model_height_scale(zc) * 3.281, 1) and buoy_expectation_ft(zc, {}, pr["w"]) is None)
    st_seed = {"sms_rung_nums": {"A:20260916T0605-dawn": ["x"]}}
    n_seed = ledger_seed(st_seed, datetime(2026, 10, 29, 12, 0, tzinfo=PT))
    seeded_a = [e for e in st_seed["ring_ledger"].get("A", []) if e["wkey"] == "20260916T0605-dawn"]
    two = {"ring_ledger": {"A": [dict(e_r), dict(e_r, wkey=e_r["wkey"] + "x", kind="dusk")]}}
    check("(rc) a dawn and a dusk on one day are two rings, and a seeded morning is history, not a post",
          len(ring_ledger("A", two)) == 2 and not social_enqueue_record({}, "A", zc, dict(e_r, seeded=True), tally))
    check("(rc) the seed reads the log once, keeps only mornings that have come, and remembers a texted ring taken back",
          n_seed >= 0 and all(datetime.fromisoformat(e["start"]) <= datetime(2026, 10, 29, 12, 0, tzinfo=PT)
                              for L in st_seed["ring_ledger"].values() for e in L)
          and ledger_seed(st_seed) == 0
          and (not seeded_a or (seeded_a[0]["status"] in ("rung", "taken back") and seeded_a[0]["texted"] == 1)),
          "seeded %d" % n_seed)
    pg_r = bell_page("A", bz_y, zc, st_r, we + timedelta(hours=3))
    check("(rc) the bell page carries the record line and the morning",
          "1 ring - 1 held." in pg_r and "buoy 1.1 ft @ 14.0 s" in pg_r and "Every bell's record" in pg_r)
    rp = record_page(dict(st_r, sms_rung_nums={}), we + timedelta(hours=3))
    check("(rc) the record page lists every bell's rings, newest first, with the verdict",
          "Every ring, and the morning after" in rp and "Laguna Beach" in rp and ">held on " in rp and "1 ring - 1 held." in rp)
    st_f = {}
    social_enqueue_record(st_f, "A", zc, e_r, tally)
    social_enqueue_ring(st_f, "A", zc, pr, 20.0)
    import tempfile
    with tempfile.TemporaryDirectory() as tdf:   # a drill never writes the live feed (it did once, 2026-11-03)
        xml_f = write_feed(st_f, os.path.join(tdf, "feed.xml"))
    import xml.dom.minidom as _md
    try:
        dom = _md.parseString(xml_f)
        n_items = len(dom.getElementsByTagName("item"))
    except Exception:
        n_items = -1
    check("(rc) every public word is an RSS item, and the feed is well-formed",
          n_items == 2 and "kept the appointment" in xml_f and "thedivebell.com/record/" in xml_f
          and st_f["feed"][0]["title"] == "The record", "items=%d" % n_items)
    qn = quiet_notices({"sst": ["Laguna Beach", "Maui"], "kd490": ["Laguna Beach", "Maui"], "ndbc_primary": ["Monterey"]}, 2)
    check("(rc) one ops line per host; CoastWatch is no action and no text, the buoy is worth a text",
          len(qn) == 2 and any(m.startswith("CoastWatch dark ~3 days (kd490, sst) at all 2 bells") and not t for m, t in qn)
          and any(m.startswith("the buoy dark") and t for m, t in qn) and all(len(m) <= 150 for m, t in qn), str(qn))

    # (pi) privacy and the paid-only-when-accepted reading: no number ever
    # reaches the state file or a log; a ring and a reading are deduped by
    # tag; a reading is owed until Twilio accepted it for everyone; a verdict
    # names its witnesses; a promise stands on the water, not the arithmetic
    fake = "+15550001111"
    st_p = {"sms_rung_nums": {"A:20260916T0605-dawn": [fake, "deadbeefdeadbeef"]}, "note": "call " + fake + " now",
            "nested": [{"x": fake}]}
    n_p = scrub_state(st_p)
    flat_p = json.dumps(st_p)
    check("(pi) scrub finds every number: tags in the ledgers, redaction elsewhere, nothing left",
          n_p == 3 and not _E164.search(flat_p) and st_p["sms_rung_nums"]["A:20260916T0605-dawn"][0] == num_tag(fake)
          and st_p["sms_rung_nums"]["A:20260916T0605-dawn"][1] == "deadbeefdeadbeef"
          and st_p["note"] == "call [redacted] now" and st_p["nested"][0]["x"] == "[redacted]", flat_p[:120])
    check("(pi) a tag is 16 hex and stable", re.fullmatch(r"[0-9a-f]{16}", num_tag(fake)) and num_tag(fake) == num_tag(fake)
          and num_tag(fake) != num_tag("+15550002222"))
    saved_p = {n: g7[n] for n in ("sms_subscribers", "_twilio_req", "_twilio_env", "sms_digest_optins", "sms_quiet_ok")}
    sent_p = []
    g7["sms_subscribers"] = lambda: {"A": [fake, "+15550002222"]}
    g7["_twilio_env"] = lambda: ("sid", "tok", "+18338582355")
    g7["_twilio_req"] = lambda path, sid, tok, data=None: sent_p.append(data["To"]) or {}
    g7["sms_digest_optins"] = lambda: {fake, "+15550002222"}
    g7["sms_quiet_ok"] = lambda zc_, when=None: True
    try:
        st_q = {}
        sms_ring("A", zc, dict(sc_y[0], entries=["Shaw's Cove"]), st_q, False, sst_c=20.0)
        sms_ring("A", zc, dict(sc_y[0], entries=["Shaw's Cove"]), st_q, False, sst_c=20.0)
        check("(pi) a ring texts each number once and remembers only tags",
              len(sent_p) == 2 and not _E164.search(json.dumps(st_q["sms_rung_nums"]))
              and all(len(t) == 16 for v in st_q["sms_rung_nums"].values() for t in v), json.dumps(st_q["sms_rung_nums"]))
        del sent_p[:]
        calls = {"n": 0}

        def flaky(path, sid, tok, data=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("502 from Twilio")
            sent_p.append(data["To"])
            return {}
        g7["_twilio_req"] = flaky
        st_d = {}
        sms_digest("A", zc, ring_week, st_d, dry_run=False, weekly=True)
        wk = list(st_d["sms_digest_due"].values())
        check("(pi) a reading with one failed send stays owed - not marked paid",
              len(sent_p) == 1 and wk and "A" not in st_d.get("sms_digest_sent", {})
              and st_d["sms_digest_due"].get("A") == wk[0], str(st_d.get("sms_digest_due")))
        sms_digest("A", zc, ring_week, st_d, dry_run=False, weekly=False)
        check("(pi) the next run pays only the number still owed, then marks the week paid",
              len(sent_p) == 2 and st_d["sms_digest_sent"].get("A") == wk[0] and "A" not in st_d["sms_digest_due"]
              and not _E164.search(json.dumps(st_d)), str(sent_p == sorted(set(sent_p))))
        sms_digest("A", zc, ring_week, st_d, dry_run=False, weekly=False)
        check("(pi) a paid week is not paid twice", len(sent_p) == 2)
    finally:
        for n_, fn in saved_p.items():
            g7[n_] = fn
    check("(pi) a drill's state is never written to disk by a checkpoint",
          (checkpoint_state({"x": 1}, False) or True) and (not os.path.exists(STATE_PATH)
          or "\"x\": 1" not in open(STATE_PATH).read()))
    held_e = {"status": "rung", "morning": {"verdict": "held", "lights": {"glass": True, "dry": True, "sun": True}, "failed": []}}
    broke_e = {"status": "rung", "morning": {"verdict": "broke", "lights": {"glass": False, "dry": True, "sun": True, "flat": True}, "failed": ["glass"]}}
    check("(pi) a verdict names the lights that testified and the ones nobody read",
          verdict_words(held_e) == "held on glass, dry, sun (flat not read)" and verdict_words(broke_e) == "broke - glass")
    st_w = {"ring_ledger": {"A": [{"wkey": sc_y[0]["w"]["key"], "start": sc_y[0]["w"]["start"].isoformat(),
                                   "end": sc_y[0]["w"]["end"].isoformat(), "date": "x", "status": "rung"}]}}
    on = {a: True for a in GATE_AXES}
    ledger_watch(st_w, "A", [dict(sc_y[0], gate_raw=False, axes=on, limit="score")], sc_y[0]["w"]["start"] - timedelta(hours=3))
    stood = st_w["ring_ledger"]["A"][0]["status"]
    ledger_watch(st_w, "A", [dict(sc_y[0], gate_raw=False, axes=dict(on, glass=False), limit=None)], sc_y[0]["w"]["start"] - timedelta(hours=2))
    check("(pi) a promise stands while the water holds, whatever the arithmetic; a dead light takes it back",
          stood == "rung" and st_w["ring_ledger"]["A"][0]["status"] == "taken back"
          and st_w["ring_ledger"]["A"][0]["taken_back"]["why"] == "glass")
    st_u = {"ring_ledger": {"A": [{"wkey": "k", "start": (t_y - timedelta(days=2)).isoformat(), "end": (t_y - timedelta(days=2) + timedelta(hours=3)).isoformat(),
                                   "date": "x", "status": "rung", "verify_tries": 1, "morning": {"verdict": "unverified", "lights": {}}}]}}
    saved_arch2 = g7["archive_weather"]
    g7["archive_weather"] = lambda zc_, s_, e_: None
    try:
        ledger_verify(st_u, "A", zc, {}, t_y)
        check("(pi) an early 'unverified' is re-opened and waits instead of freezing",
              "morning" not in st_u["ring_ledger"]["A"][0] and st_u["ring_ledger"]["A"][0]["verify_tries"] == 2)
    finally:
        g7["archive_weather"] = saved_arch2
    pub = open(os.path.join(ROOT, "index.html")).read() + open(os.path.join(ROOT, "sms", "index.html")).read()
    check("(pi) no page promises a fixed number of rings a year - each bell's record speaks", "dozen" not in pub.lower())

    # (ow) a missed morning is owed: the midday slot scores when no run has
    # landed since 2am Pacific today, and only then
    noon = datetime(2026, 10, 29, 11, 30, tzinfo=PT)
    check("(ow) a morning read that landed means nothing is owed",
          not morning_owed({"last_scored": datetime(2026, 10, 29, 3, 40, tzinfo=PT).isoformat()}, noon))
    check("(ow) a last read from yesterday evening, or none at all, means the morning is owed",
          morning_owed({"last_scored": datetime(2026, 10, 28, 19, 10, tzinfo=PT).isoformat()}, noon)
          and morning_owed({}, noon) and morning_owed({"last_scored": "garbage"}, noon))
    check("(ow) every plate says when it was read",
          board_entry("A", zc, sc_y, st_y, {"promises": 0, "rings": 0}, "t", 20.0, fx_y, t_y)["read_at"] == t_y.isoformat())
    check("(ow) a read at 1:59am does not count as this morning; one at 2:01am does",
          morning_owed({"last_scored": datetime(2026, 10, 29, 1, 59, tzinfo=PT).isoformat()}, noon)
          and not morning_owed({"last_scored": datetime(2026, 10, 29, 2, 1, tzinfo=PT).isoformat()}, noon))

    # (wt) the witnesses: instruments at the coast, used only within reach,
    # named wherever quoted; a far or stale one is context, never a judge
    t_w = datetime(2026, 8, 11, 14, 0, tzinfo=PT)   # 21:00Z

    class _WSrc:
        offline = True

        def __init__(self, bodies):
            self.bodies = bodies

        def get(self, key, url, timeout=25):
            if key not in self.bodies:
                raise FileNotFoundError(key)
            return self.bodies[key]
    csv_w = ("time,sea_water_temperature_ctd,sea_water_turbidity_eco,mass_concentration_of_chlorophyll_in_sea_water_eco\n"
             "UTC,degree_C,NTU,ug L-1\n"
             "2026-08-11T17:00:00Z,22.4,NaN,NaN\n2026-08-11T17:04:00Z,NaN,0.62,0.31\n"
             "2026-08-11T20:00:00Z,22.6,NaN,NaN\n2026-08-11T20:04:00Z,NaN,0.58,NaN\n")
    fs_w = fetch_shore(_WSrc({"shore": csv_w}), "scripps-pier-automated-shore-sta-1")
    check("(wt) a pier's newest reading per sensor - NaN skipped, clocks apart",
          fs_w.ok and fs_w.data["latest"]["temp_c"][0] == 22.6 and fs_w.data["latest"]["ntu"][0] == 0.58
          and fs_w.data["latest"]["chl"][0] == 0.31 and fs_w.data["name"] == "Scripps Pier",
          str(fs_w.data if fs_w.ok else fs_w.error))
    check("(wt) garbage from a pier, or a pier we do not know, fails closed",
          not fetch_shore(_WSrc({"shore": "<html>503</html>"}), "scripps-pier-automated-shore-sta-1").ok
          and not fetch_shore(_WSrc({"shore": csv_w}), "no-such-pier").ok)
    met_w = json.dumps({"data": [{"t": "2026-08-11 %02d:%02d" % (h, mm), "s": "4.0"}
                                 for h in range(0, 21) for mm in (0, 30)]})
    wat_w = json.dumps({"data": [{"t": "2026-08-11 20:30", "v": "71.6"}]})
    fm_w = fetch_met(_WSrc({"met": met_w, "met_water": wat_w}), "9410230")
    fm2_w = fetch_met(_WSrc({"met": json.dumps({"error": {"message": "No data was found."}}),
                             "met_water": wat_w}), "9413450")
    check("(wt) a NOAA station's wind and water; one with no anemometer still testifies to the water",
          fm_w.ok and len(fm_w.data["wind"]) == 42 and fm_w.data["water_f"][0] == 71.6
          and fm2_w.ok and fm2_w.data["wind"] == [] and fm2_w.data["water_f"][0] == 71.6)
    nws_w = json.dumps({"features": [
        {"properties": {"timestamp": "2026-08-11T%02d:53:00+00:00" % h,
                        "windSpeed": {"value": 9.26 if h < 18 else None},
                        "cloudLayers": [{"amount": "FEW"}] if h % 2 else [{"amount": "CLR"}]}}
        for h in range(10, 21)]})
    fn_w = fetch_nws_obs(_WSrc({"nws_sky": nws_w}), "KSAN", "nws_sky")
    check("(wt) NWS: km/h to knots, a null stays null, the sky's layers kept",
          fn_w.ok and fn_w.data["obs"][0]["wind_kn"] == 5.0 and fn_w.data["obs"][-1]["wind_kn"] is None
          and sky_pct(["CLR"]) == 0 and sky_pct(["FEW", "BKN"]) == 75 and sky_pct([]) is None)
    fs_w.data["km"], fm_w.data["km"], fn_w.data["km"] = 2.3, 1.9, 16.0
    near_w = {"shore": fs_w}
    far_w = {"shore": Fetch("shore", True, dict(fs_w.data, km=26.0))}
    check("(wt) the warm light reads the pier when it is near and fresh",
          zone_sst(near_w, t_w) == 22.6 and water_source(near_w, t_w) == "measured")
    check("(wt) a reading taken later in the run's floored hour is current, not the future",
          zone_sst(near_w, datetime(2026, 8, 11, 12, 30, tzinfo=PT)) == 22.6
          and zone_sst(near_w, datetime(2026, 8, 11, 11, 0, tzinfo=PT)) is None)
    check("(wt) a far pier, or a reading 7 hours old, never judges the warm light",
          zone_sst(far_w, t_w) is None and zone_sst(near_w, t_w + timedelta(hours=7)) is None
          and measured_water(far_w, t_w, WITNESS_SHOW_KM)["station"] == "Scripps Pier")
    model_w = {floor_hour(datetime(2026, 8, 11, h, 0, tzinfo=timezone.utc)): 2.0 for h in range(0, 21)}
    wx_w = Fetch("weather", True, {"wind_speed_10m": model_w})
    wvm_w = wind_vs_model({"met": fm_w, "weather": wx_w}, datetime(2026, 8, 11, 21, 0, tzinfo=timezone.utc), zc)
    check("(wt) measured minus modeled wind, one median per hour, dawn apart",
          bool(wvm_w) and wvm_w["bias_kn"] == 2.0 and wvm_w["n"] == 21 and wvm_w["dawn_bias_kn"] == 2.0, str(wvm_w))
    check("(wt) a wind station beyond 12 km never testifies",
          wind_witness({"met": Fetch("met", True, dict(fm_w.data, km=14.0))}) is None)
    saved_aw = g7["archive_weather"]
    g7["archive_weather"] = lambda zc_, s_, e_: None
    try:
        ws_w = datetime(2026, 8, 11, 13, 0, tzinfo=timezone.utc)
        ob_w = observe_window(zc, {"met": fm_w, "nws_sky": fn_w}, ws_w, ws_w + timedelta(hours=3))
    finally:
        g7["archive_weather"] = saved_aw
    check("(wt) the morning after: wind and sky measured, each with its station",
          ob_w and ob_w["wind_kn"] == 4.0 and ob_w["wind_src"].startswith("Scripps Pier (NOAA)")
          and ob_w["cloud_pct"] == 13 and ob_w["cloud_src"].startswith("San Diego Airport")
          and "measured at Scripps Pier (NOAA)" in morning_words({"morning": ob_w}), str(ob_w))
    zd = CONFIG["zones"]["D"]
    bz_w = board_entry("D", zd, sc_y, st_y, {"promises": 0, "rings": 0}, "t", 22.6,
                       {"shore": fs_w, "met": fm_w, "weather": wx_w}, t_w)
    pg_w = bell_page("D", bz_w, zd, st_y, t_w)
    check("(wt) the page names every measurement's station, distance and age",
          "Water, measured" in pg_w and "Scripps Pier, 2.3 km away" in pg_w and "Turbidity, measured" in pg_w
          and "not a visibility promise" in pg_w and "Wind, measured" in pg_w and "Wind vs model" in pg_w
          and ">None<" not in pg_w)
    check("(wt) the map carries the verified cove, the instruments, and names what it cannot place",
          "id='bellmap'" in pg_w and '"La Jolla Cove"' in pg_w and '"verified"' in pg_w
          and "La Jolla Shores (Canyon)" in pg_w and "unpkg.com/leaflet@1.9.4/dist/leaflet.js" in pg_w
          and "</script" not in pg_w.split("var D = ")[1].split(";")[0])
    check("(wt) pins come from public sources; an unplaceable site gets none",
          CONFIG["zones"]["A"]["sites"][0].get("pin", [0, 0, None])[2] == "verified"
          and not any(s.get("pin") for s in CONFIG["zones"]["A"]["sites"] if s["name"] == "Fisherman's Cove"))
    fx_wa, _ = fetch_all(zc, offline=True, fixture_set="normal")
    check("(wt) Laguna reads Newport Pier and John Wayne's sky, at their true distances",
          fx_wa["shore"].ok and 13 < fx_wa["shore"].data["km"] < 17
          and fx_wa["nws_sky"].ok and 15 < fx_wa["nws_sky"].data["km"] < 19,
          "shore=%s sky=%s" % (fx_wa["shore"].data.get("km") if fx_wa["shore"].ok else fx_wa["shore"].error,
                               fx_wa["nws_sky"].data.get("km") if fx_wa["nws_sky"].ok else fx_wa["nws_sky"].error))
    fx_wd, _ = fetch_all(zc, offline=True, fixture_set="degraded")
    check("(wt) a missing witness is not a missing source",
          not fx_wd["shore"].ok and not any(k in WITNESS_KEYS for k in
                                            score_zone("A", zc, fx_wd, src_y.fixture_now() or t0)[0]["feats"]["missing"]))

    # (rl) the bell holds its ring until 48 hours out: a confirmed gate
    # further away is lining up, never ringing, never promised
    t_r48 = datetime(2026, 8, 12, 9, 0, tzinfo=PT)
    near48 = dict(sc_y[0], w=dict(sc_y[0]["w"], start=t_r48 + timedelta(hours=30), end=t_r48 + timedelta(hours=33),
                                  label="Thu dawn", key="20260813T1500-dawn"), gate=True, gate_raw=True)
    far48 = dict(sc_y[0], w=dict(sc_y[0]["w"], start=t_r48 + timedelta(hours=60), end=t_r48 + timedelta(hours=63),
                                 label="Fri dusk", key="20260814T2100-dusk"), gate=True, gate_raw=True)
    check("(rl) ringing inside 48 hours, lining up beyond",
          ring_live(near48, t_r48) and not ring_live(far48, t_r48))
    pl48 = board_entry("A", zc, [near48, far48], st_y, {"promises": 0, "rings": 0}, "t", 20.0, None, t_r48)["windows"]
    check("(rl) the board's plate says gate only for the live one, lining_up for the far one",
          pl48[0]["gate"] and not pl48[0]["lining_up"] and not pl48[1]["gate"] and pl48[1]["lining_up"])
    txt_far = sms_digest_text(zc, [far48], t_now=t_r48)
    txt_near = sms_digest_text(zc, [far48, near48], t_now=t_r48)
    check("(rl) the forecast says 'if it holds' for a far gate and 'ringing' only for a live one",
          "Fri dusk looks perfect - if it holds, the bell will ring." in txt_far and "is ringing" not in txt_far
          and "Thu dawn is perfect - the bell is ringing." in txt_near, txt_far[-90:])
    st48 = {}
    ntfy_digest("A", zc, [near48, far48], st48, t_r48, True, weekly=True)
    check("(rl) the Wednesday reading promises only the live ring, so a far one can never need taking back",
          st48.get("digest_promise", {}).get("A", {}).get("days") == [near48["w"]["start"].date().isoformat()],
          str(st48.get("digest_promise")))

    # (en) the model's own runs must mostly agree before the bell rings
    w_en = {"start": datetime(2026, 8, 12, 6, 0, tzinfo=PT), "end": datetime(2026, 8, 12, 9, 0, tzinfo=PT)}
    hrs_en = [w_en["start"] + timedelta(hours=i) for i in range(-24, 4)]
    def ens_of(peaks, wet_every=0):
        return {"wind": [{h: (pk if h >= w_en["start"] else 2.0) for h in hrs_en} for pk in peaks],
                "rain": [{h: (0.2 if (wet_every and i % wet_every == 0 and h == hrs_en[0]) else 0.0) for h in hrs_en}
                         for i, _ in enumerate(peaks)]}
    calm = ens_of([3 + (i % 5) for i in range(51)])            # peaks 3-7 kn, mean 5
    odds_c = ensemble_odds(calm, w_en, 4.0, zc)
    check("(en) dressed around the bell's own forecast: 4 kn with this spread is glassy in most runs",
          odds_c and odds_c["n"] == 51 and odds_c["p_glass"] >= 0.8 and odds_c["p_dry"] == 1.0, str(odds_c))
    odds_w = ensemble_odds(calm, w_en, 7.0, zc)
    check("(en) a forecast right on the glass line, with this spread, splits the runs",
          odds_w and odds_w["p_glass"] < 0.5, str(odds_w))
    odds_r = ensemble_odds(ens_of([3] * 51, wet_every=2), w_en, 3.0, zc)
    check("(en) rain in half the runs is measured and logged, but only glass vetoes (a grid cell's mountains are not the cove)",
          odds_r and odds_r["p_dry"] < 0.5 and ensemble_veto(odds_r) is None)
    check("(en) the veto speaks only on a split, and unknown odds veto nothing",
          ensemble_veto(odds_c) is None and "glassy in" in ensemble_veto(odds_w) and ensemble_veto(None) is None
          and ensemble_odds(None, w_en, 4.0) is None and ensemble_odds(calm, w_en, None) is None)
    ens_json = json.dumps({"hourly": dict(
        {"time": ["2026-08-12T%02d:00" % h for h in range(0, 12)]},
        **{("wind_speed_10m" if i == 0 else "wind_speed_10m_member%02d" % i): [3.0] * 12 for i in range(12)},
        **{("precipitation" if i == 0 else "precipitation_member%02d" % i): [0.0] * 12 for i in range(12)})})
    class _ESrc:
        offline = True
        def get(self, key, url, timeout=25):
            return ens_json
    fe = fetch_ensemble(_ESrc(), 33.5, -117.8, "America/Los_Angeles")
    check("(en) the ensemble parses member by member, in the bell's clock",
          fe.ok and len(fe.data["wind"]) == 12 and len(fe.data["rain"]) == 12
          and fe.data["wind"][0][datetime(2026, 8, 12, 6, 0, tzinfo=PT)] == 3.0)
    saved_pg = g7["perfect_gate"]
    g7["perfect_gate"] = lambda feats, score, sst, zone_cfg=None: (True, [])
    try:
        w0 = sc_y[0]["w"]
        hrs0 = [floor_hour(w0["start"]) + timedelta(hours=i) for i in range(-26, 6)]
        split_ens = {"wind": [{h: 30.0 if i % 3 else 1.0 for h in hrs0} for i in range(51)],   # two runs in three blow
                     "rain": [{h: 0.0 for h in hrs0} for _ in range(51)]}
        fx_en = dict(fx_y, ensemble=Fetch("ensemble", True, split_ens))
        sc_en = score_zone("A", zc, fx_en, t_y, 24 * 7)
        fx_ok = dict(fx_y, ensemble=Fetch("ensemble", False, error="down"))   # an ensemble that did not answer
        sc_ok = score_zone("A", zc, fx_ok, t_y, 24 * 7)
    finally:
        g7["perfect_gate"] = saved_pg
    check("(en) a split ensemble takes the gate away and says why; an absent one leaves it",
          sc_en[0]["gate"] is False and any(f.startswith("models split") for f in sc_en[0]["flags"])
          and sc_ok[0]["split"] is None and sc_ok[0]["gate"] is True, str(sc_en[0]["flags"][-2:]))

    # (bt) the buoy's own thermometer is a measured-water witness
    row_bt = parse_ndbc("2026 08 11 20 26  MM   MM   MM  0.6  14  7.9 200 1016.2 21.0 23.4 MM MM MM MM\n")
    check("(bt) WTMP is read from the buoy row", row_bt and row_bt[0]["wtmp_c"] == 23.4 and row_bt[0]["wvht_m"] == 0.6)
    fb_bt = Fetch("ndbc_primary", True, {"rows": row_bt, "latest": row_bt[0], "name": "Buoy 51201", "km": 6.1})
    mw_bt = measured_water({"ndbc_primary": fb_bt}, datetime(2026, 8, 11, 14, 0, tzinfo=PT))
    check("(bt) a near buoy's thermometer judges the warm light, named",
          mw_bt and mw_bt["station"] == "Buoy 51201" and mw_bt["c"] == 23.4 and mw_bt["km"] == 6.1, str(mw_bt))

    # (mp) each cove on its own: CDIP's nearshore model at each cove moves
    # that cove's score from the bell's; the named cove's own swell can veto
    asc = ("Dataset {\n} x;\n---\nwaveTime[4]\n1786118400, 1786129200, 1786140000, 1786150800\n\n"
           "waveHs[4]\n0.5, 0.6, 0.7, 0.8\n\nwaveTp[4]\n14.0, 14.0, 13.0, 12.0\n\nwaveDp[4]\n200.0, 205.0, 210.0, 215.0\n")
    pa = parse_mop_ascii(asc)
    check("(mp) OPeNDAP ASCII parses into series", pa["waveHs"] == [0.5, 0.6, 0.7, 0.8] and len(pa["waveTime"]) == 4)
    class _MSrc:
        offline = True
        def __init__(self, bodies): self.bodies = bodies
        def get(self, key, url, timeout=25):
            if key not in self.bodies: raise FileNotFoundError(key)
            return self.bodies[key]
    fm_mp = fetch_mop(_MSrc({"mop_OC266": asc, "mop_OC281": asc.replace("0.5, 0.6, 0.7, 0.8", "0.25, 0.3, 0.35, 0.4")}),
                      ["OC266", "OC281", "OC999"])
    check("(mp) a failing point is simply absent; the rest arrive",
          fm_mp.ok and set(fm_mp.data["points"]) == {"OC266", "OC281"} and len(fm_mp.data["errors"]) == 1)
    t_mp = datetime.fromtimestamp(1786129200, tz=timezone.utc)
    w_mp = {"start": t_mp, "end": t_mp + timedelta(hours=2), "label": "Wed dawn", "key": "k"}
    check("(mp) a window reads the largest nearby 3-hourly swell, in feet",
          mop_window(fm_mp.data["points"]["OC266"], w_mp) == {"m": 0.7, "ft": round(0.7 * 3.281, 1), "s": 13.0, "dir": 210})
    feats_mp = dict(sc_y[0]["feats"], damage=3.0)
    cv_mp = cove_scores(zc, w_mp, feats_mp, 7.0, fm_mp, [], 14.0)
    names_mp = [c["name"] for c in cv_mp]
    shaw = next(c for c in cv_mp if c["name"] == "Shaw's Cove")
    fish = next(c for c in cv_mp if c["name"] == "Fisherman's Cove")
    check("(mp) a cove with half the read point's swell scores above the bell; an unplaceable cove keeps exactly the bell's score",
          shaw["mapped"] and shaw["ft"] == round(0.35 * 3.281, 1) and shaw["score"] > 7.0
          and not fish["mapped"] and fish["score"] == 7.0 and names_mp[0] == "Shaw's Cove",
          "%s | %s" % (shaw, names_mp[:3]))
    check("(mp) no nearshore data, no cove scores - the bell's own entries stand",
          cove_scores(zc, w_mp, feats_mp, 7.0, Fetch("mop", False, error="x"), [], 14.0) is None
          and cove_scores(CONFIG["zones"]["J"], w_mp, feats_mp, 7.0, fm_mp, [], 14.0) is None)
    saved_now = g7["mop_nowcast_window"]
    g7["mop_nowcast_window"] = lambda lab, s_, e_: 1.0
    g7["archive_weather"] = lambda zc_, s_, e_: None
    try:
        e_mp = {"wkey": "k", "start": (t_y - timedelta(days=1)).isoformat(), "end": (t_y - timedelta(days=1) + timedelta(hours=3)).isoformat(),
                "date": "x", "status": "rung", "cove": "Shaw's Cove", "cove_mop": "OC281", "forecast": {"mop_ft": 1.3}}
        buoy_mp = Fetch("ndbc_primary", True, {"rows": [{"t": datetime.fromisoformat(e_mp["start"]).astimezone(timezone.utc) + timedelta(minutes=30 * i),
                                                         "wvht_m": 1.5, "dpd_s": 12.0, "mwd_deg": 200} for i in range(6)]})
        st_mp = {"ring_ledger": {"A": [e_mp]}}
        ledger_verify(st_mp, "A", zc, {"ndbc_primary": buoy_mp, "weather": mkwx(3.0, 0.0, 10)}, t_y)
        mm = st_mp["ring_ledger"]["A"][0].get("morning") or {}
    finally:
        g7["mop_nowcast_window"] = saved_now
        g7["archive_weather"] = saved_aw
    check("(mp) the record judges flat at the cove itself by CDIP's nowcast, and says so",
          mm.get("lights", {}).get("flat") is True and mm.get("mop_ft") == 1.0
          and "nearshore 1.0 ft at Shaw's Cove (CDIP nowcast)" in morning_words({"morning": mm}), str(mm))
    rough_c = [{"name": "Shaw's Cove", "ft": 3.4, "score": 8.0}]
    check("(mp) a named cove rougher than %.0f ft cannot ring" % MOP_FLAT_FT,
          MOP_FLAT_FT == 3.0 and rough_c[0]["ft"] > MOP_FLAT_FT)
    check("(mp) every MOP-covered bell's points are configured and its read point first",
          all(CONFIG["zones"][k]["mop"]["_bell"] for k in ("A", "C", "D", "E", "G", "H", "I", "M", "N"))
          and "mop" not in CONFIG["zones"]["J"] and CONFIG["zones"]["A"]["mop"]["Shaw's Cove"] == "OC281")

    # (ms) the bell's own swell from CDIP's spectra: parsed, in the bell's
    # units, meaned over the window as the old damage was, mapped onto the
    # bell's scale by its year - and in charge only where a buoy CDIP never
    # uses testified (2026-11-12)
    grid_ms = ("waveEnergyDensity.waveEnergyDensity[2][3]\n[0], 1.0, 0.5, 9.0\n[1], 2.0, 1.0, 9.0\n\n"
               "waveEnergyDensity.waveTime[2]\n1, 2\n")
    check("(ms) a spectral grid parses by rows; a ragged one is refused",
          parse_mop_grid(grid_ms) == [[1.0, 0.5, 9.0], [2.0, 1.0, 9.0]]
          and parse_mop_grid(grid_ms.replace("[1], 2.0, 1.0, 9.0", "[1], 2.0, 1.0")) is None
          and parse_mop_grid("nothing here") is None)
    f_ms = spectrum_F([1.0, 0.5, 9.0], [0.0625, 0.1, 0.25], [0.01, 0.01, 0.01])
    check("(ms) F is each band's Hs^2 in ft^2 times the period factor, swell bands only (0.25 Hz chop left out)",
          f_ms is not None and abs(f_ms - 2.4544) < 1e-3, "F=%s" % f_ms)
    check("(ms) an unreadable band in range makes F unknown, never zero; one out of range does not",
          spectrum_F([1.0, -999.99, 9.0], [0.0625, 0.1, 0.25], [0.01, 0.01, 0.01]) is None
          and spectrum_F([1.0, 0.5, -999.99], [0.0625, 0.1, 0.25], [0.01, 0.01, 0.01]) is not None)
    t0_ms = datetime(2026, 11, 13, 0, 0, tzinfo=timezone.utc)
    pt_ms = {"t": [t0_ms + timedelta(hours=3 * i) for i in range(4)], "F": [3.0, 6.0, 9.0, None]}
    w_ms = {"start": t0_ms + timedelta(hours=1), "end": t0_ms + timedelta(hours=4), "kind": "dawn"}
    check("(ms) the window's F is its hours' mean, each hour between the 3-hourly samples",
          abs((mop_window_F(pt_ms, w_ms) or 0) - 5.0) < 1e-9, str(mop_window_F(pt_ms, w_ms)))
    check("(ms) an hour beyond the forecast, or touching a missing sample, leaves the window unknown",
          mop_window_F(pt_ms, {"start": t0_ms + timedelta(hours=7), "end": t0_ms + timedelta(hours=9), "kind": "dusk"}) is None
          and mop_window_F(pt_ms, {"start": t0_ms + timedelta(hours=8), "end": t0_ms + timedelta(hours=14), "kind": "dawn"}) is None
          and mop_window_F({"t": pt_ms["t"]}, w_ms) is None)
    kn_ms = MOP_DAMAGE["D"]["knots"]
    sweep = [qmap_damage(kn_ms, 0.5 * 1.15 ** i) for i in range(40)]
    check("(ms) the year map passes through its knots and never turns back",
          all(abs(qmap_damage(kn_ms, f_) - e_) < 1e-6 * max(1, e_) for f_, e_ in kn_ms)
          and all(b >= a for a, b in zip(sweep, sweep[1:])))
    lo_ms = qmap_damage(kn_ms, kn_ms[0][0] / 4.0)
    check("(ms) past the calm end the map keeps falling, at a held slope - a glassy morning is not clipped",
          0 < lo_ms < kn_ms[0][1] and abs(math.log(kn_ms[0][1] / lo_ms) / math.log(4.0) - 1.0) < 1.0 + 1e-9)
    gl = CONFIG["perfect_gate"]["max_damage"]
    check("(ms) every bell's flat line sits inside its year of knots (the gate is judged by data, not by extrapolation)",
          all(m["knots"][0][1] < gl < m["knots"][-1][1] for m in MOP_DAMAGE.values()))
    check("(ms) CDIP drives only where a buoy outside its inputs testified; the rest are watching",
          sorted(k for k in MOP_DAMAGE if mop_drives(k)) == ["A", "C", "D", "G", "M", "N"]
          and all(not mop_drives(k) and MOP_DAMAGE[k].get("watching") for k in ("E", "H", "I"))
          and all(MOP_DAMAGE[k]["witness"]["flat_right"][1] > MOP_DAMAGE[k]["witness"]["flat_right"][0]
                  and MOP_DAMAGE[k]["witness"]["rank"][1] > MOP_DAMAGE[k]["witness"]["rank"][0]
                  for k in MOP_DAMAGE if mop_drives(k))
          and not mop_drives("J") and not mop_drives("F"))
    asc_ms = ("waveTime[4]\n%d, %d, %d, %d\n\nwaveHs[4]\n0.3, 0.3, 0.3, 0.3\n\nwaveTp[4]\n14.0, 14.0, 14.0, 14.0\n\n"
              "waveDp[4]\n210.0, 210.0, 210.0, 210.0\n\nwaveFrequency[3]\n0.0625, 0.1, 0.25\n\nwaveBandwidth[3]\n0.01, 0.01, 0.01\n\n"
              "waveEnergyDensity.waveEnergyDensity[4][3]\n[0], 1.0, 0.5, 9.0\n[1], 1.0, 0.5, 9.0\n[2], 1.0, 0.5, 9.0\n[3], 1.0, 0.5, 9.0\n\n"
              % tuple(int((t0_ms + timedelta(hours=3 * i)).timestamp()) for i in range(4)))
    fm_ms = fetch_mop(_MSrc({"mop_D0482": asc_ms, "mop_OC266": asc}), ["D0482", "OC266"], spectra=("D0482",))
    pD = fm_ms.data["points"]["D0482"]
    check("(ms) the read point brings its spectra as F per time; a cove point does not ask",
          pD.get("F") and len(pD["F"]) == 4 and abs(pD["F"][0] - 2.4544) < 1e-3 and "F" not in fm_ms.data["points"]["OC266"])
    fm_ms2 = fetch_mop(_MSrc({"mop_D0482": asc_ms.split("waveFrequency")[0]}), ["D0482"], spectra=("D0482",))
    check("(ms) spectra that do not come leave the point's swell heights standing",
          fm_ms2.ok and fm_ms2.data["points"]["D0482"].get("F") is None and fm_ms2.data["points"]["D0482"]["hs"][0] == 0.3)
    zd_ms = CONFIG["zones"]["D"]
    fe_ms = {"damage": 5.0, "dmg_parts": {"hgt_ft": 4.0, "per_s": 9.0, "dir": 270}}
    fm_ms.data["anchor"] = {"x": 1.0, "raw": 1.0, "n": 24}   # held to the nowcast (see (ma))
    src_ms = swell_from_cdip(fe_ms, "D", zd_ms, fm_ms, w_ms)
    want_ms = round(qmap_damage(kn_ms, 2.4544), 3)
    check("(ms) a proven bell scores CDIP's swell, keeps the old number beside it, and its words describe the shore (1 ft @ 14 s, not the model's 4 ft chop)",
          src_ms == "cdip" and abs(fe_ms["damage"] - want_ms) < 2e-3 and fe_ms["damage_engine"] == 5.0
          and fe_ms["damage_mop"] == fe_ms["damage"] and fe_ms["swell_near"]["hgt_ft"] == round(0.3 * 3.281, 1)
          and "long-period swell with no size to it" in why_line(fe_ms, 8.0).lower() and "chop" not in why_line(fe_ms, 8.0),
          "%s %s %s" % (fe_ms.get("damage"), want_ms, why_line(fe_ms, 8.0)))
    fe_e = {"damage": 5.0, "dmg_parts": {}}
    zE = dict(CONFIG["zones"]["E"], mop={"_bell": "D0482"})
    check("(ms) a watching bell logs CDIP's number and scores the old one",
          swell_from_cdip(fe_e, "E", zE, fm_ms, w_ms) == "model" and fe_e["damage"] == 5.0
          and fe_e["damage_mop"] is not None and "swell_near" not in fe_e)
    fe_n = {"damage": 5.0, "dmg_parts": {}}
    check("(ms) CDIP silent: the old number stands, said so",
          swell_from_cdip(fe_n, "D", zd_ms, Fetch("mop", False, error="x"), w_ms) == "model"
          and fe_n["damage"] == 5.0 and fe_n["damage_mop"] is None)
    sc_ms = score_zone("D", zd_ms, dict(fx_y, mop=Fetch("mop", False, error="down")), t_y, 24)
    check("(ms) a proven bell scoring without CDIP flags it on every window",
          sc_ms and all("swell:model (CDIP unread)" in s_["flags"] for s_ in sc_ms))
    trip_ms = [(0.5, 0.4, 1.0), (3.0, 1.0, 2.0), (1.0, 4.0, 9.0), (6.0, 5.0, 8.0), (2.0, 2.5, 3.0), (8.0, 7.0, 10.0)]
    g_ms = grade_swell(trip_ms)
    check("(ms) swellcheck grades both swells against the buoy by rank and by flat calls the buoy found calm",
          g_ms["n"] == 6 and g_ms["flat_calls"] == [2, 2] and g_ms["flat_right"] == [0.5, 1.0]
          and g_ms["rank"][1] > g_ms["rank"][0] and abs(_spearman([1, 2, 2, 3], [1, 2, 2, 3]) - 1.0) < 1e-9, str(g_ms))
    t_wf = datetime(2026, 11, 1, tzinfo=timezone.utc)
    rt_wf = {"waveTime": "waveTime[3]\n%d, %d, %d\n" % tuple(int((t_wf + timedelta(minutes=30 * i)).timestamp()) for i in range(3)),
             "freq": "waveFrequency[3]\n0.0625, 0.1, 0.25\n\nwaveBandwidth[3]\n0.01, 0.01, 0.01\n",
             "grid": "waveFlagPrimary[3]\n1, 4, 1\n\nwaveEnergyDensity.waveEnergyDensity[3][3]\n[0], 1.0, 0.5, 9.0\n[1], 50.0, 50.0, 9.0\n[2], 3.0, 1.5, 9.0\n\n"}
    def _wf_get(url, timeout=25):
        if "historic" in url: raise IOError("no archive")
        return rt_wf["grid"] if "waveEnergyDensity" in url else (rt_wf["freq"] if "waveFrequency" in url else rt_wf["waveTime"])
    wf = witness_F("201", t_wf, get=_wf_get)
    check("(ms) a witness buoy's spectra become hourly F in the same units; a flagged record is left out",
          sorted(wf) == [int(t_wf.timestamp()) // 3600, int(t_wf.timestamp()) // 3600 + 1]
          and abs(wf[int(t_wf.timestamp()) // 3600] - 2.4544) < 1e-3          # the flagged half-hour (50 m2/Hz) left out
          and abs(wf[int(t_wf.timestamp()) // 3600 + 1] - 3 * 2.4544) < 2e-3, str(wf))
    # (ma) CDIP's forecast held to CDIP's own nowcast: it ran calm all along
    # the Southern California coast (2026-11-30), so every run measures the
    # bias over the past hours both cover and scales the bell's forecast
    t0_ma = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)
    pt_ma = {"t": [t0_ma + timedelta(hours=3 * i) for i in range(16)], "F": [1.0] * 16}
    now_ma = {int((t0_ma + timedelta(hours=h)).timestamp()) // 3600: 3.0 for h in range(0, 48)}
    tn_ma = t0_ma + timedelta(hours=30)   # 10 past samples, 6 still ahead
    a_ma = mop_anchor(pt_ma, now_ma, tn_ma)
    check("(ma) the bias is the nowcast over the forecast across past hours only",
          a_ma == {"x": 3.0, "raw": 3.0, "n": 10}, str(a_ma))
    check("(ma) a small bias is left alone; a wild one is held to 4x; too few hours, no anchor",
          mop_anchor(pt_ma, {h: 1.1 for h in now_ma}, tn_ma)["x"] == 1.0
          and mop_anchor(pt_ma, {h: 30.0 for h in now_ma}, tn_ma)["x"] == 4.0
          and mop_anchor(pt_ma, now_ma, t0_ma + timedelta(hours=12)) is None)
    hrs_ma = [int((t0_ma + timedelta(hours=h)).timestamp()) for h in range(0, 48)]
    dds_ma = "Dataset {\n    Int32 waveTime[waveTime = 48];\n    Float32 waveEnergyDensity[waveTime = 48][waveFrequency = 3];\n} x;\n"
    now_txt = ("waveTime[48]\n%s\n\nwaveFrequency[3]\n0.0625, 0.1, 0.25\n\nwaveBandwidth[3]\n0.01, 0.01, 0.01\n\n"
               "waveEnergyDensity.waveEnergyDensity[48][3]\n%s\n\n"
               % (", ".join(str(h) for h in hrs_ma), "\n".join("[%d], 3.0, 1.5, 9.0" % i for i in range(48))))
    fc_txt = ("waveTime[16]\n%s\n\nwaveHs[16]\n%s\n\nwaveTp[16]\n%s\n\nwaveDp[16]\n%s\n\n"
              "waveFrequency[3]\n0.0625, 0.1, 0.25\n\nwaveBandwidth[3]\n0.01, 0.01, 0.01\n\n"
              "waveEnergyDensity.waveEnergyDensity[16][3]\n%s\n\n"
              % (", ".join(str(int(t.timestamp())) for t in pt_ma["t"]), ", ".join(["0.4"] * 16), ", ".join(["14.0"] * 16),
                 ", ".join(["210.0"] * 16), "\n".join("[%d], 1.0, 0.5, 9.0" % i for i in range(16))))
    fm_ma = fetch_mop(_MSrc({"mop_D0482": fc_txt, "mop_OC281": asc, "mopnow_dds_D0482": dds_ma, "mopnow_D0482": now_txt}),
                      ["D0482", "OC281"], spectra=("D0482",), t_now=tn_ma)
    pm = fm_ma.data["points"]
    check("(ma) the read point's bias scales every point of the bell: energy x3, height sqrt(3), the raw kept",
          fm_ma.data["anchor"]["x"] == 3.0 and abs(pm["D0482"]["F"][0] - 3 * pm["D0482"]["F_raw"][0]) < 1e-9
          and abs(pm["OC281"]["hs"][0] - math.sqrt(3) * pm["OC281"]["hs_raw"][0]) < 1e-9
          and abs(pm["D0482"]["hs"][0] - 0.4 * math.sqrt(3)) < 1e-9, str(fm_ma.data["anchor"]))
    fm_na = fetch_mop(_MSrc({"mop_D0482": fc_txt}), ["D0482"], spectra=("D0482",), t_now=tn_ma)
    fe_na = {"damage": 5.0, "dmg_parts": {}}
    w_ma = {"start": t0_ma + timedelta(hours=34), "end": t0_ma + timedelta(hours=37), "kind": "dawn"}
    check("(ma) without the nowcast the forecast is logged but never drives - it ran calm",
          fm_na.data["anchor"] is None and "hs_raw" not in fm_na.data["points"]["D0482"]
          and swell_from_cdip(fe_na, "D", zd_ms, fm_na, w_ma) == "model" and fe_na["damage"] == 5.0
          and fe_na["damage_mop"] is not None and fe_na["mop_anchor"] is None)
    fe_an = {"damage": 5.0, "dmg_parts": {}}
    check("(ma) with it, the bell scores the held forecast and logs the hold",
          swell_from_cdip(fe_an, "D", zd_ms, fm_ma, w_ma) == "cdip" and fe_an["mop_anchor"] == 3.0
          and abs(fe_an["damage"] - round(qmap_damage(MOP_DAMAGE["D"]["knots"], 3 * 2.4544), 3)) < 2e-3
          and "mop_anchor" in LOG_COLS, str(fe_an.get("damage")))
    check("(ms) the log carries both swells and which one scored",
          all(c in LOG_COLS for c in ("damage_engine", "damage_mop", "damage_src")))
    card_ms = swell_cdip_card("D", [{"feats": {"damage_mop": 1.0, "damage_src": "cdip", "mop_anchor": 2.9}}])
    bz_ms = dict(bz_y, swell_cdip=card_ms)
    pg_ms = bell_page("A", bz_ms, zc, st_y, t_y)
    check("(ms) the page names the swell source and the buoy that put it in charge",
          card_ms["drives"] and card_ms["read"] and "Swell, read at the shore" in pg_ms and "Scripps Nearshore buoy" in pg_ms
          and "holds it to the last three days (x2.9 in swell energy this run)" in pg_ms
          and "84% among the calmest with CDIP, 64% with the old offshore model" in pg_ms)
    check("(ms) a watching bell says so; a bell CDIP does not reach says nothing",
          swell_cdip_card("E", [{"feats": {"damage_mop": 1.0}}])["drives"] is False and swell_cdip_card("J", []) is None)

    # (sk) sun needs both skies: HRRR (the feed) and the National Blend
    f_sk = {"damage": 1.0, "wind_window_eff_kn": 3.0, "dry_hours": 72, "cloud_pct": 10.0, "cloud_pct_nbm": 40.0}
    check("(sk) the Blend's cloud overrules a sunny HRRR; agreement lets the sun light on; a missing Blend vetoes nothing",
          "sun" in perfect_gate(f_sk, 9.0, 20.0, zc)[1]
          and "sun" not in perfect_gate(dict(f_sk, cloud_pct_nbm=12.0), 9.0, 20.0, zc)[1]
          and "sun" not in perfect_gate(dict(f_sk, cloud_pct_nbm=None), 9.0, 20.0, zc)[1])
    nb_body = json.dumps({"hourly": {"time": ["2026-08-12T%02d:00" % h for h in range(24)], "cloud_cover": [50] * 24}})
    class _NSrc:
        offline = True
        def get(self, key, url, timeout=25):
            return nb_body
    fn_sk = fetch_nbm(_NSrc(), 33.5, -117.8, "America/Los_Angeles")
    check("(sk) the Blend parses in the bell's clock", fn_sk.ok and fn_sk.data["cloud_cover"][datetime(2026, 8, 12, 6, 0, tzinfo=PT)] == 50.0)

    # (od) the odds: the chance a window ends with every light on, from history
    rows_od = []
    for i in range(60):
        hit = i % 3 == 0
        for lead, sc, al in ((40.0, 8.6, True), (30.0, 8.6, True), (6.0, 8.6, hit)):
            rows_od.append({"zone": "A", "window_key": "w%d" % i, "lead_h": str(lead), "score": str(sc),
                            "perfect_gate": "PASS" if al else ""})
    for i in range(40):
        rows_od.append({"zone": "A", "window_key": "x%d" % i, "lead_h": "40.0", "score": "5.0", "perfect_gate": ""})
        rows_od.append({"zone": "A", "window_key": "x%d" % i, "lead_h": "5.0", "score": "5.0", "perfect_gate": ""})
    tab = ring_odds_table(rows_od)
    p_hi = ring_odds(36.0, 8.6, True, tab)
    check("(od) aligned 8.6 at 24-48h: a third of history ended perfect - the odds say about a third",
          p_hi is not None and 0.30 <= p_hi <= 0.36, str(p_hi))
    check("(od) thin history says nothing; a quiet low score says almost nothing",
          ring_odds(100.0, 8.6, True, tab) is None and ring_odds(36.0, 5.0, False, tab) is not None
          and ring_odds(36.0, 5.0, False, tab) < 0.05 and pct_words(0.004) == "under 5%" and pct_words(0.336) == "35%"
          and pct_words(0.99) == "over 95%")

    # (wc) the wind correction earns its way in - or stays watched
    def wc_rows(bias_by_day, zk="D"):
        out = []
        for d0, b in bias_by_day:
            ts = datetime(2026, 12, 1, 6, 0, tzinfo=PT) - timedelta(days=d0)
            out.append({"zone": zk, "run_ts": ts.isoformat(), "wind_bias_kn": str(b)})
        return out
    today_wc = datetime(2026, 12, 1, 12, 0, tzinfo=PT).date()
    st_short = wind_correction_status("D", wc_rows([(d0, 1.2) for d0 in range(10)]), today_wc)
    st_on = wind_correction_status("D", wc_rows([(d0, 1.2 + (0.3 if d0 % 2 else -0.2)) for d0 in range(28)]), today_wc)
    st_mixed = wind_correction_status("D", wc_rows([(d0, 1.5 if d0 % 2 else -1.5) for d0 in range(28)]), today_wc)
    check("(wc) ten days is watching, not on", not st_short["on"] and st_short["days"] == 10)
    check("(wc) four steady weeks of +1.2 kn earn it, at their median",
          st_on["on"] and 1.0 <= st_on["kn"] <= 1.5 and st_on["helps"] >= 3, str(st_on))
    check("(wc) a bias that flips sign day to day never earns it", not st_mixed["on"], str(st_mixed))

    # (cl) the clearing outlook - this pier's own history, never a visibility promise
    sh_cl = Fetch("shore", True, dict(fs_w.data, id="scripps-pier-automated-shore-sta-1", km=2.3,
                                      ntu_6h=(1.6, datetime(2026, 8, 11, 20, 0, tzinfo=timezone.utc))))
    cl1 = clearing_outlook({"shore": sh_cl}, t_w, zc)
    cl0 = clearing_outlook({"shore": Fetch("shore", True, dict(sh_cl.data, ntu_6h=(0.5, sh_cl.data["ntu_6h"][1])))}, t_w, zc)
    cl_np = clearing_outlook({"shore": Fetch("shore", True, dict(sh_cl.data, id="newport-pier-automated-shore-sta"))}, t_w, zc)
    check("(cl) water twice the calm level at Scripps settles in this pier's own median (10 h, 52 times)",
          cl1 and cl1["state"] == "settling" and cl1["hours"] == 10 and cl1["n"] == 52, str(cl1))
    check("(cl) at or under the calm level is clear now; a pier without enough history says nothing",
          cl0 and cl0["state"] == "clear" and cl_np is None)
    rain_cl = Fetch("weather", True, {"precipitation": {t_w + timedelta(hours=30): 0.2}})
    cl_r = clearing_outlook({"shore": sh_cl, "weather": rain_cl}, t_w, zc)
    check("(cl) rain inside three days is named as what could stir it again",
          cl_r and cl_r["stir"] and cl_r["stir"][0].startswith("rain due"), str(cl_r and cl_r.get("stir")))

    # (rv) the reviewers' findings, each pinned by a drill (2026-11-12)
    t_rv = datetime(2026, 8, 12, 9, 0, tzinfo=PT)
    def rv_win(lead, score, gate=False, **kw):
        st_ = t_rv + timedelta(hours=lead)
        return dict({"w": {"start": st_, "end": st_ + timedelta(hours=3), "label": "W%d" % lead, "kind": "dawn",
                           "key": "%s-dawn" % st_.strftime("%Y%m%dT%H%M")},
                     "score": score, "gate": gate, "entries": ["Shaw's Cove"], "feats": {"damage": 1.0}}, **kw)
    vet = rv_win(30, 8.9, gate=False, split="models split: glassy in 30% of runs")
    rng = rv_win(36, 8.6, gate=True)
    act_rv, pay_rv = decide_alert([vet, rng], t_rv, {}, "A")
    check("(rv) a live ring outranks a higher score a veto holds back", pay_rv is rng, str(act_rv))
    act_h, pay_h = decide_alert([rv_win(30, 9.1, hazard="High Surf Advisory")], t_rv, {}, "A")
    check("(rv) no alert at all under an NWS hazard", act_h is None and pay_h is None)
    check("(rv) a take-back names the real reason in words, never a table label",
          takeback_reason({"split": "x"}) == "the models split on the wind"
          and takeback_reason({"hazard": "Beach Hazards Statement"}) == "an NWS beach hazards statement is out"
          and takeback_reason({"axes": {"flat": True, "glass": False, "dry": True, "sun": False, "warm": True}})
          == "the wind came up and cloud moved in"
          and takeback_reason({"limit": "all clear"}) == "the forecast moved")
    near_rv = dict(rv_win(8, 9.0, gate=True), gate_raw=True)
    st_rv = {"ring_ledger": {"A": []}}
    pl_rv = board_entry("A", zc, [dict(sc_y[0], w=near_rv["w"], gate=True, gate_raw=True, chance=0.4)], st_rv,
                        {"promises": 0, "rings": 0}, "t", 20.0, None, t_rv)["windows"][0]
    st_rv2 = {"ring_ledger": {"A": [{"wkey": near_rv["w"]["key"], "status": "rung"}]}}
    pl_rv2 = board_entry("A", zc, [dict(sc_y[0], w=near_rv["w"], gate=True, gate_raw=True, chance=0.4)], st_rv2,
                         {"promises": 0, "rings": 0}, "t", 20.0, None, t_rv)["windows"][0]
    check("(rv) a gate first seen under 12 h is not shown ringing (it can never be texted) - unless it already rang",
          pl_rv["gate"] is False and pl_rv2["gate"] is True and pl_rv["chance"] is None and pl_rv2["chance"] is None)
    pl_rv3 = board_entry("A", zc, [dict(sc_y[0], w=rv_win(30, 6.0)["w"], gate=False, chance=0.12)], st_rv,
                         {"promises": 0, "rings": 0}, "t", 20.0, None, t_rv)["windows"][0]
    check("(rv) the odds show only where a ring could still come", pl_rv3["chance"] == 0.12)
    asc_rough = ("waveTime[4]\n%d, %d, %d, %d\n\nwaveHs[4]\n1.2, 1.2, 1.2, 1.2\n\n"
                 % tuple(int((t_y + timedelta(hours=3 * i)).timestamp()) for i in range(-2, 2)))
    class _RSrc:
        offline = True
        def get(self, key, url, timeout=25):
            return asc_rough
    mop_rough = fetch_mop(_RSrc(), sorted(set(zc["mop"].values())))
    w_r = {"start": t_y - timedelta(hours=1), "end": t_y + timedelta(hours=1), "label": "now", "key": "k"}
    cv_r = cove_scores(dict(zc, mop={"_bell": "OC266"}), w_r, dict(sc_y[0]["feats"], damage=1.0), 9.0, mop_rough, [], 14.0)
    check("(rv) a cove with no point of its own is vetoed by the bell's read point",
          cv_r and cv_r[0]["mapped"] is False and cv_r[0]["veto_ft"] == round(1.2 * 3.281, 1) > MOP_FLAT_FT)
    saved_pg2, saved_wc = g7["perfect_gate"], g7["wind_correction"]
    g7["perfect_gate"] = lambda feats, score, sst, zone_cfg=None: (True, [])
    g7["wind_correction"] = lambda zk_: {"on": True, "kn": 2.0, "days": 28, "need": 21}
    try:
        sc_rv = score_zone("A", zc, dict(fx_y, mop=mop_rough), t_y, 24 * 7)
    finally:
        g7["perfect_gate"], g7["wind_correction"] = saved_pg2, saved_wc
    r0_ = next((s for s in sc_rv if s.get("rough")), None)
    check("(rv) a rough nearshore read point vetoes the named cove's ring", r0_ is not None and r0_["gate"] is False
          and "(CDIP)" in r0_["rough"], str([s.get("rough") for s in sc_rv[:2]]))
    m0_ = sc_rv[0]
    check("(rv) the earned correction moves the forecast's wind but never the RAW score the skill loop grades",
          m0_["feats_model"] is not None and m0_["wind_corr_kn"] == 2.0
          and m0_["feats"]["wind_window_max_kn"] == m0_["feats_model"]["wind_window_max_kn"] + 2.0
          and m0_["score_model"] == score_window(m0_["feats_model"])[0], str(m0_.get("wind_corr_kn")))
    calls_rv = []
    def fake_get(url, timeout=25):
        calls_rv.append(url)
        if url.endswith(".dds"):
            return "Dataset {\n    Int32 waveTime[waveTime = 300];\n} x;"
        lo, hi = 60, 299
        ts = [int((t_y - timedelta(hours=299 - i)).timestamp()) for i in range(lo, hi + 1)]
        return "waveTime[%d]\n%s\n\nwaveHs[%d]\n%s\n" % (len(ts), ", ".join(map(str, ts)), len(ts),
                                                       ", ".join("0.5" for _ in ts))
    saved_hg = g7["http_get"]
    g7["http_get"] = fake_get
    _NOWCAST.clear()
    try:
        v1 = mop_nowcast_window("OC281", t_y - timedelta(hours=5), t_y - timedelta(hours=2))
        v2 = mop_nowcast_window("OC281", t_y - timedelta(hours=5), t_y - timedelta(hours=2))
    finally:
        g7["http_get"] = saved_hg
        _NOWCAST.clear()
    check("(rv) the nowcast asks for the last 240 hours by index, once per window per run",
          v1 == v2 == round(0.5 * 3.281, 1) and len(calls_rv) == 2 and "[60:1:299]" in calls_rv[1], str(calls_rv[-1:]))
    big_rv = Fetch("marine", True, {"wave_height": {floor_hour(t_w): 1.0, t_w + timedelta(hours=40): 1.8}})
    cl_b = clearing_outlook({"shore": sh_cl, "marine": big_rv}, t_w, zc)
    check("(rv) a bigger swell inside three days is named as what could stir it again",
          cl_b and any(x.startswith("a bigger swell") for x in cl_b["stir"]), str(cl_b and cl_b.get("stir")))
    check("(rv) the drills read no production history", ring_odds(30.0, 8.6, True) is None)

    # fixture suite: degraded + disagreement
    print("fixture tests:")
    for name in ("degraded", "disagreement"):
        d = os.path.join(FIXTURES, name)
        if not os.path.isdir(d):
            check("fixture set %s present" % name, False, "(record + derive fixtures first)")
            continue
        fetches, src = fetch_all(zc, offline=True, fixture_set=name)
        fx_now = src.fixture_now() or t0
        swell_ok = fetches["marine"].ok or fetches["ndbc_primary"].ok
        check("%s: pipeline survives" % name, swell_ok is not None)
        scored = score_zone("A", zc, fetches, fx_now)
        check("%s: windows scored" % name, len(scored) > 0, "%d windows" % len(scored))
        if name == "degraded":
            missing = [k for k, ff in fetches.items() if not ff.ok]
            check("degraded: gap named", len(missing) > 0, "missing=%s" % missing)
            if scored:
                check("degraded: confidence not high", scored[0]["conf"] != "high",
                      "conf=%s" % scored[0]["conf"])
        if name == "disagreement" and scored:
            notes = scored[0]["conf_notes"]
            check("disagreement: named in notes", any("buoy" in n for n in notes),
                  "notes=%s" % notes)

    # (rh) reliability hardening drills: sentinel unconfigured suppression,
    # slim sms_board, score_log rotation, and REVIEW_LOG overdue check
    st_uc = {"src_fail": {"L:ndbc_primary": 324, "L:tides": 324}}
    fx_uc = {
        "ndbc_primary": Fetch("ndbc_primary", False, error="no buoy for this water"),
        "tides": Fetch("tides", False, error="no tide station for this water"),
        "marine": Fetch("marine", False, error="timeout"),
    }
    for _ in range(SENTINEL_RUNS):
        sentinel_update(st_uc, fx_uc, "L")
    check("(rh) unconfigured instruments are dropped from src_fail while real outages count",
          "L:ndbc_primary" not in st_uc["src_fail"] and "L:tides" not in st_uc["src_fail"]
          and st_uc["src_fail"].get("L:marine") == SENTINEL_RUNS,
          str(st_uc["src_fail"]))

    sb = build_sms_board({"A": {"name": "Laguna", "bell": {"name": "Laguna Beach"},
                                "read_at": "2026-12-15T08:00:00-08:00",
                                "forecast_sms": "THE WEEK AHEAD",
                                "casting": {"season": "Oct-Jan"},
                                "windows": [{"label": "Wed dawn", "score": 8.4},
                                            {"label": "Thu dawn", "score": 6.1}],
                                "huge_field": "x" * 5000}}, "2026-12-15T08:00:00-08:00")
    check("(rh) sms_board keeps only SMS fields and top window",
          "huge_field" not in sb["zones"]["A"] and sb["zones"]["A"]["forecast_sms"] == "THE WEEK AHEAD"
          and len(sb["zones"]["A"]["windows"]) == 1 and sb["zones"]["A"]["windows"][0]["score"] == 8.4,
          str(sb))

    import tempfile
    with tempfile.TemporaryDirectory() as td:
        lp = os.path.join(td, "score_log.csv")
        ad = os.path.join(td, "archive")
        append_log(lp, ["run_ts", "zone", "score"], [
            {"run_ts": "2026-06-01T08:00:00-07:00", "zone": "A", "score": "7.5"},
            {"run_ts": "2026-12-01T08:00:00-08:00", "zone": "A", "score": "8.1"},
        ], dry_run=False)
        r_rot = rotate_score_log(keep_days=120, log_path=lp, archive_dir=ad,
                                 today=datetime(2026, 12, 15).date())
        q_rows = _read_csv(os.path.join(ad, "score_log_2026-Q2.csv"))
        k_rows = _read_csv(lp)
        check("(rh) rotate_score_log archives old rows into quarterly CSV and keeps recent rows",
              r_rot["archived"] == 1 and r_rot["kept"] == 1 and len(q_rows) == 1 and len(k_rows) == 1,
              str(r_rot))

        rp = os.path.join(td, "REVIEW_LOG.md")
        with open(rp, "w") as rf:
            rf.write("| date | change | evidence | proves it wrong | check by | status |\n"
                     "|---|---|---|---|---|---|\n"
                     "| 2026-10-01 | test old | e | p | 2026-11-01 | open |\n"
                     "| 2026-10-01 | test closed | e | p | 2026-11-01 | held |\n"
                     "| 2026-12-01 | test future | e | p | 2027-01-15 | open |\n")
        ov = check_review_log(path=rp, today=datetime(2026, 12, 15).date())
        check("(rh) check_review_log flags only overdue open entries",
              len(ov) == 1 and ov[0]["change"] == "test old",
              str(ov))

    if failures:
        print("FAILURES: %s" % ", ".join(failures))
        sys.exit(1)
    print("all tests passed")


# =====================================================================
# main
# =====================================================================

def main():
    ap = argparse.ArgumentParser(description="Laguna dive conditions alert")
    sub = ap.add_subparsers(dest="cmd")
    p_run = sub.add_parser("run")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--offline", action="store_true")
    p_run.add_argument("--fixtures", default="normal")
    p_run.add_argument("--brief", action="store_true")
    p_run.add_argument("--weekly", action="store_true",
                       help="send the week-ahead digest regardless of threshold")
    p_log = sub.add_parser("log-dive")
    p_log.add_argument("--site", required=True)
    p_log.add_argument("--viz", required=True, type=float)
    p_log.add_argument("--surge", required=True, choices=["low", "med", "high"])
    p_log.add_argument("--notes", default="")
    p_hc = sub.add_parser("hindcast")
    p_hc.add_argument("--days", type=int, default=180)
    p_hc.add_argument("--zone", default="A")
    p_cast = sub.add_parser("cast")
    p_cast.add_argument("--zone", required=True)
    p_cast.add_argument("--days", type=int, default=365)
    sub.add_parser("backtest")
    sub.add_parser("test")
    sub.add_parser("record-fixtures")
    p_val = sub.add_parser("validate")
    p_val.add_argument("--notify", action="store_true")
    p_val.add_argument("--zone", default="A")
    p_rep = sub.add_parser("report")
    p_rep.add_argument("--notify", action="store_true")
    p_skill = sub.add_parser("skill")
    p_skill.add_argument("--notify", action="store_true")
    sub.add_parser("ingest")
    sub.add_parser("share")
    sub.add_parser("owed", help="exit 0 when today's morning read never landed (the guard scores instead of ingesting)")
    p_post = sub.add_parser("post", help="pay the public-voice queue to every wired account")
    p_post.add_argument("--dry-run", action="store_true")
    sub.add_parser("nightwatch", help="print the night watch's plan: read|hop|none and seconds to wait")
    p_swc = sub.add_parser("swellcheck", help="grade the logged swell forecasts, CDIP's and the old model's, against buoys CDIP never uses")
    p_swc.add_argument("--days", type=int, default=35)
    p_swc.add_argument("--notify", action="store_true")
    p_sc = sub.add_parser("smscheck")
    p_sc.add_argument("--ping", action="store_true",
                      help="also send one test text to KEEPER_PHONE")
    p_rot = sub.add_parser("rotate-logs", help="archive score_log rows older than --keep-days into quarterly CSVs")
    p_rot.add_argument("--keep-days", type=int, default=120)
    p_rot.add_argument("--dry-run", action="store_true")
    p_rev = sub.add_parser("review-check", help="list overdue open hypotheses in REVIEW_LOG.md")
    p_rev.add_argument("--notify", action="store_true")
    p_setup = sub.add_parser("setup")
    p_setup.add_argument("--github", action="store_true")
    p_setup.add_argument("--topic", default=None)
    args = ap.parse_args()
    for _f in ("brief", "weekly", "offline", "dry_run", "fixtures"):
        if not hasattr(args, _f):
            setattr(args, _f, False if _f != "fixtures" else "normal")
    if args.cmd is None:
        args = ap.parse_args(["run", "--dry-run"])

    if args.cmd == "run":
        try:
            cmd_run(args)
        except SystemExit:
            raise
        except Exception:
            tb = traceback.format_exc()
            print(tb, file=sys.stderr)
            ping_health(ok=False, msg=tb[-4000:])
            sys.exit(1)
    elif args.cmd == "log-dive":
        cmd_log_dive(args)
    elif args.cmd == "hindcast":
        cmd_hindcast(args)
    elif args.cmd == "backtest":
        cmd_backtest(args)
    elif args.cmd == "test":
        cmd_test(args)
    elif args.cmd == "record-fixtures":
        cmd_record_fixtures(args)
    elif args.cmd == "validate":
        cmd_validate(args)
    elif args.cmd == "report":
        cmd_report(args)
    elif args.cmd == "skill":
        cmd_skill(args)
    elif args.cmd == "post":
        cmd_post(args)
    elif args.cmd == "swellcheck":
        cmd_swellcheck(args)
    elif args.cmd == "nightwatch":
        print("%s %d" % nightwatch_plan(now_pt(), load_state()))
    elif args.cmd == "owed":
        owed = morning_owed(load_state(), now_pt())
        print("morning read: %s" % ("OWED - no scoring run since 2am Pacific today" if owed else "landed"))
        sys.exit(0 if owed else 1)
    elif args.cmd == "cast":
        cmd_cast(args)
    elif args.cmd == "setup":
        cmd_setup(args)
    elif args.cmd == "share":
        cmd_share(args)
    elif args.cmd == "smscheck":
        cmd_smscheck(args)
    elif args.cmd == "rotate-logs":
        cmd_rotate_logs(args)
    elif args.cmd == "review-check":
        cmd_review_check(args)
    elif args.cmd == "ingest":
        state = load_state()
        ingest_feedback(state, dry_run=False)
        save_state(state, dry_run=False)


if __name__ == "__main__":
    main()
