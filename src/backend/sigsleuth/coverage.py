"""Coverage from signal surveys: saving a phone's uploaded measurements,
deciding which node each one heard, and the map's coverage cells.

A phone running the Meshtastic Android fork's signal survey, connected to its
own node (the survey node), records every LoRa packet that node hears with
where the phone was, and uploads them in batches of one session and up to
MAX_UPLOAD_MEASUREMENTS measurements (POST /api/v1/coverage/uploads).

- Retries are harmless: a (session, seq) already saved is ignored, and the
  reply's last_seq tells the phone where to continue.
- Unusable rows are skipped and counted by reason, never fatal: no position,
  a fix worse than MAX_ACCURACY_M or older than MAX_FIX_AGE_MS, a time
  outside the age limit or more than MAX_FUTURE_MS ahead, or a signal of
  MAX_RSSI_DBM or stronger. Usable rows past a session's cap per fine cell
  and relay byte (_cell_cap) are not saved either, but counted apart as
  capped: nothing was wrong with them.
- Everything is read before the write transaction opens, so it holds the
  write lock, which capture also needs, only to insert, to save its senders'
  OK to MQTT bits (reported.save_bit; skipped rows' too, unless their time
  is unsound) and to refresh their opt-outs
  (opt_out.refresh_opt_outs), a few seeks each.
- Each measurement is saved with its cell, its SNR margin and the node it
  heard (heard_node), decided at upload (schema.sql says why). Direct
  receptions uploaded later may decide recent relayed ones again
  (rescore_recent).
- The reply names each usable measurement's heard node as the map reads it,
  for the phone's relay list; a resent batch reads what was saved. It also
  says what the measurement adds to the map (new_flags).
- Once a session has ended, the phone may send its quiet squares: where it
  heard nothing, and for how long (UploadQuiet). The map draws a square
  quiet when two sessions agree (quiet_squares).

The map counts a measurement unless it is proven stale, and only while its
node is known alive or the measurement is recent (_ALIVE_SQL;
docs/coverage.md).
"""

import json
import math
import sqlite3
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from sigsleuth import relays
from sigsleuth.db import (
    NodeSummary,
    from_epoch_ms,
    nodes_by_id,
    now_ms,
    transaction,
)
from sigsleuth.decode import known_hop_start
from sigsleuth.derive import HOUR_MS, SavedHeader, is_direct_reception
from sigsleuth.opt_out import SHOWN_PACKET, opted_out, opted_out_sql, refresh_opt_outs
from sigsleuth.positions import own_reach
from sigsleuth.radio import (
    Radio,
    fade_margin,
    great_circle_km,
    same_settings,
)
from sigsleuth.relays import (
    ACTIVE_MS,
    DAY_MS,
    FAR_KM,
    NAME_KM,
    NEAR_KM,
    NEAR_MS,
    DirectSignal,
    NodeRadio,
    Relayed,
    RelayEvidence,
    RelayScores,
    cannot_relay,
    channel_radio,
    direct_signals,
    near_partners,
    node_km,
    node_radios,
    nodes_by_byte,
    possible,
    relay_probabilities,
    relay_terms,
    score_relays,
)
from sigsleuth.reported import save_bit

MAX_UPLOAD_MEASUREMENTS = 1_000
MAX_ACCURACY_M = 100
MAX_FIX_AGE_MS = 10_000
MAX_FUTURE_MS = 60 * 60 * 1_000
# A reception this strong was heard beside the node heard (its sender, or
# the relay of a relayed copy): skipped so a survey does not pinpoint where
# a node stands. The sender's OK to MQTT bit still counts (save_upload).
# Chosen 2026-11-27, not measured. Revisit once surveys are saved: the share
# skipped, and how far from the node heard a -60 dBm reception was.
MAX_RSSI_DBM = -60
# Measurements a session keeps per fine cell and relay byte, so a phone left
# in one place does not mark it out. Chosen 2026-11-27, not measured.
# Revisit once surveys are saved: how many cells lose measurements, and
# whether their margin or named relays change with more.
MAX_PER_SESSION_CELL = 3
# Quiet squares are Web Mercator tiles at QUIET_LEVEL, about 910 m across at
# 42°N: a fine cell is crossed in about 10 s at 80 km/h, and a survey often
# hears nothing for that long where there is coverage. A session's time in a
# square counts up to QUIET_MAX_PER_SESSION_MS, so a square needs two to reach
# QUIET_MIN_MS: one alone may be silent from its own setup (parked indoors, a
# node in a bag). Chosen 2026-11-29 on 72 surveyed sessions: a random 2
# minutes held no saved measurement 9% of the time, 60 s 21%. Revisit once
# phones upload quiet squares: how many quiet squares a later survey measured.
QUIET_LEVEL = 15
QUIET_MIN_MS = 120_000
QUIET_MAX_PER_SESSION_MS = 60_000
# An MQTT report of the same sender and packet ID within this long of the
# phone hearing it is the same transmission.
MQTT_MATCH_MS = HOUR_MS
# A relay candidate is survey heard (survey_heard, relays.SURVEY_HEARD_SCORE)
# when some survey node heard it directly within SURVEY_LINK_KM and
# SURVEY_LINK_MS of the phone. Pooled survey nodes rarely cover the same
# weeks, so 60 days lets one name the relays of another (2026-10-17); one
# window, as a node heard within the hour beat a better candidate heard
# earlier (2026-11-23). Not measured against the truth yet:
# scripts/coverage-backtest.py compares other bounds. The distance is the
# score's near links' (relays.NEAR_KM): both are hearing near the phone.
SURVEY_LINK_KM = NEAR_KM
SURVEY_LINK_MS = 60 * DAY_MS
# The survey app's relay node list (relay_nodes). Its reach reads took 1 s
# for 3,000 placed nodes on a laptop's two weeks of loranet.pl (2026-10-26);
# the app asks about once a day.
MAX_RELAY_NODES = 10_000
# Fine coverage cells are Web Mercator tiles at this zoom: about 305 m times
# cos(latitude) across, so 227 m at 42°N.
FINE_LEVEL = 17
MAX_MERCATOR_LATITUDE = 85.05112878

# How upload decided the heard node (heard_node), as saved. Uploads no longer
# guess nearest; the map reads saved nearest rows as unknown.
SavedHow = Literal[
    "direct",
    "reported",
    "gateway_link",
    "near_link",
    "sender_link",
    "survey_link",
    "nearest",
    "only_candidate",
    "unknown",
]
# How the map names the heard node: as saved, a nearest guess as unknown.
HeardHow = Literal[
    "direct",
    "reported",
    "gateway_link",
    "near_link",
    "sender_link",
    "survey_link",
    "only_candidate",
    "unknown",
]
# A survey direct reception: when, where, by which survey node and its RSSI.
Reception = tuple[int, float, float, int, int | None]
# Each node's direct receptions sending a relay byte, in time order.
NodeReceptions = dict[int, list[Reception]]


@dataclass
class DirectReceptions:
    """Survey nodes' direct receptions (heard_directly), by session radio
    (session_radio), relay byte and node, and the muted nodes among them
    (muted_nodes)."""

    by_radio: dict[Radio | None, dict[int, NodeReceptions]]
    muted: frozenset[int] = frozenset()
    # by_radio merged per network, for each radio nodes() was asked about.
    _networks: dict[Radio | None, dict[int, NodeReceptions]] = field(
        default_factory=dict, init=False, repr=False
    )

    def nodes(self, row: Mapping[str, Any]) -> NodeReceptions:
        """Each node's direct receptions sending a measurement row's relay
        byte, heard by any survey node on the row's network (same_network):
        a relay byte is the relay's, whichever survey node heard it, and
        survey apps may round one frequency differently."""
        radio = session_radio(row)
        if radio not in self._networks:
            self._networks[radio] = _merged(
                [by_byte for other, by_byte in self.by_radio.items() if same_network(radio, other)]
            )
        return self._networks[radio].get(int(row["relay_byte"]), {})


def _merged(radios: list[dict[int, NodeReceptions]]) -> dict[int, NodeReceptions]:
    """Several radios' receptions by relay byte and node as one, in time order."""
    if len(radios) <= 1:
        return radios[0] if radios else {}
    merged: dict[int, NodeReceptions] = defaultdict(lambda: defaultdict(list))
    for by_byte in radios:
        for byte, nodes in by_byte.items():
            for node, receptions in nodes.items():
                merged[byte][node].extend(receptions)
    for nodes in merged.values():
        for receptions in nodes.values():
            receptions.sort(key=lambda reception: reception[0])
    return merged


class UploadSession(BaseModel):
    """The phone's session and the survey node's radio settings."""

    id: str = Field(min_length=1, max_length=64)
    receiver_node_id: int = Field(ge=1, le=0xFFFFFFFF)
    receiver_name: str | None = Field(default=None, max_length=256)
    modem_preset: str | None = Field(default=None, max_length=64)
    spreading_factor: int | None = Field(default=None, ge=5, le=12)
    bandwidth_khz: float | None = None
    frequency_mhz: float | None = None
    app_version: str | None = Field(default=None, max_length=64)


class UploadMeasurement(BaseModel):
    """One packet the survey node heard. Times are epoch milliseconds on the
    phone's clock. A missing SNR or RSSI is null; a 0 SNR is a real reading,
    while a 0 RSSI or relay byte is missing, as in MQTT packets, and is saved
    as null."""

    seq: int = Field(ge=0)
    heard_at_ms: int
    latitude: float | None = None
    longitude: float | None = None
    accuracy_m: float | None = None
    fix_age_ms: int | None = None
    sender_node_id: int | None = Field(default=None, ge=0, le=0xFFFFFFFF)
    recipient_node_id: int | None = Field(default=None, ge=0, le=0xFFFFFFFF)
    packet_id: int | None = Field(default=None, ge=0, le=0xFFFFFFFF)
    rx_snr: float | None = None
    rx_rssi: int | None = None
    hop_start: int | None = Field(default=None, ge=0, le=7)
    hop_limit: int | None = Field(default=None, ge=0, le=7)
    relay_byte: int | None = Field(default=None, ge=0, le=255)
    ok_to_mqtt: bool | None = None
    default_key: bool | None = None

    @field_validator("rx_rssi", "relay_byte")
    @classmethod
    def _zero_is_missing(cls, value: int | None) -> int | None:
        return value or None


class UploadQuietSquare(BaseModel):
    """A QUIET_LEVEL square where the survey node, connected and with a
    usable fix, heard nothing for dwell_ms."""

    x: int = Field(ge=0, lt=1 << QUIET_LEVEL)
    y: int = Field(ge=0, lt=1 << QUIET_LEVEL)
    dwell_ms: int = Field(ge=1)


class UploadQuiet(BaseModel):
    """An ended session's quiet squares. The phone decides them, as only it
    sees every packet its node heard and when it was connected. ended_at_ms is
    when the session ended, on the phone's clock."""

    ended_at_ms: int
    squares: list[UploadQuietSquare] = Field(max_length=MAX_UPLOAD_MEASUREMENTS)


class Upload(BaseModel):
    session: UploadSession
    measurements: list[UploadMeasurement] = Field(max_length=MAX_UPLOAD_MEASUREMENTS)
    quiet: UploadQuiet | None = None


@dataclass(frozen=True)
class CoverageCandidate:
    """A possible relay, km from a measurement or a cell's centre. estimated:
    placed only by estimate; pages leave out its km, the upload's reply keeps
    it."""

    node_id: int
    long_name: str | None
    short_name: str | None
    km: float
    estimated: bool


@dataclass(frozen=True)
class UploadHeard:
    """The heard node as the map reads it (_SHOWN), or possible relay hints,
    and what the measurement adds to the map (new_flags): a cell, its relay
    byte in the cell, or its sender heard directly in the cell. A survey
    link's evidence (link_evidence): km from the measurement, its time minus
    the measurement's (ms, negative before), whether the measurement's own
    survey node heard it and its RSSI (None when not recorded); None for
    other hows. A near link's most observed near partner (relays.near_partners)
    and its km from the measurement, at upload; None for other hows, and
    when the name saved earlier differs from this upload's."""

    seq: int
    node_id: int | None
    how: HeardHow
    candidates: tuple[CoverageCandidate, ...] = ()
    link_km: float | None = None
    link_offset_ms: int | None = None
    link_mine: bool | None = None
    link_rssi: int | None = None
    near_node_id: int | None = None
    near_km: float | None = None
    new_cell: bool = False
    new_byte: bool = False
    new_direct: bool = False


@dataclass(frozen=True)
class UploadNode:
    node_id: int
    long_name: str | None
    short_name: str | None


@dataclass(frozen=True)
class UploadResult:
    """saved counts new measurements, already_saved those the server held
    from an earlier upload. skipped counts unusable ones by reason, capped
    usable ones left out by the cell cap (_cell_cap). last_seq
    is the highest seq in the batch, saved or not, so the phone continues
    after it; None for an empty batch. heard has each usable measurement's
    heard node and possible relays when unknown, read after rescore_recent,
    and nodes the names of those named. quiet_saved counts new quiet
    squares; None when the upload sent none."""

    saved: int
    already_saved: int
    skipped: dict[str, int] = field(default_factory=dict)
    capped: int = 0
    last_seq: int | None = None
    heard: list[UploadHeard] = field(default_factory=list)
    nodes: list[UploadNode] = field(default_factory=list)
    quiet_saved: int | None = None


def skip_reason(measurement: UploadMeasurement, *, now: int, max_age_days: int) -> str | None:
    """Why a measurement cannot be used, or None when it can. max_age_days
    is how long measurements are kept (0 for no limit): a phone that was
    offline may upload weeks late."""
    m = measurement
    if (
        m.latitude is None
        or m.longitude is None
        or not (-90 <= m.latitude <= 90 and -180 <= m.longitude <= 180)
        or (m.latitude == 0 and m.longitude == 0)
    ):
        return "no_position"
    if m.accuracy_m is not None and m.accuracy_m > MAX_ACCURACY_M:
        return "inaccurate"
    if m.fix_age_ms is not None and m.fix_age_ms > MAX_FIX_AGE_MS:
        return "old_fix"
    if (time_reason := _time_reason(m.heard_at_ms, now=now, max_age_days=max_age_days)) is not None:
        return time_reason
    if not m.sender_node_id:
        return "no_sender"
    if m.rx_rssi is not None and m.rx_rssi >= MAX_RSSI_DBM:
        return "too_close"
    return None


def _time_reason(at_ms: int, *, now: int, max_age_days: int) -> str | None:
    if max_age_days and at_ms < now - max_age_days * DAY_MS:
        return "too_old"
    if at_ms > now + MAX_FUTURE_MS:
        return "in_future"
    return None


def save_upload(
    connection: sqlite3.Connection, upload: Upload, *, max_age_days: int, alive_days: int
) -> UploadResult:
    """Save an upload's usable measurements, with their cells and heard
    nodes, its quiet squares, and their session. alive_days is as in
    _filter_values."""
    now = now_ms()
    skipped: Counter[str] = Counter()
    session = upload.session
    rows = []
    usable = []
    bits = []
    for m in upload.measurements:
        # The sender's bit counts whether or not the measurement is kept: a
        # skipped packet may be the only one telling that a node opted out.
        # Only its time must be sound, as the newest bit decides.
        if (
            m.ok_to_mqtt is not None
            and m.sender_node_id
            and _time_reason(m.heard_at_ms, now=now, max_age_days=max_age_days) is None
        ):
            bits.append((m.sender_node_id, m.ok_to_mqtt, m.heard_at_ms))
        reason = skip_reason(m, now=now, max_age_days=max_age_days)
        if reason is not None:
            skipped[reason] += 1
            continue
        usable.append(m)
        # As capture reads MQTT headers: an unknown hop start leaves both
        # hop fields unknown.
        hop_start = None
        if m.hop_start is not None and m.sender_node_id is not None:
            hop_start = known_hop_start(m.hop_start, m.hop_limit, m.relay_byte, m.sender_node_id)
        # Saved at its cell's centre: the map shows no finer place.
        assert m.latitude is not None and m.longitude is not None
        latitude, longitude = tile_centre(FINE_LEVEL, *fine_cell(m.latitude, m.longitude))
        rows.append(
            {
                "seq": m.seq,
                "heard_at": m.heard_at_ms,
                "latitude": latitude,
                "longitude": longitude,
                "accuracy_m": m.accuracy_m,
                "fix_age_ms": m.fix_age_ms,
                "sender_node_id": m.sender_node_id,
                "recipient_node_id": m.recipient_node_id,
                "packet_id": m.packet_id or None,
                "rx_snr": m.rx_snr,
                "rx_rssi": m.rx_rssi,
                "hop_start": hop_start,
                "hop_limit": None if hop_start is None else m.hop_limit,
                "relay_byte": m.relay_byte,
                "ok_to_mqtt": m.ok_to_mqtt,
                "default_key": m.default_key,
                "receiver_node_id": session.receiver_node_id,
                "spreading_factor": session.spreading_factor,
                "bandwidth_khz": session.bandwidth_khz,
                "frequency_mhz": session.frequency_mhz,
            }
        )
    measured = _as_saved(connection, session.id, rows)
    keep, replaced = _cell_cap(connection, session.id, measured)
    capped = len(measured) - len(keep)
    if capped:
        measured = [measured[index] for index in keep]
        usable = [usable[index] for index in keep]
    points = coverage_points(connection, measured)
    quiet = upload.quiet
    # Saved clamped: a longer stop counts no more, and is not kept.
    squares = (
        [
            (s.x, s.y, min(s.dwell_ms, QUIET_MAX_PER_SESSION_MS), quiet.ended_at_ms)
            for s in quiet.squares
        ]
        if quiet is not None
        and _time_reason(quiet.ended_at_ms, now=now, max_age_days=max_age_days) is None
        else []
    )
    saved = 0
    quiet_saved = 0
    with transaction(connection):
        connection.executemany(
            "DELETE FROM coverage_measurement WHERE id = ?", [(id_,) for id_ in replaced]
        )
        # No session without a measurement or quiet square: it would keep the
        # surveyor's radio with nothing to show.
        if measured or squares:
            connection.execute(
                """
                INSERT INTO coverage_session (
                    uuid, receiver_node_id, receiver_name, modem_preset, spreading_factor,
                    bandwidth_khz, frequency_mhz, app_version, first_uploaded_at, last_uploaded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?9, ?9)
                ON CONFLICT (uuid) DO UPDATE SET
                    receiver_node_id = excluded.receiver_node_id,
                    receiver_name = excluded.receiver_name,
                    modem_preset = excluded.modem_preset,
                    spreading_factor = excluded.spreading_factor,
                    bandwidth_khz = excluded.bandwidth_khz,
                    frequency_mhz = excluded.frequency_mhz,
                    app_version = excluded.app_version,
                    last_uploaded_at = max(last_uploaded_at, excluded.last_uploaded_at)
                """,
                (
                    session.id,
                    session.receiver_node_id,
                    session.receiver_name,
                    session.modem_preset,
                    session.spreading_factor,
                    session.bandwidth_khz,
                    session.frequency_mhz,
                    session.app_version,
                    now,
                ),
            )
            session_row_id = connection.execute(
                "SELECT id FROM coverage_session WHERE uuid = ?", (session.id,)
            ).fetchone()[0]
            for row, point in zip(measured, points, strict=True):
                saved += connection.execute(
                    """
                    INSERT OR IGNORE INTO coverage_measurement (
                        session_row_id, seq, heard_at, latitude, longitude, accuracy_m, fix_age_ms,
                        sender_node_id, recipient_node_id, packet_id,
                        rx_snr, rx_rssi, hop_start, hop_limit, relay_byte, ok_to_mqtt, default_key,
                        cell_x, cell_y, heard_node_id, heard_how, candidates, margin_db
                    ) VALUES (
                        :session_row_id, :seq, :heard_at, :latitude, :longitude, :accuracy_m,
                        :fix_age_ms, :sender_node_id, :recipient_node_id, :packet_id,
                        :rx_snr, :rx_rssi, :hop_start, :hop_limit, :relay_byte, :ok_to_mqtt,
                        :default_key,
                        :cell_x, :cell_y, :heard_node_id, :heard_how, :candidates, :margin_db
                    )
                    """,
                    {
                        **row,
                        "session_row_id": session_row_id,
                        "cell_x": point.cell_x,
                        "cell_y": point.cell_y,
                        "heard_node_id": point.heard.node_id,
                        "heard_how": point.heard.how,
                        "candidates": point.heard.candidates,
                        "margin_db": point.margin_db,
                    },
                ).rowcount
            quiet_saved = connection.executemany(
                """
                INSERT OR IGNORE INTO coverage_quiet (
                    session_row_id, cell_x, cell_y, dwell_ms, observed_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                [(session_row_id, *square) for square in squares],
            ).rowcount
        for sender, bit, heard_at in bits:
            save_bit(connection, sender, bit, heard_at)
        refresh_opt_outs(connection, {sender for sender, _, _ in bits})
    seqs = [m.seq for m in upload.measurements]
    last_seq = max(seqs) if seqs else None
    quiet_count = None if quiet is None else quiet_saved
    if not measured:
        return UploadResult(
            saved=0,
            already_saved=0,
            skipped=dict(skipped),
            capped=capped,
            last_seq=last_seq,
            heard=[],
            nodes=[],
            quiet_saved=quiet_count,
        )
    # Already saved rows too: when rescoring fails after the insert commits,
    # the phone gets a 503 and resends the batch, which saves nothing.
    rescore_recent(
        connection,
        session_row_id,
        [row for row in measured if is_direct(row)],
        {int(row["seq"]) for row in measured},
        alive_days=alive_days,
    )
    maybe = {m.seq: point.heard.maybe for m, point in zip(usable, points, strict=True)}
    news = new_flags(connection, session_row_id, list(maybe), alive_days=alive_days)
    heard = []
    for h in saved_heard(connection, session_row_id, maybe):
        cell, byte, direct = news.get(h.seq, (False, False, False))
        heard.append(replace(h, new_cell=cell, new_byte=byte, new_direct=direct))
    # The near partner behind a near link decided now; a resent measurement's
    # saved name may be another.
    near = {
        m.seq: point.heard
        for m, point in zip(usable, points, strict=True)
        if point.heard.near is not None
    }
    for index, h in enumerate(heard):
        decided = near.get(h.seq)
        if h.how == "near_link" and decided is not None and decided.node_id == h.node_id:
            assert decided.near is not None
            partner, km = decided.near
            heard[index] = replace(h, near_node_id=partner, near_km=round(km, 1))
    named = nodes_by_id(
        connection,
        {node for h in heard for node in (h.node_id, h.near_node_id) if node is not None},
    )
    return UploadResult(
        saved=saved,
        already_saved=len(measured) - saved,
        skipped=dict(skipped),
        capped=capped,
        last_seq=last_seq,
        heard=heard,
        nodes=[UploadNode(n.node_id, n.long_name, n.short_name) for n in named.values()],
        quiet_saved=quiet_count,
    )


_MEASUREMENT_FIELDS = (
    "heard_at",
    "latitude",
    "longitude",
    "accuracy_m",
    "fix_age_ms",
    "sender_node_id",
    "recipient_node_id",
    "packet_id",
    "rx_snr",
    "rx_rssi",
    "hop_start",
    "hop_limit",
    "relay_byte",
    "ok_to_mqtt",
    "default_key",
)


def _as_saved(
    connection: sqlite3.Connection, session_uuid: str, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The rows, those already saved as saved: a phone that resends one may
    send another fix, which the save ignores."""
    saved = {
        int(row["seq"]): dict(row)
        for row in connection.execute(
            f"""
            SELECT m.seq, {", ".join(f"m.{field}" for field in _MEASUREMENT_FIELDS)}
            FROM coverage_session AS s
            JOIN coverage_measurement AS m ON m.session_row_id = s.id
            WHERE s.uuid = ? AND m.seq IN (SELECT value FROM json_each(?))
            """,
            (session_uuid, json.dumps([row["seq"] for row in rows])),
        )
    }
    return [{**row, **saved.get(row["seq"], {})} for row in rows]


def _cell_cap(
    connection: sqlite3.Connection, session_uuid: str, rows: Sequence[Mapping[str, Any]]
) -> tuple[list[int], list[int]]:
    """The indices of the rows to save, and the IDs of the session's saved
    measurements they replace: MAX_PER_SESSION_CELL per cell and relay byte,
    a direct reception in a full one replacing its newest relayed one. Rows
    already saved stay, so a resent batch gets the same answer."""
    cells = [fine_cell(row["latitude"], row["longitude"]) for row in rows]
    # (seq, direct, saved ID, index in rows) by cell and relay byte.
    buckets: dict[tuple[int, int, int], list[tuple[int, bool, int | None, int | None]]] = (
        defaultdict(list)
    )
    saved_seqs = set()
    session = connection.execute(
        "SELECT id FROM coverage_session WHERE uuid = ?", (session_uuid,)
    ).fetchone()
    if session is not None:
        for x, y in sorted(set(cells)):
            for id_, seq, byte, how in connection.execute(
                """
                SELECT id, seq, coalesce(relay_byte, 0), heard_how
                FROM coverage_measurement INDEXED BY coverage_measurement_cell
                WHERE cell_x = ? AND cell_y = ? AND session_row_id = ?
                """,
                (x, y, session[0]),
            ):
                saved_seqs.add(int(seq))
                buckets[(x, y, int(byte))].append((int(seq), how == "direct", int(id_), None))
    keep = set()
    replaced = []
    first: dict[int, int] = {}
    repeated = []
    for index in sorted(range(len(rows)), key=lambda index: int(rows[index]["seq"])):
        row = rows[index]
        seq = int(row["seq"])
        if seq in saved_seqs:
            keep.add(index)
            continue
        if seq in first:
            repeated.append((index, first[seq]))
            continue
        first[seq] = index
        bucket = buckets[(*cells[index], int(row["relay_byte"] or 0))]
        direct = is_direct(row)
        if len(bucket) >= MAX_PER_SESSION_CELL:
            relayed = [entry for entry in bucket if not entry[1]]
            if not direct or not relayed:
                continue
            newest = max(relayed)
            bucket.remove(newest)
            if newest[3] is None:
                assert newest[2] is not None
                replaced.append(newest[2])
            else:
                keep.discard(newest[3])
        bucket.append((seq, direct, None, index))
        keep.add(index)
    keep.update(index for index, original in repeated if original in keep)
    return sorted(keep), replaced


def saved_heard(
    connection: sqlite3.Connection, session_row_id: int, maybe: Mapping[int, Sequence[int]]
) -> list[UploadHeard]:
    """The heard node of a session's saved measurements with these seqs, with
    a survey link's evidence, else their maybe nodes (heard_node), km from
    the measurement; nodes that turned OK to MQTT off are never suggested."""
    if not maybe:
        return []
    rows = connection.execute(
        f"""
        SELECT m.seq, {_SHOWN} AS node_id, {_SHOWN_HOW} AS how, {SURVEY_LINK_COLUMNS}
        FROM {_MEASUREMENTS}
        JOIN coverage_session AS s ON s.id = m.session_row_id
        WHERE m.session_row_id = ? AND m.seq IN (SELECT value FROM json_each(?))
        ORDER BY m.seq
        """,
        (session_row_id, json.dumps(sorted(maybe))),
    ).fetchall()
    hidden = opted_out(connection)
    unknown = {
        int(row["seq"]): [node for node in maybe.get(int(row["seq"]), ()) if node not in hidden]
        for row in rows
        if row["node_id"] is None
    }
    placed = nodes_by_id(connection, {node for nodes in unknown.values() for node in nodes})
    receptions = _link_receptions(connection, [row for row in rows if row["how"] == "survey_link"])
    heard = []
    for row in rows:
        found = (
            link_evidence(receptions.nodes(row).get(int(row["node_id"]), []), row)
            if row["how"] == "survey_link"
            else None
        )
        candidates = []
        for node in unknown.get(int(row["seq"]), []):
            place = placed.get(node)
            km = None if place is None else node_km(place, (row["latitude"], row["longitude"]))
            if place is not None and km is not None:
                candidates.append(
                    CoverageCandidate(
                        node, place.long_name, place.short_name, round(km, 1), place.estimated
                    )
                )
                if len(candidates) == CELL_CANDIDATES:
                    break
        heard.append(
            UploadHeard(
                int(row["seq"]),
                row["node_id"],
                row["how"],
                tuple(candidates),
                link_km=None if found is None else round(found.km, 1),
                link_offset_ms=None if found is None else found.offset_ms,
                link_mine=None if found is None else found.heard_by == row["receiver_node_id"],
                link_rssi=None if found is None else found.rssi,
            )
        )
    return heard


def _link_receptions(
    connection: sqlite3.Connection, rows: Sequence[Mapping[str, Any]]
) -> DirectReceptions:
    """Every survey node's direct receptions of the nodes the rows' survey
    links name (node_id), within SURVEY_LINK_MS of them: what link_evidence
    reads. Narrower than survey_receptions, which reads every node sending
    the rows' relay bytes."""
    if not rows:
        return heard_directly([])
    times = [int(row["heard_at"]) for row in rows]
    reach = SURVEY_LINK_MS
    return heard_directly(
        connection.execute(
            f"""
            SELECT {SURVEY_LINK_COLUMNS}
            FROM coverage_measurement AS m INDEXED BY coverage_measurement_sender
            JOIN coverage_session AS s ON s.id = m.session_row_id
            WHERE m.sender_node_id IN (SELECT value FROM json_each(:nodes))
              AND m.heard_at BETWEEN :start AND :end AND m.heard_how = 'direct'
            """,
            {
                "nodes": json.dumps(sorted({int(row["node_id"]) for row in rows})),
                "start": min(times) - reach,
                "end": max(times) + reach,
            },
        )
    )


def new_flags(
    connection: sqlite3.Connection, session_row_id: int, seqs: Sequence[int], *, alive_days: int
) -> dict[int, tuple[bool, bool, bool]]:
    """Whether each saved measurement adds a square, its relay byte in it, or
    its sender heard directly there, compared with other sessions on the
    same network (network_sessions). Only measurements the map counts
    (_ALIVE_SQL) are compared or flagged; the session's own never are
    compared, so a resent batch gets the same answer."""
    if not seqs:
        return {}
    values = {
        "session": session_row_id,
        "seqs": json.dumps(sorted(seqs)),
        "network": json.dumps(network_sessions(connection, session_row_id)),
        "alive_since": alive_since(alive_days),
    }
    rows = connection.execute(
        f"""
        SELECT m.seq, m.cell_x, m.cell_y, m.relay_byte, m.sender_node_id,
               {_SHOWN_HOW} AS how
        FROM {_MEASUREMENTS}
        WHERE m.session_row_id = :session AND m.seq IN (SELECT value FROM json_each(:seqs))
          {_ALIVE_SQL}
        """,
        values,
    ).fetchall()
    if not rows:
        return {}
    # One scan per cell of the measurements the map counts there.
    cells: set[tuple[int, int]] = set()
    bytes_there: set[tuple[int, int, int]] = set()
    direct_there: set[tuple[int, int, int]] = set()
    for x, y in sorted({(int(row["cell_x"]), int(row["cell_y"])) for row in rows}):
        for byte, sender in connection.execute(
            f"""
            SELECT DISTINCT m.relay_byte,
                   CASE WHEN {_SHOWN_HOW} = 'direct' THEN m.sender_node_id END
            FROM {_MEASUREMENTS}
            WHERE m.cell_x = :x AND m.cell_y = :y AND m.session_row_id != :session
              AND +m.session_row_id IN (SELECT value FROM json_each(:network))
              {_ALIVE_SQL}
            """,
            {**values, "x": x, "y": y},
        ):
            cells.add((x, y))
            if byte:
                bytes_there.add((x, y, int(byte)))
            if sender is not None:
                direct_there.add((x, y, int(sender)))
    flags = {}
    for row in rows:
        x, y, byte = int(row["cell_x"]), int(row["cell_y"]), row["relay_byte"]
        flags[int(row["seq"])] = (
            (x, y) not in cells,
            bool(byte) and (x, y, int(byte)) not in bytes_there,
            row["how"] == "direct" and (x, y, int(row["sender_node_id"])) not in direct_there,
        )
    return flags


@dataclass(frozen=True)
class HeardNode:
    """Which node's transmission the survey node received, and how upload
    decided that (SavedHow). node_id is None when unknown. candidates counts
    the possible candidates (heard_node); 1 when heard directly. maybe holds
    the candidates with evidence first, for the upload's reply when
    the saved measurement is unknown: a resent one keeps its first name."""

    node_id: int | None
    how: SavedHow
    candidates: int
    maybe: tuple[int, ...] = ()
    # A near link's most observed near partner and its km.
    near: tuple[int, float] | None = None


@dataclass(frozen=True)
class CoveragePoint:
    """What an upload decides about a measurement (schema.sql)."""

    cell_x: int
    cell_y: int
    heard_at: int
    sender_node_id: int
    heard: HeardNode
    margin_db: float | None


def coverage_points(
    connection: sqlite3.Connection, rows: Sequence[Mapping[str, Any]]
) -> list[CoveragePoint]:
    """The coverage points of measurement rows, each with its session's
    receiver_node_id and radio settings (spreading_factor, bandwidth_khz,
    frequency_mhz)."""
    if not rows:
        return []
    direct = survey_receptions(
        connection, rows, own=[{**row, "heard_how": "direct"} for row in rows if is_direct(row)]
    )
    # Older than an hour: not uploaded live, so its own hour's links decide.
    recent = now_ms() - HOUR_MS
    heard = decide_heard(
        connection, rows, direct, by_hour=[int(row["heard_at"]) < recent for row in rows]
    )
    return [_point(row, found) for row, found in zip(rows, heard, strict=True)]


def decide_heard(
    connection: sqlite3.Connection,
    rows: Sequence[Mapping[str, Any]],
    direct: DirectReceptions,
    *,
    by_hour: Sequence[bool],
) -> list[HeardNode]:
    """heard_node of each row, with links of the last day, or of a day
    either side of its hour where by_hour says so: an upload made offline
    scores against its own day's links."""
    groups: dict[int | None, list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        heard_at = int(row["heard_at"])
        groups[heard_at - heard_at % HOUR_MS if by_hour[index] else None].append(index)
    reach = None
    if len(groups) > 1:
        relay_bytes = {int(row["relay_byte"]) for row in rows if row["relay_byte"]}
        candidates = nodes_by_byte(connection, relay_bytes)
        reach = own_reach(
            connection, {node for nodes in candidates.values() for node in nodes}, from_km=NAME_KM
        )
    found: list[HeardNode | None] = [None] * len(rows)
    for hour, indices in groups.items():
        its = [rows[index] for index in indices]
        evidence = relay_evidence(connection, its, links_around=hour, reach=reach)
        for index, row in zip(indices, its, strict=True):
            found[index] = heard_node(connection, evidence, direct, row)
    return [heard for heard in found if heard is not None]


def relay_evidence(
    connection: sqlite3.Connection,
    rows: Sequence[Mapping[str, Any]],
    *,
    links_around: int | None = None,
    reach: Mapping[int, float] | None = None,
) -> RelayEvidence:
    """The RelayEvidence for naming the relays of measurement rows, with
    links of the last day or around links_around (relays.relay_evidence)."""
    return relays.relay_evidence(
        connection,
        {row["relay_byte"] for row in rows if row["relay_byte"]},
        {int(row["sender_node_id"]) for row in rows},
        [int(row["heard_at"]) for row in rows],
        radios={radio for row in rows if (radio := session_radio(row)) is not None},
        one_hop_senders={
            int(row["sender_node_id"])
            for row in rows
            if row["hop_start"] is not None
            and row["hop_limit"] is not None
            and row["hop_start"] - row["hop_limit"] == 1
        },
        links_around=links_around,
        reach=reach,
        places=[(row["latitude"], row["longitude"]) for row in rows],
    )


def _point(row: Mapping[str, Any], heard: HeardNode) -> CoveragePoint:
    """A measurement row's coverage point, with the node it heard."""
    cell_x, cell_y = fine_cell(row["latitude"], row["longitude"])
    snr, spreading_factor = row["rx_snr"], row["spreading_factor"]
    return CoveragePoint(
        cell_x=cell_x,
        cell_y=cell_y,
        heard_at=int(row["heard_at"]),
        sender_node_id=int(row["sender_node_id"]),
        heard=heard,
        margin_db=None
        if snr is None or spreading_factor is None
        else round(fade_margin(snr, spreading_factor), 2),
    )


def fine_cell(latitude: float, longitude: float) -> tuple[int, int]:
    """The fine coverage cell holding a position: its Web Mercator tile at
    zoom FINE_LEVEL, as (x, y)."""
    return tile(latitude, longitude, FINE_LEVEL)


def tile(latitude: float, longitude: float, level: int) -> tuple[int, int]:
    """The Web Mercator tile at a zoom level that holds a position."""
    scale = 1 << level
    latitude = max(min(latitude, MAX_MERCATOR_LATITUDE), -MAX_MERCATOR_LATITUDE)
    phi = math.radians(latitude)
    x = int((longitude + 180) / 360 * scale)
    y = int((1 - math.log(math.tan(phi) + 1 / math.cos(phi)) / math.pi) / 2 * scale)
    return min(max(x, 0), scale - 1), min(max(y, 0), scale - 1)


def heard_node(
    connection: sqlite3.Connection,
    evidence: RelayEvidence,
    direct: DirectReceptions,
    row: Mapping[str, Any],
) -> HeardNode:
    """The node a measurement heard:

    1. direct: the survey node heard the sender itself, by the map's rule for
       direct receptions (is_direct_reception).
    2. A relay, by relays.RelayScores.named among the possible candidates,
       with the MQTT gateways' reports of the same packet (mqtt_reports) and
       surveys' direct receptions nearby (survey_heard).
    3. unknown: no relay byte (older firmware), or nothing names one; maybe
       lists the likeliest candidates with some evidence.
    """
    sender = int(row["sender_node_id"])
    if is_direct(row):
        return HeardNode(sender, "direct", 1)
    if not row["relay_byte"]:
        return HeardNode(None, "unknown", 0)
    score = score_measurement(connection, evidence, direct, row)
    scores = score.scores
    if not scores.terms:
        return HeardNode(None, "unknown", 0)
    named = scores.named()
    maybe = tuple(scores.hints())
    # A survey receiver hears no candidate in relay_terms' heard.
    if named is None or named[1] == "receiver_heard":
        return HeardNode(None, "unknown", len(scores.terms), maybe)
    near = None
    if named[1] == "near_link":
        partner, km, _ = near_partners(evidence, score.copy, named[0])[0]
        near = (partner, km)
    return HeardNode(named[0], named[1], len(scores.terms), maybe, near)


@dataclass(frozen=True)
class MeasurementScore:
    """How heard_node scores a relayed measurement: its copy and its possible
    candidates' scores, with the co-hearers' signal profiles they read and
    the nodes survey_heard gives."""

    copy: Relayed
    signals: Mapping[tuple[int, int], DirectSignal]
    scores: RelayScores
    survey_heard: frozenset[int] = frozenset()


def score_measurement(
    connection: sqlite3.Connection,
    evidence: RelayEvidence,
    direct: DirectReceptions,
    row: Mapping[str, Any],
) -> MeasurementScore:
    """The MeasurementScore of a measurement row with a relay byte."""
    copy = Relayed(
        sender=int(row["sender_node_id"]),
        receiver=int(row["receiver_node_id"]),
        at=int(row["heard_at"]),
        position=(row["latitude"], row["longitude"]),
        radio=session_radio(row),
        hop_start=row["hop_start"],
        hop_limit=row["hop_limit"],
        relay_byte=int(row["relay_byte"]),
        reports=[]
        if row["hop_limit"] is None
        else [
            (
                int(report["gateway_node_id"]),
                report["hop_limit"],
                report["relay_byte"],
                report["rx_snr"],
            )
            for report in mqtt_reports(connection, row)
        ],
    )
    candidates = possible(evidence, copy)
    signals = (
        direct_signals(
            connection,
            ((node, gateway) for node in candidates for gateway in copy.cohearers()),
            copy.at,
        )
        if candidates
        else {}
    )
    heard_on = set() if copy.radio is None else {copy.radio}
    heard, active = survey_heard(direct, row)
    heard = frozenset(
        node for node in heard if not cannot_relay(evidence.radios.get(node), heard_on)
    )
    terms = relay_terms(evidence, copy, signals, survey_heard=heard, survey_active=active & heard)
    return MeasurementScore(copy, signals, RelayScores(terms, relay_probabilities(terms)), heard)


def session_radio(row: Mapping[str, Any]) -> Radio | None:
    """The radio settings of a row's survey session; None when it sent none."""
    if not row["spreading_factor"]:
        return None
    return Radio(
        int(row["spreading_factor"]),
        row["bandwidth_khz"],
        exact=True,
        frequency_mhz=row["frequency_mhz"],
    )


def same_network(a: Radio | None, b: Radio | None) -> bool:
    """Whether two survey sessions' radios (session_radio) are on one
    network: radio.same_settings, or both without settings."""
    return a == b or (a is not None and b is not None and same_settings(a, b))


def network_sessions(connection: sqlite3.Connection, session_row_id: int) -> list[int]:
    """The survey sessions on one network with session_row_id, itself
    included (same_network)."""
    radios = _session_radios(connection)
    mine = radios.get(session_row_id)
    return [session for session, radio in radios.items() if same_network(radio, mine)]


def _session_radios(connection: sqlite3.Connection) -> dict[int, Radio | None]:
    """Each survey session's radio (session_radio), by row ID."""
    return {
        int(row["id"]): session_radio(row)
        for row in connection.execute(
            "SELECT id, spreading_factor, bandwidth_khz, frequency_mhz FROM coverage_session"
        )
    }


def is_direct(row: Mapping[str, Any]) -> bool:
    """Whether a measurement row heard its sender itself (is_direct_reception)."""
    header = SavedHeader(
        row["rx_snr"], row["rx_rssi"], row["hop_start"], row["hop_limit"], row["relay_byte"]
    )
    return is_direct_reception(int(row["sender_node_id"]), int(row["receiver_node_id"]), header)


def mqtt_reports(connection: sqlite3.Connection, row: Mapping[str, Any]) -> list[sqlite3.Row]:
    """MQTT gateways' reports of the measurement's packet: the same sender and
    packet ID, saved within MQTT_MATCH_MS of when the phone heard it."""
    if row["packet_id"] is None:
        return []
    return connection.execute(
        """
        SELECT r.id, r.gateway_node_id, r.hop_start, r.hop_limit, r.relay_byte,
               r.rx_snr, r.rx_rssi
        FROM packet AS t INDEXED BY packet_identity_time
        JOIN reception AS r ON r.packet_row_id = t.id
        WHERE t.sender_node_id = :sender AND t.packet_id = :packet
          AND t.last_received_at >= :heard_at - :window
          AND t.first_received_at <= :heard_at + :window
        ORDER BY r.id
        """,
        {
            "sender": row["sender_node_id"],
            "packet": row["packet_id"],
            "heard_at": row["heard_at"],
            "window": MQTT_MATCH_MS,
        },
    ).fetchall()


def rescore_recent(
    connection: sqlite3.Connection,
    session_row_id: int,
    direct: Sequence[Mapping[str, Any]],
    seqs: Collection[int],
    *,
    alive_days: int,
) -> None:
    """Decide again the relayed measurements an upload's direct receptions
    may name differently: those whose links are all still kept (at most the
    last NEAR_MS), and older unnamed ones while MQTT history lasts, since an
    older name's links may be gone. Only changed names are written: a phone
    that records all day re-checks thousands of measurements per upload,
    and capture waits on the write."""
    if not direct:
        return
    now = now_ms()
    kept = alive_days * DAY_MS  # 0 keeps for ever
    full_from = now - (min(NEAR_MS, max(0, kept - NEAR_MS)) if kept else NEAR_MS)
    tail_from = full_from
    (history_from,) = connection.execute(
        "SELECT min(hour_start) FROM node_activity_hour"
    ).fetchone()
    if history_from is not None:
        oldest = max(now - kept + DAY_MS, int(history_from)) if kept else int(history_from)
        tail_from = min(full_from, oldest)
    radios = _session_radios(connection)
    mine = radios.get(session_row_id)
    by_byte: dict[int, list[Mapping[str, Any]]] = defaultdict(list)
    for row in direct:
        by_byte[int(row["relay_byte"])].append(row)
    rows = [
        dict(row)
        for row in connection.execute(
            f"""
            SELECT {SURVEY_LINK_COLUMNS}, m.session_row_id, m.seq, m.packet_id, m.hop_start,
                   m.hop_limit, m.heard_node_id, m.candidates
            FROM coverage_measurement AS m INDEXED BY coverage_measurement_time
            JOIN coverage_session AS s ON s.id = m.session_row_id
            WHERE m.heard_at >= :tail_from AND m.heard_how != 'direct'
              AND m.relay_byte IN (SELECT value FROM json_each(:bytes))
              AND +m.session_row_id IN (SELECT value FROM json_each(:sessions))
              AND (m.heard_at >= :full_from OR m.heard_how IN ('unknown', 'nearest'))
            """,
            {
                "tail_from": tail_from,
                "full_from": full_from,
                "bytes": json.dumps(sorted(by_byte)),
                "sessions": json.dumps(
                    [session for session, radio in radios.items() if same_network(radio, mine)]
                ),
            },
        )
    ]
    rows = [
        row
        for row in rows
        if not (row["session_row_id"] == session_row_id and row["seq"] in seqs)
        and any(
            abs(int(other["heard_at"]) - int(row["heard_at"])) <= SURVEY_LINK_MS
            and great_circle_km(
                row["latitude"], row["longitude"], other["latitude"], other["longitude"]
            )
            <= SURVEY_LINK_KM
            for other in by_byte[int(row["relay_byte"])]
        )
    ]
    if not rows:
        return
    saved = _direct_rows(connection, rows)
    after = _with_muted(connection, heard_directly(saved))
    new = {(session_row_id, int(row["seq"])) for row in direct}
    before = heard_directly(
        reception
        for reception in saved
        if (int(reception["session_row_id"]), int(reception["seq"])) not in new
    )
    before.muted = after.muted
    changed = [row for row in rows if survey_heard(before, row) != survey_heard(after, row)]
    if not changed:
        return
    heard = decide_heard(connection, changed, after, by_hour=[True] * len(changed))
    updates = [
        (found.node_id, found.how, found.candidates, int(row["id"]))
        for row, found in zip(changed, heard, strict=True)
        if (found.node_id, found.how, found.candidates)
        != (row["heard_node_id"], row["heard_how"], row["candidates"])
    ]
    if updates:
        with transaction(connection):
            connection.executemany(
                """
                UPDATE coverage_measurement SET heard_node_id = ?, heard_how = ?, candidates = ?
                WHERE id = ?
                """,
                updates,
            )


# The measurement and session columns survey receptions read (m and s).
SURVEY_LINK_COLUMNS = """
    m.id, m.heard_at, m.latitude, m.longitude, m.sender_node_id, m.relay_byte, m.heard_how,
    m.rx_rssi, m.rx_snr, s.receiver_node_id, s.spreading_factor, s.bandwidth_khz, s.frequency_mhz
"""


def heard_directly(rows: Iterable[Mapping[str, Any]]) -> DirectReceptions:
    """The direct receptions among rows (SURVEY_LINK_COLUMNS), each node's
    in time order."""
    heard: dict[Radio | None, dict[int, NodeReceptions]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    for row in rows:
        if row["heard_how"] == "direct":
            heard[session_radio(row)][int(row["relay_byte"])][int(row["sender_node_id"])].append(
                (
                    int(row["heard_at"]),
                    row["latitude"],
                    row["longitude"],
                    int(row["receiver_node_id"]),
                    row["rx_rssi"] or None,  # 0 is an RSSI not recorded.
                )
            )
    for by_byte in heard.values():
        for nodes in by_byte.values():
            for receptions in nodes.values():
                receptions.sort(key=lambda reception: reception[0])
    return DirectReceptions(heard)


def survey_receptions(
    connection: sqlite3.Connection,
    rows: Sequence[Mapping[str, Any]],
    *,
    own: Iterable[Mapping[str, Any]] = (),
) -> DirectReceptions:
    """Every survey node's direct receptions of nodes sending the rows' relay
    bytes within SURVEY_LINK_MS of them, saved or among own (rows not saved
    yet): what survey_heard reads for those rows."""
    return _with_muted(connection, heard_directly([*_direct_rows(connection, rows), *own]))


def _direct_rows(
    connection: sqlite3.Connection, rows: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """survey_receptions' saved direct receptions (SURVEY_LINK_COLUMNS, with
    their session_row_id and seq)."""
    relayed = [row for row in rows if row["relay_byte"]]
    if not relayed:
        return []
    times = [int(row["heard_at"]) for row in relayed]
    found = connection.execute(
        f"""
        SELECT {SURVEY_LINK_COLUMNS}, m.session_row_id, m.seq
        FROM coverage_measurement AS m INDEXED BY coverage_measurement_time
        JOIN coverage_session AS s ON s.id = m.session_row_id
        WHERE m.heard_at BETWEEN :start AND :end AND m.heard_how = 'direct'
          AND m.relay_byte IN (SELECT value FROM json_each(:bytes))
        """,
        {
            "start": min(times) - SURVEY_LINK_MS,
            "end": max(times) + SURVEY_LINK_MS,
            "bytes": json.dumps(sorted({int(row["relay_byte"]) for row in relayed})),
        },
    )
    return [dict(row) for row in found]


def _with_muted(connection: sqlite3.Connection, heard: DirectReceptions) -> DirectReceptions:
    heard.muted = muted_nodes(connection, heard)
    return heard


def muted_nodes(connection: sqlite3.Connection, heard: DirectReceptions) -> frozenset[int]:
    """The nodes in heard whose role is CLIENT_MUTE now, which never
    rebroadcast. Only the current role is kept, so a node muted after a
    survey stops counting for packets it relayed before: on route truth,
    0.5% of true relays carry the role (docs/relay-evidence.md)."""
    nodes = {node for by_byte in heard.by_radio.values() for n in by_byte.values() for node in n}
    if not nodes:
        return frozenset()
    rows = connection.execute(
        """
        SELECT node_id FROM node_current
        WHERE node_id IN (SELECT value FROM json_each(?)) AND role = 'CLIENT_MUTE'
        """,
        (json.dumps(sorted(nodes)),),
    )
    return frozenset(int(row[0]) for row in rows)


def survey_heard(
    heard: DirectReceptions,
    row: Mapping[str, Any],
    *,
    km: float = SURVEY_LINK_KM,
    within_ms: int = SURVEY_LINK_MS,
) -> tuple[frozenset[int], frozenset[int]]:
    """The nodes survey evidence says may have relayed a measurement row's
    packet (relays.SURVEY_HEARD_SCORE): those any survey node on its network
    heard directly, sending the same relay byte within km and within_ms of
    the phone; and those of them heard within relays.ACTIVE_MS, anywhere.
    A node never relays its own packet, a survey node never records its own
    rebroadcast, and a muted (muted_nodes) node is left out."""
    nodes = heard.nodes(row)
    excluded = (row["sender_node_id"], row["receiver_node_id"])
    found = frozenset(
        node
        for node, receptions in nodes.items()
        if node not in excluded
        and node not in heard.muted
        and _heard_near(receptions, row, within_ms, km)
    )
    active = frozenset(node for node in found if _heard_near(nodes[node], row, ACTIVE_MS, math.inf))
    return found, active


@dataclass(frozen=True)
class LinkEvidence:
    """A direct reception behind a survey link: km from the measurement, its
    time minus the measurement's (ms, negative before), the survey node
    that heard it and its RSSI (None when not recorded)."""

    km: float
    offset_ms: int
    heard_by: int
    rssi: int | None


def link_evidence(receptions: list[Reception], row: Mapping[str, Any]) -> LinkEvidence | None:
    """Of a node's direct receptions (time-sorted) within SURVEY_LINK_KM and
    SURVEY_LINK_MS of a measurement row, the one closest in time,
    the earlier on a tie; None when there is none."""
    at, reach = int(row["heard_at"]), SURVEY_LINK_MS
    # Outward from the row's time, so the first reception close enough is the
    # answer: a node heard all day by a survey has thousands in reach.
    later = bisect_left(receptions, at, key=lambda reception: reception[0])
    earlier = later - 1
    while True:
        if earlier >= 0 and (
            later == len(receptions) or at - receptions[earlier][0] <= receptions[later][0] - at
        ):
            reception, earlier = receptions[earlier], earlier - 1
        elif later < len(receptions):
            reception, later = receptions[later], later + 1
        else:
            return None
        heard_at, latitude, longitude, heard_by, rssi = reception
        if abs(heard_at - at) > reach:
            return None
        km = great_circle_km(row["latitude"], row["longitude"], latitude, longitude)
        if km <= SURVEY_LINK_KM:
            return LinkEvidence(km, heard_at - at, heard_by, rssi)


def _heard_near(
    receptions: list[Reception], row: Mapping[str, Any], within_ms: int, km: float
) -> bool:
    """Whether any of a node's direct receptions (time-sorted) was within
    within_ms and km of the measurement row."""
    at = int(row["heard_at"])
    first = bisect_left(receptions, at - within_ms, key=lambda reception: reception[0])
    # By index: a slice would copy every later reception for each measurement.
    for index in range(first, len(receptions)):
        heard_at, latitude, longitude, _, _ = receptions[index]
        if heard_at > at + within_ms:
            return False
        if great_circle_km(row["latitude"], row["longitude"], latitude, longitude) <= km:
            return True
    return False


# The map asks for cells at its zoom + CELL_ZOOM_OFFSET, between these levels.
# MapLibre draws the world 512 px wide at zoom 0, so a cell is 8 to 16 px wide
# on screen until the fine level, when it grows with the zoom.
CELL_ZOOM_OFFSET = 6
MIN_CELL_LEVEL = 8
MAX_CELLS = 5_000
CELL_MAX_NODES = 50
CELL_CANDIDATES = 3
# A cell lists candidates for its commonest unknown relays only: each byte
# costs about 3 ms on a live copy (2026-10-18).
CELL_CANDIDATE_RELAYS = 10
EARTH_CIRCUMFERENCE_M = 40_075_016.686

# Measurements as the map reads them, aliased m: the heard node (_HEARD) and
# how it was named (_HOW). Saved nearest guesses read as unknown (heard_node
# says why).
_MEASUREMENTS = "coverage_measurement AS m"
_HEARD = "CASE WHEN m.heard_how != 'nearest' THEN m.heard_node_id END"
_HOW = "CASE WHEN m.heard_how = 'nearest' THEN 'unknown' ELSE m.heard_how END"
# The most certain way a node was identified in a cell comes first.
_HOW_ORDER: tuple[HeardHow, ...] = (
    "direct",
    "gateway_link",
    "near_link",
    "survey_link",
    "reported",
    "sender_link",
    "only_candidate",
    "unknown",
)

# Whether a measurement is still true as far as SigSleuth can tell
# (docs/coverage.md). With its heard node in node_current, it counts from the
# node's last move on, as links.trusted_sql (though a doubtful
# position does not make a reception wrong). Otherwise it counts while
# recent (:alive_since, when node_current forgets a node), or while a survey
# has heard a packet the node sent since then: a survey reception is a
# sighting too, and absence from node_current only means MQTT cannot vouch
# for a node. Its own packets, not those it was the heard node of: the sender
# index answers in one seek, where the heard index would read every relayed
# measurement it was named for, for each measurement checked.
_ALIVE_SQL = f""" AND coalesce(
    (SELECT m.heard_at >= coalesce(n.moved_at, 0)
     FROM node_current AS n WHERE n.node_id = {_HEARD}),
    m.heard_at >= :alive_since OR EXISTS (
        SELECT 1 FROM coverage_measurement AS d
        WHERE d.sender_node_id = {_HEARD} AND d.heard_at >= :alive_since))"""

# A measurement has no channel of its own, so the map's channel filter drops
# those whose survey cannot be on the channel (other_sessions), or whose
# sender is known to be on another radio channel. A sender with no known
# channel stays when its survey fits: a survey where SigSleuth captures no
# nodes would otherwise show nothing. The + keeps SQLite on the cell index
# rather than probing every sender or session.
_CHANNEL_SQL = """ AND +m.sender_node_id NOT IN (
    SELECT node_id FROM node_current WHERE channel IS NOT NULL AND channel != :channel)
  AND +m.session_row_id NOT IN (SELECT value FROM json_each(:other_sessions))"""
_NODE_SQL = " AND m.heard_node_id = :node AND m.heard_how != 'nearest'"


# A node that turned OK to MQTT off (opt_out.py) is never named, past
# measurements included: they colour cells and read as any unknown relay's,
# by relay byte (_SHOWN, _SHOWN_HOW), and selecting the node shows none.
_HEARD_OPTED_OUT = opted_out_sql(_HEARD)
_SHOWN = f"CASE WHEN {_HEARD_OPTED_OUT} THEN NULL ELSE {_HEARD} END"
_SHOWN_HOW = f"CASE WHEN {_HEARD_OPTED_OUT} THEN 'unknown' ELSE {_HOW} END"
# What the map shows for a measurement on _MEASUREMENTS, for pages that list
# measurements beside it: its node and how, and whether it counts at all
# (_ALIVE_SQL, with :alive_since from alive_since).
SHOWN_COLUMNS = f"""{_SHOWN} AS shown_node, {_SHOWN_HOW} AS shown_how,
    (1 {_ALIVE_SQL}) AS counted"""


def _point_filters(node: int | None, channel: str | None, *, unknown: bool = False) -> str:
    """SQL conditions on _MEASUREMENTS for the map's filters and _ALIVE_SQL,
    shared by the cell list, one cell and a node's extent so they agree."""
    filters = _ALIVE_SQL
    if node is not None:
        filters += f"{_NODE_SQL} AND NOT {_HEARD_OPTED_OUT}"
    if channel is not None:
        filters += _CHANNEL_SQL
    if unknown:
        filters += f" AND {_SHOWN} IS NULL AND m.relay_byte > 0"
    return filters


def _filter_values(
    connection: sqlite3.Connection, node: int | None, channel: str | None, alive_days: int
) -> dict[str, Any]:
    """_point_filters' query values. alive_days is how long node_current
    remembers an unseen node (retention_days, 0 for ever)."""
    return {
        "node": node,
        "channel": channel,
        "other_sessions": json.dumps(other_sessions(connection, channel)),
        "alive_since": alive_since(alive_days),
    }


def alive_since(alive_days: int) -> int:
    """_ALIVE_SQL's :alive_since (epoch ms). alive_days is how long
    node_current remembers an unseen node (retention_days, 0 for ever)."""
    return now_ms() - alive_days * DAY_MS if alive_days else 0


def other_sessions(connection: sqlite3.Connection, channel: str | None) -> list[int]:
    """The survey sessions whose radio cannot be on a radio channel
    (Radio.matches); none for other channels, whose settings are unknown,
    nor for sessions that sent no settings."""
    radio = channel_radio(channel)
    if radio is None:
        return []
    return [
        int(row["id"])
        for row in connection.execute(
            "SELECT id, spreading_factor, bandwidth_khz, frequency_mhz FROM coverage_session"
        )
        if (session := session_radio(row)) is not None and not radio.matches(session)
    ]


def cell_level(zoom: int) -> int:
    """The cell level the map shows at a whole zoom."""
    return min(max(zoom + CELL_ZOOM_OFFSET, MIN_CELL_LEVEL), FINE_LEVEL)


@dataclass(frozen=True)
class CoverageCell:
    """One coverage cell at the list's level: the Web Mercator tile (x, y).
    average_margin is the SNR margin above the survey node's floor, in dB;
    None when no measurement had one. spreading_factor
    is the one all its measurements' surveys ran on, None when they mix or
    one is unknown. nodes counts the distinct heard nodes."""

    x: int
    y: int
    measurements: int
    average_margin: float | None
    average_snr: float | None
    spreading_factor: int | None
    nodes: int


@dataclass(frozen=True)
class CoverageQuietSquare:
    """A QUIET_LEVEL square where surveys heard nothing."""

    x: int
    y: int


@dataclass(frozen=True)
class CoverageCellList:
    """The cells at `level` with measurements in the area, busiest first;
    truncated is true when more matched than MAX_CELLS. quiet has the
    squares at quiet_level in the area where surveys heard nothing
    (quiet_squares)."""

    level: int
    cells: tuple[CoverageCell, ...]
    truncated: bool
    quiet_level: int
    quiet: tuple[CoverageQuietSquare, ...]


def coverage_cells(
    connection: sqlite3.Connection,
    *,
    west: float,
    south: float,
    east: float,
    north: float,
    zoom: int,
    node: int | None,
    channel: str | None = None,
    unknown: bool = False,
    alive_days: int,
) -> CoverageCellList:
    """Coverage cells in an area for the map, from the measurements still
    true (_ALIVE_SQL; alive_days as in _filter_values). With node, only
    measurements where that node was the heard node count (its radio
    footprint, which includes its own packets heard directly). With channel,
    only measurements that can be on that channel count (_CHANNEL_SQL).
    Quiet squares only from QUIET_LEVEL in, and with neither node nor
    unknown: a merged one would cover far more than was surveyed."""
    level = cell_level(zoom)
    shift = FINE_LEVEL - level
    # Widen the area to whole cells at the level, so a cell at the edge of
    # the view counts all its measurements, as its detail does.
    x0, y0 = ((value >> shift) << shift for value in fine_cell(north, west))
    x1, y1 = ((((value >> shift) + 1) << shift) - 1 for value in fine_cell(south, east))
    filters = _point_filters(node, channel, unknown=unknown)
    values = _filter_values(connection, node, channel, alive_days)
    # Consider aggregated cells if coverage_measurement grows past about 500k
    # rows: 200k synthetic points over a whole region took 270 ms, 420 ms
    # with _ALIVE_SQL and survey links (2026-10-16).
    rows = connection.execute(
        f"""
        SELECT m.cell_x >> :shift AS x, m.cell_y >> :shift AS y, count(*) AS measurements,
               avg(m.margin_db) AS average_margin, avg(m.rx_snr) AS average_snr,
               CASE WHEN count(s.spreading_factor) = count(*)
                    AND min(s.spreading_factor) = max(s.spreading_factor)
                    THEN min(s.spreading_factor) END AS spreading_factor,
               count(DISTINCT {_SHOWN})
                 + count(DISTINCT CASE WHEN {_SHOWN} IS NULL THEN m.relay_byte END) AS nodes
        FROM {_MEASUREMENTS}
        JOIN coverage_session AS s ON s.id = m.session_row_id
        WHERE m.cell_x BETWEEN :x0 AND :x1 AND m.cell_y BETWEEN :y0 AND :y1{filters}
        GROUP BY 1, 2
        ORDER BY measurements DESC, x, y
        LIMIT :limit
        """,
        {
            "shift": shift,
            "x0": x0,
            "x1": x1,
            "y0": y0,
            "y1": y1,
            "limit": MAX_CELLS + 1,
            **values,
        },
    ).fetchall()
    quiet = (
        quiet_squares(connection, west=west, south=south, east=east, north=north, values=values)
        if level >= QUIET_LEVEL and node is None and not unknown
        else ()
    )
    cells = tuple(
        CoverageCell(
            x=int(row["x"]),
            y=int(row["y"]),
            measurements=int(row["measurements"]),
            average_margin=_round(row["average_margin"]),
            average_snr=_round(row["average_snr"]),
            spreading_factor=row["spreading_factor"],
            nodes=int(row["nodes"]),
        )
        for row in rows[:MAX_CELLS]
    )
    return CoverageCellList(
        level=level,
        cells=cells,
        truncated=len(rows) > MAX_CELLS,
        quiet_level=QUIET_LEVEL,
        quiet=quiet,
    )


def quiet_squares(
    connection: sqlite3.Connection,
    *,
    west: float,
    south: float,
    east: float,
    north: float,
    values: Mapping[str, Any],
) -> tuple[CoverageQuietSquare, ...]:
    """The QUIET_LEVEL squares in an area where sessions that can be on the
    channel spent QUIET_MIN_MS between them hearing nothing, and no counted
    measurement is (values from _filter_values, without a node). Checked on
    each square's own fine cells, not the cells listed beside it, so a square
    at the edge of the area does not depend on how far that list reaches."""
    shift = FINE_LEVEL - QUIET_LEVEL
    x0, y0 = (value >> shift for value in fine_cell(north, west))
    x1, y1 = (value >> shift for value in fine_cell(south, east))
    # A list, not a range, so SQLite seeks each column of fine cells.
    fine_x = ", ".join(f"(g.x << {shift}) + {offset}" for offset in range(1 << shift))
    rows = connection.execute(
        f"""
        SELECT g.x, g.y FROM (
            SELECT q.cell_x AS x, q.cell_y AS y FROM coverage_quiet AS q
            WHERE q.cell_x BETWEEN :x0 AND :x1 AND q.cell_y BETWEEN :y0 AND :y1
              AND q.session_row_id NOT IN (SELECT value FROM json_each(:other_sessions))
            GROUP BY 1, 2
            HAVING sum(q.dwell_ms) >= :quiet_min
        ) AS g
        WHERE NOT EXISTS (
            SELECT 1 FROM {_MEASUREMENTS}
            WHERE m.cell_x IN ({fine_x})
              AND m.cell_y BETWEEN g.y << {shift} AND ((g.y + 1) << {shift}) - 1
              {_point_filters(None, values["channel"])})
        ORDER BY g.x, g.y
        LIMIT :limit
        """,
        {
            **values,
            "x0": x0,
            "x1": x1,
            "y0": y0,
            "y1": y1,
            "quiet_min": QUIET_MIN_MS,
            "limit": MAX_CELLS,
        },
    ).fetchall()
    return tuple(CoverageQuietSquare(x=int(row["x"]), y=int(row["y"])) for row in rows)


@dataclass(frozen=True)
class CoverageExtent:
    """The area holding every fine cell where a node was heard, for the maps
    to fit its coverage in view."""

    west: float
    south: float
    east: float
    north: float


def coverage_extent(
    connection: sqlite3.Connection,
    node: int,
    *,
    channel: str | None = None,
    alive_days: int,
) -> CoverageExtent | None:
    """Where survey nodes heard a node, as in coverage_cells with node and
    channel; None when none did."""
    row = connection.execute(
        f"""
        SELECT min(m.cell_x) AS x0, max(m.cell_x) AS x1, min(m.cell_y) AS y0, max(m.cell_y) AS y1
        FROM {_MEASUREMENTS} WHERE 1{_point_filters(node, channel)}
        """,
        _filter_values(connection, node, channel, alive_days),
    ).fetchone()
    if row["x0"] is None:
        return None
    north, west = tile_point(FINE_LEVEL, row["x0"], row["y0"])
    south, east = tile_point(FINE_LEVEL, row["x1"] + 1, row["y1"] + 1)
    return CoverageExtent(west=west, south=south, east=east, north=north)


MAX_VIEW_NODES = 200


@dataclass(frozen=True)
class CoverageViewNode:
    """A node heard in an area: cells counts the fine cells it was heard in,
    average_margin is as cells average it."""

    node_id: int
    long_name: str | None
    short_name: str | None
    cells: int
    measurements: int
    average_margin: float | None


@dataclass(frozen=True)
class CoverageNodeList:
    """The nodes heard in an area, in most cells first, at most
    MAX_VIEW_NODES (truncated when more were); unknown counts the
    measurements with a relay byte and no heard node shown.
    unknown_extent bounds their fine cells."""

    nodes: tuple[CoverageViewNode, ...]
    unknown: int
    unknown_extent: CoverageExtent | None
    truncated: bool


def coverage_nodes(
    connection: sqlite3.Connection,
    *,
    west: float,
    south: float,
    east: float,
    north: float,
    channel: str | None = None,
    alive_days: int,
) -> CoverageNodeList:
    """The nodes heard in the fine cells overlapping an area, from the
    measurements coverage_cells counts with channel and no node."""
    x0, y0 = fine_cell(north, west)
    x1, y1 = fine_cell(south, east)
    # The unknown group sorts first so the limit never cuts it.
    rows = connection.execute(
        f"""
        SELECT {_SHOWN} AS shown, count(DISTINCT (m.cell_x << {FINE_LEVEL}) | m.cell_y) AS cells,
               count(*) AS measurements, avg(m.margin_db) AS average_margin,
               min(m.cell_x) AS x0, max(m.cell_x) AS x1,
               min(m.cell_y) AS y0, max(m.cell_y) AS y1
        FROM {_MEASUREMENTS}
        WHERE m.cell_x BETWEEN :x0 AND :x1 AND m.cell_y BETWEEN :y0 AND :y1
          AND ({_SHOWN} IS NOT NULL OR m.relay_byte > 0)
          {_point_filters(None, channel)}
        GROUP BY 1
        ORDER BY shown IS NOT NULL, cells DESC, measurements DESC, shown
        LIMIT :limit
        """,
        {
            "x0": x0,
            "x1": x1,
            "y0": y0,
            "y1": y1,
            "limit": MAX_VIEW_NODES + 2,
            **_filter_values(connection, None, channel, alive_days),
        },
    ).fetchall()
    unknown = int(rows[0]["measurements"]) if rows and rows[0]["shown"] is None else 0
    unknown_extent = None
    if unknown:
        row = rows[0]
        north, west = tile_point(FINE_LEVEL, row["x0"], row["y0"])
        south, east = tile_point(FINE_LEVEL, row["x1"] + 1, row["y1"] + 1)
        unknown_extent = CoverageExtent(west=west, south=south, east=east, north=north)
    heard = [row for row in rows if row["shown"] is not None]
    names = nodes_by_id(connection, {int(row["shown"]) for row in heard[:MAX_VIEW_NODES]})
    nodes = []
    for row in heard[:MAX_VIEW_NODES]:
        summary = names.get(int(row["shown"]))
        nodes.append(
            CoverageViewNode(
                node_id=int(row["shown"]),
                long_name=None if summary is None else summary.long_name,
                short_name=None if summary is None else summary.short_name,
                cells=int(row["cells"]),
                measurements=int(row["measurements"]),
                average_margin=_round(row["average_margin"]),
            )
        )
    return CoverageNodeList(
        nodes=tuple(nodes),
        unknown=unknown,
        unknown_extent=unknown_extent,
        truncated=len(heard) > MAX_VIEW_NODES,
    )


@dataclass(frozen=True)
class CoverageHeardNode:
    """A node heard in a cell. how is the most certain way it was identified
    there. The map draws lines to it from its own nodes' positions, which
    include estimates. average_snr is the survey nodes' SNR as radios show
    it; a node transmits on one network, so it mixes no radio settings.
    average_margin is the SNR above the survey node's floor, as cells average
    it. channel is the node's latest channel, None when unknown."""

    node_id: int
    long_name: str | None
    short_name: str | None
    how: HeardHow
    measurements: int
    average_snr: float | None
    average_margin: float | None
    channel: str | None


@dataclass(frozen=True)
class CoverageUnknownRelay:
    """Measurements in a cell whose heard node is unknown, by relay byte
    (None when the packet carried none), with the nodes that may have relayed
    them (relay_candidates; for the CELL_CANDIDATE_RELAYS commonest)."""

    relay_byte: int | None
    measurements: int
    candidates: tuple[CoverageCandidate, ...]


@dataclass(frozen=True)
class CoverageCellNetwork:
    """A cell's measurements from survey sessions with one set of radio
    settings (None where a session did not say). SNR is only comparable
    within the same spreading factor, so a cell's SNR is totalled per
    network; the map's colours use margins, which compare across them.
    average_margin is the network's average SNR above the survey node's
    floor."""

    spreading_factor: int | None
    bandwidth_khz: float | None
    frequency_mhz: float | None
    measurements: int
    average_snr: float | None
    average_margin: float | None


@dataclass(frozen=True)
class CoverageCellDetail:
    """One cell: its centre and approximate width (size_m), its totals, the
    nodes heard there (at most CELL_MAX_NODES, most measurements first) and
    the unknown relays. networks totals the SNR per radio settings, most
    measurements first. first_heard_on and last_heard_on are UTC dates; no
    page shows the time of day."""

    level: int
    x: int
    y: int
    latitude: float
    longitude: float
    size_m: float
    measurements: int
    networks: tuple[CoverageCellNetwork, ...]
    first_heard_on: date | None
    last_heard_on: date | None
    heard_nodes: tuple[CoverageHeardNode, ...]
    unknown_relays: tuple[CoverageUnknownRelay, ...]


def coverage_cell(
    connection: sqlite3.Connection,
    level: int,
    x: int,
    y: int,
    *,
    node: int | None = None,
    channel: str | None = None,
    unknown: bool = False,
    alive_days: int,
) -> CoverageCellDetail:
    """One cell's totals, heard nodes and unknown relays, from the
    measurements still true and filtered by node and channel as in
    coverage_cells."""
    shift = FINE_LEVEL - level
    where = """
        m.cell_x BETWEEN :x0 AND :x1 AND m.cell_y BETWEEN :y0 AND :y1
    """ + _point_filters(node, channel, unknown=unknown)
    values = {
        "x0": x << shift,
        "x1": ((x + 1) << shift) - 1,
        "y0": y << shift,
        "y1": ((y + 1) << shift) - 1,
        **_filter_values(connection, node, channel, alive_days),
    }
    totals = connection.execute(
        f"""
        SELECT count(*) AS measurements, min(m.heard_at) AS first_heard_at,
               max(m.heard_at) AS last_heard_at
        FROM {_MEASUREMENTS} WHERE {where}
        """,
        values,
    ).fetchone()
    networks = connection.execute(
        f"""
        SELECT s.spreading_factor, s.bandwidth_khz, s.frequency_mhz, count(*) AS measurements,
               avg(m.rx_snr) AS average_snr, avg(m.margin_db) AS average_margin
        FROM {_MEASUREMENTS}
        JOIN coverage_session AS s ON s.id = m.session_row_id
        WHERE {where}
        GROUP BY 1, 2, 3 ORDER BY measurements DESC
        """,
        values,
    ).fetchall()
    how_rank = " ".join(f"WHEN '{how}' THEN {rank}" for rank, how in enumerate(_HOW_ORDER))
    heard_rows = connection.execute(
        f"""
        SELECT {_HEARD} AS heard_node_id, count(*) AS measurements,
               avg(m.rx_snr) AS average_snr, avg(m.margin_db) AS average_margin,
               min(CASE {_HOW} {how_rank} END) AS how_rank,
               (SELECT channel FROM node_current WHERE node_id = {_HEARD}) AS channel
        FROM {_MEASUREMENTS}
        WHERE {where} AND {_HEARD} IS NOT NULL AND NOT {_HEARD_OPTED_OUT}
        GROUP BY 1
        ORDER BY measurements DESC, 1
        LIMIT {CELL_MAX_NODES}
        """,
        values,
    ).fetchall()
    unknown_rows = connection.execute(
        f"""
        SELECT nullif(m.relay_byte, 0) AS relay_byte, count(*) AS measurements,
               max(m.heard_at) AS last_heard_at
        FROM {_MEASUREMENTS}
        WHERE {where} AND {_SHOWN} IS NULL
        -- Rows saved before upload stored a 0 byte as missing may hold 0.
        GROUP BY 1 ORDER BY measurements DESC, 1
        """,
        values,
    ).fetchall()
    names = nodes_by_id(connection, {int(row["heard_node_id"]) for row in heard_rows})
    latitude, longitude = tile_centre(level, x, y)
    relayed = [row for row in unknown_rows[:CELL_CANDIDATE_RELAYS] if row["relay_byte"]]
    radios = {radio for row in networks if (radio := session_radio(row)) is not None}
    candidates = dict(
        zip(
            (int(row["relay_byte"]) for row in relayed),
            relay_candidates(
                connection,
                [(int(row["relay_byte"]), int(row["last_heard_at"])) for row in relayed],
                (latitude, longitude),
                radios,
            ),
            strict=True,
        )
    )
    return CoverageCellDetail(
        level=level,
        x=x,
        y=y,
        latitude=round(latitude, 6),
        longitude=round(longitude, 6),
        size_m=round(EARTH_CIRCUMFERENCE_M * math.cos(math.radians(latitude)) / (1 << level)),
        measurements=int(totals["measurements"]),
        networks=tuple(
            CoverageCellNetwork(
                spreading_factor=row["spreading_factor"],
                bandwidth_khz=row["bandwidth_khz"],
                frequency_mhz=row["frequency_mhz"],
                measurements=int(row["measurements"]),
                average_snr=_round(row["average_snr"]),
                average_margin=_round(row["average_margin"]),
            )
            for row in networks
        ),
        first_heard_on=_utc_date(totals["first_heard_at"]),
        last_heard_on=_utc_date(totals["last_heard_at"]),
        heard_nodes=tuple(
            _heard_node(row, names.get(int(row["heard_node_id"]))) for row in heard_rows
        ),
        unknown_relays=tuple(
            CoverageUnknownRelay(
                row["relay_byte"],
                int(row["measurements"]),
                candidates.get(row["relay_byte"], ()),
            )
            for row in unknown_rows
        ),
    )


def relay_candidates(
    connection: sqlite3.Connection,
    copies: Sequence[tuple[int, int]],
    place: tuple[float, float],
    radios: set[Radio],
) -> list[tuple[CoverageCandidate, ...]]:
    """Up to CELL_CANDIDATES placed relays for each (byte, heard_at) at place,
    evidence first and then likeliest within each group, with any survey's
    direct receptions there (survey_heard). Nodes that turned OK to MQTT
    off are never suggested."""
    if not copies:
        return []
    evidence = relays.relay_evidence(
        connection,
        {byte for byte, _ in copies},
        set(),
        [at for _, at in copies],
        radios=radios,
        places=[place],
    )
    hidden = opted_out(connection)
    # Sender and receiver 0: no known node is either.
    networks: list[Radio | None] = [*radios] or [None]
    here: list[dict[str, Any]] = [
        {
            "heard_at": at,
            "latitude": place[0],
            "longitude": place[1],
            "sender_node_id": 0,
            "receiver_node_id": 0,
            "relay_byte": relay_byte,
            "rx_rssi": None,
            "rx_snr": None,
            "spreading_factor": None if radio is None else radio.spreading_factor,
            "bandwidth_khz": None if radio is None else radio.bandwidth_khz,
            "frequency_mhz": None if radio is None else radio.frequency_mhz,
        }
        for relay_byte, at in copies
        for radio in networks
    ]
    direct = survey_receptions(connection, here)
    heard: dict[tuple[int, int], tuple[set[int], set[int]]] = defaultdict(lambda: (set(), set()))
    for row in here:
        nodes, active = heard[int(row["relay_byte"]), int(row["heard_at"])]
        found_heard, found_active = survey_heard(direct, row)
        nodes |= found_heard
        active |= found_active
    found = []
    for relay_byte, at in copies:
        nodes, active = heard[relay_byte, at]
        scores = score_relays(
            evidence,
            Relayed(
                0,
                0,
                at,
                place,
                next(iter(radios)) if len(radios) == 1 else None,
                None,
                None,
                relay_byte,
                [],
            ),
            {},
            survey_heard=nodes,
            survey_active=active,
        )
        near = []
        for node in scores.hints():
            summary = evidence.placed.get(node)
            km = None if summary is None else node_km(summary, place)
            if node in hidden or summary is None or km is None:
                continue
            # The score saw one radio at most; a cell may have several.
            if cannot_relay(evidence.radios.get(node), radios):
                continue
            near.append(
                CoverageCandidate(
                    node, summary.long_name, summary.short_name, round(km, 1), summary.estimated
                )
            )
            if len(near) == CELL_CANDIDATES:
                break
        found.append(tuple(near))
    return found


@dataclass(frozen=True)
class CoverageRelayNode:
    """A node that could relay a survey's packets, where the map draws it,
    and its reach (positions.own_reach) when longer than FAR_KM, within
    which any node could relay it."""

    node_id: int
    long_name: str | None
    short_name: str | None
    latitude: float
    longitude: float
    estimated: bool
    reach_km: float | None


@dataclass(frozen=True)
class CoverageRelayNodeList:
    nodes: list[CoverageRelayNode]
    truncated: bool


def relay_nodes(
    connection: sqlite3.Connection,
    *,
    spreading_factor: int | None,
    bandwidth_khz: float | None = None,
    frequency_mhz: float | None = None,
    limit: int = MAX_RELAY_NODES,
) -> CoverageRelayNodeList:
    """The placed nodes that could relay a packet on these radio settings
    (_could_relay), most recently seen first, for the survey app's relay
    guesses while offline. Nodes that turned OK to MQTT off are left out,
    as they are never named."""
    hidden = opted_out(connection)
    seen = [
        int(row[0])
        for row in connection.execute(
            "SELECT node_id FROM node_current ORDER BY last_seen_at DESC, node_id"
        )
        if int(row[0]) not in hidden
    ]
    placed, radios = nodes_by_id(connection, set(seen)), node_radios(connection, set(seen))
    heard_on = (
        set()
        if spreading_factor is None
        else {Radio(spreading_factor, bandwidth_khz, exact=True, frequency_mhz=frequency_mhz)}
    )
    able = [node for node in seen if _could_relay(placed.get(node), radios.get(node), heard_on)]
    shown = able[:limit]
    reach = own_reach(connection, shown, from_km=FAR_KM)
    nodes = []
    for node in shown:
        place = placed[node]
        assert place.latitude is not None and place.longitude is not None
        nodes.append(
            CoverageRelayNode(
                node_id=node,
                long_name=place.long_name,
                short_name=place.short_name,
                latitude=place.latitude,
                longitude=place.longitude,
                estimated=place.estimated,
                reach_km=round(reach[node], 1) if node in reach else None,
            )
        )
    return CoverageRelayNodeList(nodes=nodes, truncated=len(able) > limit)


def _could_relay(place: NodeSummary | None, radio: NodeRadio | None, heard_on: set[Radio]) -> bool:
    """Whether the survey app may guess a node as a relay: it is placed,
    rebroadcasts (not CLIENT_MUTE), its channel is on none of the other
    radio settings, and it is not one that cannot_relay."""
    if place is None or place.latitude is None or place.longitude is None:
        return False
    if place.role == "CLIENT_MUTE" or cannot_relay(radio, heard_on):
        return False
    channel = None if radio is None else radio.channel
    return not heard_on or channel is None or any(map(channel.matches, heard_on))


def tile_centre(level: int, x: int, y: int) -> tuple[float, float]:
    """The latitude and longitude of a Web Mercator tile's centre."""
    return tile_point(level, x + 0.5, y + 0.5)


def tile_point(level: int, x: float, y: float) -> tuple[float, float]:
    """The latitude and longitude of a point in Web Mercator tile units:
    (x, y) is a tile's north-west corner."""
    scale = 1 << level
    longitude = x / scale * 360 - 180
    latitude = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / scale))))
    return latitude, longitude


def _heard_node(row: sqlite3.Row, summary: NodeSummary | None) -> CoverageHeardNode:
    node_id = int(row["heard_node_id"])
    return CoverageHeardNode(
        node_id=node_id,
        long_name=None if summary is None else summary.long_name,
        short_name=None if summary is None else summary.short_name,
        how=_HOW_ORDER[int(row["how_rank"])],
        measurements=int(row["measurements"]),
        average_snr=_round(row["average_snr"]),
        average_margin=_round(row["average_margin"]),
        channel=row["channel"],
    )


def shown_packet(
    connection: sqlite3.Connection, row: Mapping[str, Any] | sqlite3.Row
) -> int | None:
    """The packet MQTT saved with a measurement's sender and packet ID, when
    pages show it (opt_out.SHOWN_PACKET)."""
    packet = None
    if row["packet_id"] is not None:
        packet = connection.execute(
            f"""
            SELECT id FROM packet INDEXED BY packet_identity_time
            WHERE sender_node_id = :sender AND packet_id = :packet
              AND last_received_at >= :heard_at - :window
              AND first_received_at <= :heard_at + :window AND {SHOWN_PACKET}
            ORDER BY id LIMIT 1
            """,
            {
                "sender": row["sender_node_id"],
                "packet": row["packet_id"],
                "heard_at": row["heard_at"],
                "window": MQTT_MATCH_MS,
            },
        ).fetchone()
    return None if packet is None else int(packet[0])


def _utc_date(value: int | None) -> date | None:
    return None if value is None else from_epoch_ms(value).date()


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 1)
