import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from meshtastic.protobuf import mesh_pb2, portnums_pb2  # type: ignore[import-untyped]

from derived_rows import insert_row, link_hour
from sigsleuth import coverage, maintenance
from sigsleuth.api import create_app
from sigsleuth.config import Settings
from sigsleuth.coverage import fine_cell, network_sessions
from sigsleuth.db import migrate_database, now_ms, open_current_database, recreate_derived
from sigsleuth.derive import HOUR_MS, rederive
from sigsleuth.relays import NEAR_MS, near_links
from sigsleuth.retention import apply_retention

SESSION = {
    "id": "8bebbf05-be4e-47e4-abcb-b845af2aeb90",
    "receiver_node_id": 47203607,
    "receiver_name": "Survey node",
    "modem_preset": None,
    "spreading_factor": 7,
    "bandwidth_khz": 62.5,
    "frequency_mhz": 869.618,
    "app_version": "2.8.3-survey.1",
}


def measurement(seq: int, **fields: Any) -> dict[str, Any]:
    return {
        "seq": seq,
        "heard_at_ms": now_ms() - 60_000,
        "latitude": 41.91974,
        "longitude": 1.569995,
        "accuracy_m": 14.4,
        "fix_age_ms": 701,
        "sender_node_id": 1477053352,
        "recipient_node_id": 4294967295,
        "packet_id": 3728696588,
        "rx_snr": 12.75,
        "rx_rssi": -82,
        "hop_start": 4,
        "hop_limit": 2,
        "relay_byte": 26,
        **fields,
    }


@pytest.fixture
def path(tmp_path: Path) -> Path:
    database = tmp_path / "history.db"
    migrate_database(database)
    return database


@pytest.fixture
def client(path: Path) -> Iterator[TestClient]:
    app = create_app(Settings(path, upload_password="survey"))
    with TestClient(app, headers={"Authorization": "Basic cGhvbmU6c3VydmV5"}) as client:
        yield client


@pytest.fixture
def connection(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(open_current_database(path)) as connection:
        yield connection


def upload(
    client: TestClient, *measurements: dict[str, Any], session: dict[str, Any] = SESSION
) -> dict[str, Any]:
    response = client.post(
        "/api/v1/coverage/uploads", json={"session": session, "measurements": list(measurements)}
    )
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    return result


def test_an_upload_saves_its_measurements_once(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    # Measurement 2 comes from an app that sends no consent fields.
    batch = [
        measurement(1, ok_to_mqtt=False, default_key=True),
        measurement(2, rx_snr=0.0, rx_rssi=None),
    ]
    first = {"new_cell": True, "new_byte": True, "new_direct": False}
    no_link = {
        "link_km": None,
        "link_offset_ms": None,
        "link_mine": None,
        "link_rssi": None,
        "near_node_id": None,
        "near_km": None,
    }
    assert upload(client, *batch) == {
        "saved": 2,
        "already_saved": 0,
        "skipped": {},
        "last_seq": 2,
        "heard": [
            {"seq": seq, "node_id": None, "how": "unknown", "candidates": [], **no_link, **first}
            for seq in (1, 2)
        ],
        "nodes": [],
        "quiet_saved": None,
    }
    # A retry of the same batch, and the next batch overlapping it, save nothing twice.
    assert upload(client, *batch)["already_saved"] == 2
    assert (
        upload(client, batch[1], measurement(3, ok_to_mqtt=True, default_key=False))["saved"] == 1
    )

    rows = connection.execute(
        "SELECT seq, rx_snr, rx_rssi, ok_to_mqtt, default_key"
        " FROM coverage_measurement ORDER BY seq"
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        (1, 12.75, -82, 0, 1),
        (2, 0.0, None, None, None),
        (3, 12.75, -82, 1, 0),
    ]
    session = connection.execute("SELECT * FROM coverage_session").fetchone()
    assert (session["uuid"], session["spreading_factor"], session["frequency_mhz"]) == (
        SESSION["id"],
        7,
        869.618,
    )


def test_the_reply_says_what_each_measurement_adds_to_the_map(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    sender = 1477053352
    direct = {"hop_start": 3, "hop_limit": 3, "relay_byte": sender & 0xFF}
    other = {**SESSION, "id": "second-survey"}

    def news(*measurements: dict[str, Any], session: dict[str, Any] = SESSION) -> list[str]:
        reply = upload(client, *measurements, session=session)
        return [
            "".join(
                letter
                for letter, key in (("c", "new_cell"), ("b", "new_byte"), ("d", "new_direct"))
                if heard[key]
            )
            for heard in reply["heard"]
        ]

    # c: a new cell, b: a new relay byte in it, d: a sender newly heard directly in it.
    assert news(measurement(1), measurement(2, **direct)) == ["cb", "cbd"]
    # The session's own measurements never count, resent or in a later batch.
    assert news(measurement(2, **direct), measurement(3)) == ["cbd", "cb"]
    assert news(
        measurement(1),
        measurement(2, relay_byte=27),
        measurement(3, **direct),
        measurement(4, latitude=41.93),
        session=other,
    ) == ["", "b", "", "cb"]
    # ShortFast shares SF7 with the surveys' 62.5 kHz settings but is another
    # network, and so is NarrowFast on its own frequency.
    short_fast = {**SESSION, "id": "short-fast", "bandwidth_khz": 250.0}
    assert news(measurement(1), session=short_fast) == ["cb"]
    narrow_fast = {**SESSION, "id": "narrow-fast", "frequency_mhz": 869.431}
    assert news(measurement(1), session=narrow_fast) == ["cb"]

    # A node that opted out is never shown as heard directly, though its byte counts.
    hidden = {**direct, "sender_node_id": 0x0300_0042, "relay_byte": 0x42, "ok_to_mqtt": False}
    third = {**SESSION, "id": "third-survey"}
    assert news(measurement(1, latitude=41.95, **hidden), session=third) == ["cb"]

    # Measurements the map no longer counts, from before their node moved, add
    # nothing and block nothing: its byte and its direct reception are new
    # again, not the cell.
    node(connection, sender)
    connection.execute(
        "UPDATE node_current SET moved_at = ? WHERE node_id = ?", (now_ms() - 1_000, sender)
    )
    connection.commit()
    fourth = {**SESSION, "id": "fourth-survey"}
    after = {**direct, "heard_at_ms": now_ms()}
    assert news(measurement(1, **direct), measurement(2, **after), session=fourth) == ["", "bd"]


def test_sessions_share_a_network_on_matching_settings_or_none(
    connection: sqlite3.Connection,
) -> None:
    sessions = {
        "sf-narrow": (7, 62.5, 869.618),
        "sf-narrow-exact": (7, 62.5, 869.6187),
        "no-frequency": (7, 62.5, None),
        "narrow-fast": (7, 62.5, 869.4312),
        "none": (None, None, None),
        "none-too": (None, None, None),
    }
    ids: dict[str, int] = {}
    for uuid, (sf, bw, mhz) in sessions.items():
        ids[uuid] = (
            connection.execute(
                "INSERT INTO coverage_session (uuid, receiver_node_id, spreading_factor,"
                " bandwidth_khz, frequency_mhz, first_uploaded_at, last_uploaded_at)"
                " VALUES (?, 1, ?, ?, ?, 0, 0)",
                (uuid, sf, bw, mhz),
            ).lastrowid
            or 0
        )
    names = {row_id: uuid for uuid, row_id in ids.items()}

    def network(uuid: str) -> set[str]:
        return {names[row_id] for row_id in network_sessions(connection, ids[uuid])}

    # Frequencies within half a bandwidth are one slot; an unknown one fits any.
    assert network("sf-narrow") == {"sf-narrow", "sf-narrow-exact", "no-frequency"}
    assert network("no-frequency") == set(sessions) - {"none", "none-too"}
    # Sessions that sent no settings share only with each other.
    assert network("none") == {"none", "none-too"}


def test_unusable_measurements_are_skipped_and_counted(client: TestClient) -> None:
    result = upload(
        client,
        measurement(1),
        measurement(2, latitude=None, longitude=None),
        measurement(3, accuracy_m=250.0),
        measurement(4, fix_age_ms=30_000),
        measurement(5, heard_at_ms=now_ms() - 100 * 24 * 3_600_000),
        measurement(6, heard_at_ms=now_ms() + 2 * 3_600_000),
    )
    assert result == {
        "saved": 1,
        "already_saved": 0,
        "skipped": {
            "no_position": 1,
            "inaccurate": 1,
            "old_fix": 1,
            "too_old": 1,
            "in_future": 1,
        },
        "last_seq": 6,
        "heard": [
            {
                "seq": 1,
                "node_id": None,
                "how": "unknown",
                "candidates": [],
                "link_km": None,
                "link_offset_ms": None,
                "link_mine": None,
                "link_rssi": None,
                "near_node_id": None,
                "near_km": None,
                "new_cell": True,
                "new_byte": True,
                "new_direct": False,
            }
        ],
        "nodes": [],
        "quiet_saved": None,
    }


def test_a_reception_heard_beside_the_node_heard_is_skipped(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    result = upload(
        client,
        *(measurement(seq, rx_rssi=rssi) for seq, rssi in enumerate((-59, -60, -61, 0, None))),
    )
    assert (result["saved"], result["skipped"]) == (3, {"too_close": 2})
    saved = connection.execute("SELECT seq, rx_rssi FROM coverage_measurement ORDER BY seq")
    assert [tuple(row) for row in saved] == [(2, -61), (3, None), (4, None)]


def test_measurements_are_saved_at_their_cells_centre(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    upload(client, measurement(1))
    latitude, longitude, cell_x, cell_y = connection.execute(
        "SELECT latitude, longitude, cell_x, cell_y FROM coverage_measurement"
    ).fetchone()
    assert (cell_x, cell_y) == fine_cell(41.91974, 1.569995)
    assert (latitude, longitude) == coverage.tile_centre(coverage.FINE_LEVEL, cell_x, cell_y)
    assert fine_cell(latitude, longitude) == (cell_x, cell_y)


def test_a_late_upload_is_kept_as_long_as_coverage_is(client: TestClient) -> None:
    # Packets are kept 14 days and coverage 90: a phone offline for a month
    # still uploads its survey.
    result = upload(client, measurement(1, heard_at_ms=now_ms() - 30 * 24 * 3_600_000))
    assert (result["saved"], result["skipped"]) == (1, {})


def test_uploads_wait_while_derived_tables_are_rebuilt(
    path: Path, connection: sqlite3.Connection
) -> None:
    connection.execute("UPDATE derived_state SET rebuilt = 0")
    # Not entered, so the app starts no rebuild of its own.
    client = TestClient(
        create_app(Settings(path, upload_password="survey")),
        headers={"Authorization": "Basic cGhvbmU6c3VydmV5"},
    )
    response = client.post(
        "/api/v1/coverage/uploads", json={"session": SESSION, "measurements": [measurement(1)]}
    )
    assert response.status_code == 503
    assert connection.execute("SELECT count(*) FROM coverage_measurement").fetchone()[0] == 0

    connection.execute("UPDATE derived_state SET rebuilt = 1")
    assert upload(client, measurement(1))["saved"] == 1


def test_a_zero_hop_start_is_unknown_unless_sent_with_no_hops(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    sender = measurement(1)["sender_node_id"]
    upload(
        client,
        measurement(1, hop_start=0, hop_limit=3),
        measurement(2, hop_start=0, hop_limit=0, relay_byte=sender & 0xFF),
    )
    rows = connection.execute(
        "SELECT hop_start, hop_limit, heard_how FROM coverage_measurement ORDER BY seq"
    ).fetchall()
    assert [tuple(row) for row in rows] == [(None, None, "unknown"), (0, 0, "direct")]


def test_retention_removes_old_measurements_and_empty_sessions(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    now = datetime.now(UTC)
    old = now - timedelta(days=13)
    upload(client, measurement(1, heard_at_ms=int(old.timestamp() * 1000)), measurement(2))
    other = {**SESSION, "id": "old-session"}
    client.post(
        "/api/v1/coverage/uploads",
        json={
            "session": other,
            "measurements": [measurement(1, heard_at_ms=int(old.timestamp() * 1000))],
        },
    )

    result = apply_retention(connection, retention_days=7, now=now)

    assert result.measurements == 2
    assert [row[0] for row in connection.execute("SELECT seq FROM coverage_measurement")] == [2]
    assert [row[0] for row in connection.execute("SELECT uuid FROM coverage_session")] == [
        SESSION["id"]
    ]


def quiet_upload(
    client: TestClient,
    *squares: tuple[int, int, int],
    session: dict[str, Any] = SESSION,
    ended_at_ms: int | None = None,
) -> dict[str, Any]:
    """An ended session's quiet squares, as (x, y, dwell_ms)."""
    quiet = {
        "ended_at_ms": now_ms() - 60_000 if ended_at_ms is None else ended_at_ms,
        "squares": [{"x": x, "y": y, "dwell_ms": dwell} for x, y, dwell in squares],
    }
    response = client.post(
        "/api/v1/coverage/uploads", json={"session": session, "measurements": [], "quiet": quiet}
    )
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    return result


def test_an_ended_session_saves_its_quiet_squares_once(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    result = quiet_upload(client, (100, 200, 45_000), (101, 200, 600_000))
    assert (result["saved"], result["last_seq"], result["quiet_saved"]) == (0, None, 2)
    assert quiet_upload(client, (100, 200, 45_000))["quiet_saved"] == 0

    rows = connection.execute(
        "SELECT cell_x, cell_y, dwell_ms FROM coverage_quiet ORDER BY cell_x"
    ).fetchall()
    assert [tuple(row) for row in rows] == [(100, 200, 45_000), (101, 200, 60_000)]
    # Squares alone keep their session, whose radio the channel filter reads.
    assert [row[0] for row in connection.execute("SELECT uuid FROM coverage_session")] == [
        SESSION["id"]
    ]
    assert upload(client, measurement(1))["quiet_saved"] is None


def test_quiet_squares_of_a_session_ended_long_ago_or_ahead_are_not_saved(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    long_ago = now_ms() - int(timedelta(days=100).total_seconds() * 1000)
    ahead = now_ms() + int(timedelta(hours=2).total_seconds() * 1000)
    for ended_at_ms in (long_ago, ahead):
        result = quiet_upload(client, (1, 1, 30_000), ended_at_ms=ended_at_ms)
        assert result["quiet_saved"] == 0
    assert connection.execute("SELECT count(*) FROM coverage_session").fetchone()[0] == 0


def test_retention_keeps_a_session_while_its_quiet_squares_are_kept(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    now = datetime.now(UTC)
    ended = int((now - timedelta(days=13)).timestamp() * 1000)
    quiet_upload(client, (1, 1, 30_000), session={**SESSION, "id": "old"}, ended_at_ms=ended)
    quiet_upload(client, (2, 2, 30_000))

    apply_retention(connection, retention_days=7, now=now)

    assert [row[0] for row in connection.execute("SELECT cell_x FROM coverage_quiet")] == [2]
    assert [row[0] for row in connection.execute("SELECT uuid FROM coverage_session")] == [
        SESSION["id"]
    ]


SURVEY_NODE = SESSION["receiver_node_id"]
SENDER = 0x0A0A0A01
GATEWAY = 0x0B0B0B02
# Three known nodes end in the relay byte 0x1A.
NEAR, LINKED_TO_SENDER, LINKED_TO_GATEWAY = 0x01_00_00_1A, 0x02_00_00_1A, 0x03_00_00_1A
PHONE = (41.92, 1.57)


def node(connection: sqlite3.Connection, node_id: int, latitude: float | None = None) -> None:
    connection.execute(
        """
        INSERT INTO node_current (node_id, last_seen_at, position_observed_at,
            position_packet_row_id, latitude, longitude)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            node_id,
            now_ms(),
            None if latitude is None else now_ms(),
            None if latitude is None else 1,
            latitude,
            None if latitude is None else PHONE[1],
        ),
    )


def on_channel(connection: sqlite3.Connection, *nodes: int) -> None:
    """Nodes whose packets were heard on the survey's radio channel, as a
    relay's usually are."""
    connection.executemany(
        "UPDATE node_current SET channel = 'SFNarrow', channel_observed_at = ? WHERE node_id = ?",
        [(now_ms(), node) for node in nodes],
    )


def link(
    connection: sqlite3.Connection,
    a: int,
    b: int,
    *,
    km: float | None = None,
    kind: str = "direct",
    observations: int = 3,
) -> None:
    """A link heard when measurements are by default: a transmitted, b heard
    it. Its hour then never starts after the measurement, as now's would in
    the first minute of an hour."""
    heard = now_ms() - 60_000
    link_hour(connection, a, b, heard, link_kind=kind, observations=observations, km=km)


def mqtt_report(
    connection: sqlite3.Connection,
    gateway: int,
    *,
    hop_limit: int,
    relay_byte: int,
    rx_snr: float | None = 5.0,
) -> None:
    """GATEWAY's report of packet 77 from SENDER, saved by MQTT capture."""
    heard = now_ms() - 60_000
    packet = connection.execute(
        "SELECT id FROM packet WHERE sender_node_id = ? AND packet_id = 77", (SENDER,)
    ).fetchone()
    if packet is None:
        packet_row_id = connection.execute(
            """
            INSERT INTO packet (channel, sender_node_id, recipient_node_id, packet_id,
                has_decoded_report, has_encrypted_report, first_received_at,
                last_received_at, reception_count)
            VALUES ('SFNarrow', ?, 4294967295, 77, 1, 0, ?, ?, 1)
            """,
            (SENDER, heard, heard),
        ).lastrowid
    else:
        packet_row_id = packet[0]
    connection.execute(
        """
        INSERT INTO reception (packet_row_id, gateway_node_id, received_at, rx_snr,
            hop_start, hop_limit, relay_byte)
        VALUES (?, ?, ?, ?, 4, ?, ?)
        """,
        (packet_row_id, gateway, heard, rx_snr, hop_limit, relay_byte),
    )


@pytest.fixture
def known_nodes(connection: sqlite3.Connection) -> None:
    place_known_nodes(connection)


def place_known_nodes(connection: sqlite3.Connection) -> None:
    # About as far from the phone, so distance alone names none of them.
    node(connection, NEAR, PHONE[0] + 0.098)
    node(connection, LINKED_TO_SENDER, PHONE[0] + 0.1)
    node(connection, LINKED_TO_GATEWAY, PHONE[0] + 0.102)
    on_channel(connection, NEAR, LINKED_TO_SENDER, LINKED_TO_GATEWAY)
    node(connection, GATEWAY, PHONE[0] + 0.5)
    link_known_nodes(connection)


def link_known_nodes(connection: sqlite3.Connection) -> None:
    link(connection, LINKED_TO_SENDER, SENDER, observations=10)
    link(connection, LINKED_TO_GATEWAY, GATEWAY, observations=10)


def heard(client: TestClient, connection: sqlite3.Connection, **fields: Any) -> tuple[Any, ...]:
    """Upload one measurement of packet 77 from SENDER, three hops used, and
    return (heard_node_id, heard_how, candidates, margin_db) as saved."""
    values = {"sender_node_id": SENDER, "packet_id": 77, "latitude": PHONE[0], **fields}
    values.setdefault("hop_start", 4)
    values.setdefault("hop_limit", 1)
    values.setdefault("relay_byte", 0x1A)
    seq = connection.execute("SELECT count(*) + 1 FROM coverage_measurement").fetchone()[0]
    # One session each, as a session keeps few measurements in one place.
    upload(client, measurement(seq, **values), session={**SESSION, "id": f"probe {seq}"})
    row = connection.execute(
        "SELECT heard_node_id, heard_how, candidates, margin_db FROM coverage_measurement"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return tuple(row)


def suggested(client: TestClient, connection: sqlite3.Connection, **fields: Any) -> list[int]:
    """Upload one measurement as heard() does, named by none, and return the
    relay hints in its reply."""
    values = {"sender_node_id": SENDER, "packet_id": 77, "latitude": PHONE[0], **fields}
    values.setdefault("hop_start", 4)
    values.setdefault("hop_limit", 1)
    values.setdefault("relay_byte", 0x1A)
    seq = connection.execute("SELECT count(*) + 1 FROM coverage_measurement").fetchone()[0]
    reply = upload(client, measurement(seq, **values), session={**SESSION, "id": f"probe {seq}"})
    assert reply["heard"][0]["node_id"] is None
    return [candidate["node_id"] for candidate in reply["heard"][0]["candidates"]]


@pytest.mark.usefixtures("known_nodes")
def test_a_sender_heard_directly_is_the_heard_node(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    # SF7's floor is -7.5 dB, so 12.75 dB of SNR is a 20.25 dB margin.
    assert heard(client, connection, hop_start=3, hop_limit=3, relay_byte=SENDER & 0xFF) == (
        SENDER,
        "direct",
        1,
        20.25,
    )


def test_a_nearby_gateway_that_rebroadcast_the_packet_is_named_by_its_report(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    rebroadcaster, far = 0x04_00_00_1A, 0x05_00_00_1A
    node(connection, rebroadcaster, PHONE[0] + 0.05)
    node(connection, far, PHONE[0] + 0.3)
    on_channel(connection, rebroadcaster, far)
    # Both heard the packet with two hops left, then relayed it. far's report
    # does not outweigh its 33 km; the one 6 km away is named, by its report
    # once it sends one.
    mqtt_report(connection, far, hop_limit=2, relay_byte=0x33)
    assert heard(client, connection)[:3] == (rebroadcaster, "only_candidate", 2)
    mqtt_report(connection, rebroadcaster, hop_limit=2, relay_byte=0x33)
    assert heard(client, connection)[:3] == (rebroadcaster, "reported", 2)


@pytest.mark.usefixtures("known_nodes")
def test_relay_guesses_need_radio_evidence(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    # Three about as near name none; far from the phone, all stay candidates
    # but none is named.
    assert heard(client, connection)[:3] == (None, "unknown", 3)
    assert heard(client, connection, latitude=PHONE[0] + 5)[:3] == (None, "unknown", 3)
    # Hops used unknown: no hop count to read, but the upload is saved.
    assert heard(client, connection, hop_limit=None)[:3] == (None, "unknown", 3)
    # With one hop used, the relay heard the sender itself.
    assert heard(client, connection, hop_start=2, hop_limit=1)[:3] == (
        LINKED_TO_SENDER,
        "sender_link",
        3,
    )
    # A gateway heard the same transmission (same relay byte and hops left),
    # and it hears LINKED_TO_GATEWAY directly: two nodes with evidence, so
    # neither is likely enough.
    mqtt_report(connection, GATEWAY, hop_limit=1, relay_byte=0x1A)
    assert heard(client, connection, hop_start=2, hop_limit=1)[:3] == (None, "unknown", 3)
    # After three hops the sender's links tell nothing, and the gateway's
    # earlier direct readings of LINKED_TO_GATEWAY match this copy.
    link_hour(
        connection,
        LINKED_TO_GATEWAY,
        GATEWAY,
        now_ms() - 3_600_000,
        observations=3,
        snr=[5.0] * 3,
    )
    assert heard(client, connection)[:2] == (LINKED_TO_GATEWAY, "gateway_link")


def test_weak_candidates_lose_and_impossible_ones_are_dropped(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    mute, on_long_fast, preset, old_firmware, silent, earlier, relay = (
        0x0100003D + (index << 24) for index in range(7)
    )
    hour = now_ms() - now_ms() % 3_600_000
    for candidate in (mute, on_long_fast, preset, old_firmware, silent, earlier, relay):
        node(connection, candidate, PHONE[0] + 0.05)
        # Silent sent its last packet three days ago.
        sent = hour - 3 * DAY_MS if candidate == silent else hour
        insert_row(
            connection,
            "node_activity_hour",
            hour_start=sent,
            node_id=candidate,
            portnum=1,
            is_broadcast=1,
            packets=1,
            last_sent_at=sent,
        )
    on_channel(connection, mute, preset, old_firmware, silent, earlier, relay)
    connection.execute("UPDATE node_current SET role = 'CLIENT_MUTE' WHERE node_id = ?", (mute,))
    connection.execute("UPDATE node_current SET role = 'CLIENT' WHERE node_id = ?", (relay,))
    connection.execute(
        "UPDATE node_current SET last_sent_at = 1, last_sent_packet_row_id = 1,"
        " channel = 'LongFast', channel_observed_at = 1 WHERE node_id = ?",
        (on_long_fast,),
    )
    # The survey ran on NarrowFast: LongFast is another radio, and firmware
    # before 2.6 sends no relay byte.
    for reporter, modem_preset, firmware in (
        (preset, "LONG_FAST", 20700),
        (old_firmware, "NARROW_FAST", 20500),
    ):
        connection.execute(
            """
            INSERT INTO map_report (node_id, received_at, role, firmware_number, modem_preset,
                has_default_channel, nodes_online_local, position_precision)
            VALUES (?, ?, 'ROUTER', ?, ?, 1, 1, 32)
            """,
            (reporter, hour, firmware, modem_preset),
        )
    # earlier reported the packet with three hops left, two more than this copy.
    mqtt_report(connection, earlier, hop_limit=3, relay_byte=0x33)

    # Five candidates: preset and old_firmware cannot have sent the copy; the
    # others' role, channel, silence or own report count against them.
    assert heard(client, connection, relay_byte=0x3D)[:3] == (relay, "only_candidate", 5)


def test_a_stale_map_report_does_not_rule_out_a_node_whose_packets_show_the_relay_byte(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    relay = 0x0100003D
    node(connection, relay, PHONE[0] + 0.05)
    connection.execute(
        """
        INSERT INTO map_report (node_id, received_at, role, firmware_number, modem_preset,
            has_default_channel, nodes_online_local, position_precision)
        VALUES (?, 1, 'ROUTER', 20500, 'NARROW_FAST', 1, 1, 32)
        """,
        (relay,),
    )
    assert heard(client, connection, relay_byte=0x3D)[2] == 0

    connection.execute(
        "UPDATE node_current SET firmware_minimum = 20600, firmware_trait = 'relay_byte'"
        " WHERE node_id = ?",
        (relay,),
    )
    assert heard(client, connection, relay_byte=0x3D)[2] == 1


@pytest.mark.parametrize("outgoing", [False, True])
@pytest.mark.parametrize(
    ("kind", "offset_hours", "active"),
    [
        ("traceroute", -25, False),
        ("traceroute", -24, True),
        ("traceroute", 24, True),
        ("traceroute", 25, False),
        ("neighbor", 0, False),
    ],
)
def test_traceroute_hours_keep_a_relay_active_around_the_measurement(
    client: TestClient,
    connection: sqlite3.Connection,
    outgoing: bool,
    kind: str,
    offset_hours: int,
    active: bool,
) -> None:
    relay = 0x0100003D
    node(connection, relay, PHONE[0] + 0.05)
    on_channel(connection, relay)
    at = now_ms() - now_ms() % 3_600_000 - 4 * DAY_MS
    insert_row(
        connection,
        "node_activity_hour",
        hour_start=at - 4 * DAY_MS,
        node_id=SENDER,
        portnum=1,
        is_broadcast=1,
        packets=1,
        last_sent_at=at - 4 * DAY_MS,
    )
    a, b = (relay, GATEWAY) if outgoing else (GATEWAY, relay)
    link_hour(connection, a, b, at + offset_hours * 3_600_000, link_kind=kind)

    result = heard(client, connection, heard_at_ms=at, relay_byte=0x3D)
    assert result[:3] == ((relay, "only_candidate", 1) if active else (None, "unknown", 1))


def test_a_batch_checks_activity_at_each_measurements_time(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    relay = 0x0100003D
    node(connection, relay, PHONE[0] + 0.05)
    on_channel(connection, relay)
    hour = now_ms() - now_ms() % 3_600_000
    for sender, at in ((SENDER, hour - 8 * DAY_MS), (relay, hour)):
        insert_row(
            connection,
            "node_activity_hour",
            hour_start=at,
            node_id=sender,
            portnum=1,
            is_broadcast=1,
            packets=1,
            last_sent_at=at,
        )
    link_hour(
        connection, relay, GATEWAY, hour - 4 * DAY_MS - 12 * 3_600_000, link_kind="traceroute"
    )

    result = upload(
        client,
        *[
            measurement(seq, heard_at_ms=at, latitude=PHONE[0], relay_byte=0x3D)
            for seq, at in enumerate((hour - 4 * DAY_MS, hour - 2 * DAY_MS, hour - 60_000), start=1)
        ],
    )
    assert [row["node_id"] for row in result["heard"]] == [relay, None, relay]


def test_a_lone_candidate_is_named_only_nearby(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    relay = 0x0100004F
    node(connection, relay, PHONE[0] + 0.3)
    on_channel(connection, relay)
    assert heard(client, connection, relay_byte=0x4F)[:3] == (None, "unknown", 1)
    # A 40 km link of its own makes no difference: 33 km is far.
    link(connection, relay, 0x0C0C0C01, km=40.0)
    assert heard(client, connection, relay_byte=0x4F)[:3] == (None, "unknown", 1)
    assert heard(client, connection, relay_byte=0x4F, latitude=PHONE[0] + 0.23)[:3] == (
        relay,
        "only_candidate",
        1,
    )


def test_far_candidates_within_their_reach_are_suggested_not_named(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    relay, unplaced, other = 0x0100004F, 0x0200004F, 0x0300004F
    latitude = 0.1
    node(connection, relay, latitude + 0.7)
    node(connection, unplaced)
    node(connection, RECEIVER, latitude)
    link(connection, relay, GATEWAY, km=5.0)
    assert heard(client, connection, latitude=latitude, relay_byte=0x4F)[:3] == (
        None,
        "unknown",
        2,
    )
    for candidate, km, snr in ((relay, 100.0, -8.0), (other, 110.0, -10.0)):
        link_hour(
            connection,
            candidate,
            GATEWAY,
            now_ms() - 3_600_000,
            link_kind="traceroute",
            km=km,
            snr=[snr],
        )
    node(connection, other, latitude + 0.8)

    assert heard(client, connection, latitude=latitude, relay_byte=0x4F)[:3] == (
        None,
        "unknown",
        3,
    )
    mqtt_report(connection, RECEIVER, hop_limit=1, relay_byte=0x4F)
    assert packet_relays(client, connection)[RECEIVER] == [
        (relay, 77.8),
        (other, 89.0),
        (unplaced, None),
    ]
    candidates = fine_cell_detail(client, latitude, PHONE[1])["unknown_relays"][0]["candidates"]
    assert [candidate["node_id"] for candidate in candidates] == [relay, other]


def test_the_survey_app_lists_the_placed_nodes_that_could_relay(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    reaching, near, unplaced, mute, long_fast, narrow_fast = (
        0x0100004F,
        0x0200004F,
        0x0300004F,
        0x0400004F,
        0x0500004F,
        0x0600004F,
    )
    for placed in (reaching, near, mute, long_fast, narrow_fast):
        node(connection, placed, PHONE[0] + 0.5)
    node(connection, unplaced)
    connection.execute("UPDATE node_current SET role = 'CLIENT_MUTE' WHERE node_id = ?", (mute,))
    for on, channel in ((long_fast, "LongFast"), (narrow_fast, "NarrowFast")):
        connection.execute(
            "UPDATE node_current SET channel = ?, channel_observed_at = ? WHERE node_id = ?",
            (channel, now_ms(), on),
        )
    # Reach counts only past the 50 km within which any node may relay.
    link(connection, near, GATEWAY, km=5.0)
    link_hour(
        connection,
        reaching,
        GATEWAY,
        now_ms() - 3_600_000,
        link_kind="traceroute",
        km=100.0,
        snr=[-8.0],
    )

    def listed(**params: Any) -> list[tuple[int, float | None]]:
        response = client.get("/api/v1/coverage/relay-nodes", params=params)
        assert response.status_code == 200, response.text
        return sorted((n["node_id"], n["reach_km"]) for n in response.json()["nodes"])

    # ShortFast and NarrowFast share SF7; apps that send no bandwidth get both.
    assert listed(spreading_factor=7) == [(reaching, 100.0), (near, None), (narrow_fast, None)]
    assert listed(spreading_factor=7, bandwidth_khz=250) == [(reaching, 100.0), (near, None)]
    assert listed(spreading_factor=7, bandwidth_khz=62.5) == [
        (reaching, 100.0),
        (near, None),
        (narrow_fast, None),
    ]
    # NarrowFast's settings on SFNarrow's frequency are not NarrowFast.
    assert listed(spreading_factor=7, bandwidth_khz=62.5, frequency_mhz=869.618) == [
        (reaching, 100.0),
        (near, None),
    ]
    assert listed() == [(reaching, 100.0), (near, None), (long_fast, None), (narrow_fast, None)]
    unauthorised = client.get("/api/v1/coverage/relay-nodes", headers={"Authorization": ""})
    assert unauthorised.status_code == 401


# Packet pages name a gateway's relay by the same rules, the gateway in the
# survey node's place.
RECEIVER = 0x0B0B0B04


def packet_relays(client: TestClient, connection: sqlite3.Connection) -> dict[int, Any]:
    """Each reception of packet 77 by gateway: its relay_node (node, how), else
    its relay_maybe (node, km) list."""
    packet = connection.execute("SELECT id FROM packet WHERE packet_id = 77").fetchone()[0]
    response = client.get(f"/api/v1/packets/{packet}")
    assert response.status_code == 200
    found = {}
    for reception in response.json()["receptions"]:
        relay = reception["relay_node"]
        found[reception["gateway_node_id"]] = (
            (relay["node_id"], relay["how"])
            if relay is not None
            else [(maybe["node_id"], maybe["km"]) for maybe in reception["relay_maybe"]]
        )
    return found


@pytest.mark.usefixtures("known_nodes")
def test_a_packet_page_names_relays_by_the_survey_rules(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    node(connection, RECEIVER, PHONE[0])
    mqtt_report(connection, RECEIVER, hop_limit=1, relay_byte=0x1A)
    # Nothing names one of the three, so all may be its relay, likeliest
    # (here nearest) first.
    assert packet_relays(client, connection)[RECEIVER] == [
        (NEAR, 10.9),
        (LINKED_TO_SENDER, 11.1),
        (LINKED_TO_GATEWAY, 11.3),
    ]
    # GATEWAY heard the same copy, and heard LINKED_TO_GATEWAY directly
    # itself: that names it there and here.
    mqtt_report(connection, GATEWAY, hop_limit=1, relay_byte=0x1A)
    relays = packet_relays(client, connection)
    assert relays[GATEWAY] == (LINKED_TO_GATEWAY, "heard_directly")
    assert relays[RECEIVER] == (LINKED_TO_GATEWAY, "gateway_link")
    # The only candidate the gateway heard directly wins over every guess,
    # and no rule-out drops it, unless it is muted and never rebroadcasts.
    link(connection, NEAR, RECEIVER, observations=1)
    assert packet_relays(client, connection)[RECEIVER] == (NEAR, "heard_directly")
    connection.execute("UPDATE node_current SET role = 'CLIENT_MUTE' WHERE node_id = ?", (NEAR,))
    assert packet_relays(client, connection)[RECEIVER] == (LINKED_TO_GATEWAY, "gateway_link")
    connection.execute("UPDATE node_current SET role = NULL WHERE node_id = ?", (NEAR,))
    connection.execute(
        "UPDATE node_current SET latitude = NULL, longitude = NULL,"
        " position_observed_at = NULL, position_packet_row_id = NULL WHERE node_id = ?",
        (NEAR,),
    )
    assert packet_relays(client, connection)[RECEIVER] == (NEAR, "heard_directly")


def test_after_one_hop_traceroute_hops_with_the_sender_name_the_relay(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    for relay, latitude in ((NEAR, 0.098), (LINKED_TO_SENDER, 0.1), (LINKED_TO_GATEWAY, 0.102)):
        node(connection, relay, PHONE[0] + latitude)
    on_channel(connection, NEAR, LINKED_TO_SENDER, LINKED_TO_GATEWAY)
    one_hop = {"hop_start": 2, "hop_limit": 1}

    def hops(a: int, b: int, snr: list[float]) -> None:
        seen = now_ms() - 60_000
        link_hour(
            connection, a, b, seen, link_kind="traceroute", observations=2 + len(snr), snr=snr
        )

    hops(SENDER, NEAR, [])  # no SNR measured
    assert heard(client, connection, **one_hop)[:2] == (None, "unknown")
    # A router no gateway hears directly: only traceroutes show it hearing
    # the sender, or the sender hearing it.
    hops(LINKED_TO_GATEWAY, SENDER, [-7.0] * 10)
    assert heard(client, connection, **one_hop)[:2] == (LINKED_TO_GATEWAY, "sender_link")
    # They add up with radio links. Two linked to the sender leave the copy
    # undecided, the one with more links likeliest.
    link(connection, LINKED_TO_SENDER, SENDER, observations=20)
    assert suggested(client, connection, **one_hop)[:2] == [LINKED_TO_SENDER, LINKED_TO_GATEWAY]
    hops(SENDER, LINKED_TO_GATEWAY, [-6.0, -5.0] * 10)
    assert suggested(client, connection, **one_hop)[:2] == [LINKED_TO_GATEWAY, LINKED_TO_SENDER]
    # After more hops the relay need not have heard the sender.
    assert heard(client, connection)[:2] == (None, "unknown")
    # A co-hearer's traceroute hops name no relay.
    mqtt_report(connection, GATEWAY, hop_limit=1, relay_byte=0x1A)
    hops(NEAR, GATEWAY, [3.0, 3.0, 3.0])
    assert heard(client, connection)[:2] == (None, "unknown")

    node(connection, RECEIVER, PHONE[0])
    mqtt_report(connection, RECEIVER, hop_limit=3, relay_byte=0x1A)
    assert [node for node, _ in packet_relays(client, connection)[RECEIVER]][:2] == [
        LINKED_TO_GATEWAY,
        LINKED_TO_SENDER,
    ]


def test_an_upload_sent_days_late_reads_the_links_of_its_own_day(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    for relay, latitude in ((NEAR, 0.098), (LINKED_TO_SENDER, 0.1), (LINKED_TO_GATEWAY, 0.102)):
        node(connection, relay, PHONE[0] + latitude)
    on_channel(connection, NEAR, LINKED_TO_SENDER, LINKED_TO_GATEWAY)
    then = now_ms() - 3 * DAY_MS
    # LINKED_TO_SENDER heard the sender three days ago, and not since.
    link_hour(connection, LINKED_TO_SENDER, SENDER, then, observations=10)
    one_hop = {"sender_node_id": SENDER, "latitude": PHONE[0], "hop_start": 2, "hop_limit": 1}

    reply = upload(
        client,
        measurement(1, packet_id=77, heard_at_ms=then, **one_hop),
        measurement(2, packet_id=78, heard_at_ms=now_ms() - 60_000, **one_hop),
    )

    assert heard_in(reply) == [(1, LINKED_TO_SENDER, "sender_link"), (2, None, "unknown")]


@pytest.mark.usefixtures("known_nodes")
def test_a_packet_page_never_names_a_relay_that_opted_out(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    node(connection, RECEIVER, PHONE[0])
    mqtt_report(connection, RECEIVER, hop_limit=1, relay_byte=0x1A)
    mqtt_report(connection, GATEWAY, hop_limit=1, relay_byte=0x1A)
    link(connection, NEAR, RECEIVER, observations=1)
    assert packet_relays(client, connection) == {
        RECEIVER: (NEAR, "heard_directly"),
        GATEWAY: (LINKED_TO_GATEWAY, "heard_directly"),
    }

    # Named directly or by a guess, a node that opted out reads as an
    # undecided relay, and no list offers it.
    connection.executemany(
        "INSERT INTO node_opt_out (node_id) VALUES (?)", [(NEAR,), (LINKED_TO_GATEWAY,)]
    )
    relays = packet_relays(client, connection)
    assert relays[RECEIVER] == [(LINKED_TO_SENDER, 11.1)]
    assert relays[GATEWAY] == [(LINKED_TO_SENDER, 44.5)]


def test_a_gateway_uploading_its_own_rebroadcast_names_no_relay(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    own_byte, other = 0x0B0B0B1A, 0x0100001A
    node(connection, own_byte, PHONE[0])
    node(connection, other, PHONE[0] + 0.01)
    mqtt_report(connection, own_byte, hop_limit=1, relay_byte=0x1A)
    assert packet_relays(client, connection) == {own_byte: []}
    assert relay_own(client, connection) == {own_byte: "gateway"}


def relay_own(client: TestClient, connection: sqlite3.Connection) -> dict[int, str | None]:
    """Each reception of packet 77 by gateway: whose own byte its relay byte is."""
    packet = connection.execute("SELECT id FROM packet WHERE packet_id = 77").fetchone()[0]
    receptions = client.get(f"/api/v1/packets/{packet}").json()["receptions"]
    return {reception["gateway_node_id"]: reception["relay_own"] for reception in receptions}


@pytest.mark.parametrize("rx_snr", [5.0, None])
def test_the_senders_own_byte_names_a_relay_only_after_a_hop(
    client: TestClient, connection: sqlite3.Connection, rx_snr: float | None
) -> None:
    shares_byte = 0x0C000001
    node(connection, RECEIVER, PHONE[0])
    node(connection, shares_byte, PHONE[0] + 0.01)
    # No hops used: heard from the sender itself, directly or bridged.
    mqtt_report(connection, RECEIVER, hop_limit=4, relay_byte=SENDER & 0xFF, rx_snr=rx_snr)
    assert packet_relays(client, connection) == {RECEIVER: []}
    assert relay_own(client, connection) == {RECEIVER: "sender"}
    connection.execute("UPDATE reception SET hop_limit = NULL")
    assert relay_own(client, connection) == {RECEIVER: "sender"}

    # After a hop, the byte is another node's that shares it.
    connection.execute("UPDATE reception SET hop_limit = 3")
    assert relay_own(client, connection) == {RECEIVER: None}
    assert packet_relays(client, connection) == {RECEIVER: (shares_byte, "only_candidate")}


def test_cohearer_signal_patterns_outweigh_link_counts(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    other_gateway = 0x0B0B0B05
    for candidate in (NEAR, LINKED_TO_GATEWAY):
        node(connection, candidate, PHONE[0] + 0.1)
    on_channel(connection, NEAR, LINKED_TO_GATEWAY)
    # The co-hearers stand 55 km away, so their links are no near links.
    for gateway in (GATEWAY, other_gateway, RECEIVER):
        node(connection, gateway, PHONE[0] if gateway == RECEIVER else PHONE[0] + 0.5)
        mqtt_report(
            connection,
            gateway,
            hop_limit=1,
            relay_byte=0x1A,
            rx_snr=-5.0 if gateway == other_gateway else 5.0,
        )
    for candidate, readings in ((NEAR, 3), (LINKED_TO_GATEWAY, 30)):
        for gateway in (GATEWAY, other_gateway):
            snr = 5.0 if (candidate == NEAR) == (gateway == GATEWAY) else -5.0
            link_hour(
                connection,
                candidate,
                gateway,
                now_ms() - 3_600_000,
                observations=readings,
                snr=[snr] * readings,
            )

    # Neither is likely enough to name.
    def likeliest() -> list[int]:
        return [node for node, _ in packet_relays(client, connection)[RECEIVER]]

    assert suggested(client, connection) == [NEAR, LINKED_TO_GATEWAY]
    assert likeliest() == [NEAR, LINKED_TO_GATEWAY]

    # With both the pattern and the links, it is named.
    connection.execute("UPDATE reception SET rx_snr = -rx_snr")
    assert heard(client, connection)[:2] == (LINKED_TO_GATEWAY, "gateway_link")
    assert packet_relays(client, connection)[RECEIVER] == (LINKED_TO_GATEWAY, "gateway_link")

    connection.execute("INSERT INTO node_opt_out (node_id) VALUES (?)", (LINKED_TO_GATEWAY,))
    assert likeliest() == [NEAR]

    link(connection, NEAR, RECEIVER, observations=1)
    assert packet_relays(client, connection)[RECEIVER] == (NEAR, "heard_directly")


@pytest.mark.parametrize("reply", [False, True])
@pytest.mark.parametrize("appended", [False, True])
@pytest.mark.parametrize(
    "routes", ["same", "split", "relay-split", "missing-target", "missing-witness"]
)
def test_traceroute_cohearers_share_only_the_receivers_route_version(
    client: TestClient,
    connection: sqlite3.Connection,
    reply: bool,
    appended: bool,
    routes: str,
) -> None:
    witness = 0x0B0B0B05
    upstream, other_upstream, target = 0x0C000006, 0x0C000007, 0x0C000008
    for candidate in (NEAR, LINKED_TO_GATEWAY):
        node(connection, candidate, PHONE[0] + 0.1)
    on_channel(connection, NEAR, LINKED_TO_GATEWAY)
    # The co-hearers stand 55 km away, so their links are no near links.
    for gateway in (RECEIVER, GATEWAY, witness):
        node(connection, gateway, PHONE[0] if gateway == RECEIVER else PHONE[0] + 0.5)
        mqtt_report(connection, gateway, hop_limit=1, relay_byte=0x1A)
    for candidate, gateway, count, snr in (
        (NEAR, witness, 3, 5.0),
        (NEAR, GATEWAY, 3, -25.0),
        (LINKED_TO_GATEWAY, GATEWAY, 300, 5.0),
    ):
        link_hour(
            connection,
            candidate,
            gateway,
            now_ms() - 3_600_000,
            observations=count,
            snr=[snr] * count,
        )
    connection.execute(
        "UPDATE packet SET portnum = ?, recipient_node_id = ?, request_id = ?",
        (portnums_pb2.PortNum.TRACEROUTE_APP, target, 7 if reply else None),
    )
    for gateway in (RECEIVER, GATEWAY, witness):
        if (gateway == RECEIVER and routes == "missing-target") or (
            gateway == GATEWAY and routes == "missing-witness"
        ):
            continue
        prefix = other_upstream if gateway == GATEWAY and routes == "split" else upstream
        terminal = LINKED_TO_GATEWAY if gateway == GATEWAY and routes == "relay-split" else NEAR
        route = [prefix, terminal]
        if appended or gateway == RECEIVER:
            route.append(gateway)
        discovery = mesh_pb2.RouteDiscovery(
            route=[gateway] if reply else route,
            snr_towards=[20] * (1 if reply else len(route)),
            route_back=route if reply else [],
            snr_back=[20] * len(route) if reply else [],
        )
        connection.execute(
            "UPDATE reception SET route_payload = ? WHERE gateway_node_id = ?",
            (discovery.SerializeToString(), gateway),
        )

    conflicting = routes in ("split", "relay-split")
    filtered = conflicting or routes == "missing-witness"
    expected = NEAR if filtered else LINKED_TO_GATEWAY
    assert packet_relays(client, connection)[RECEIVER] == (expected, "gateway_link")
    # A phone has no route prefix to distinguish the two branches.
    assert heard(client, connection)[:2] == (LINKED_TO_GATEWAY, "gateway_link")
    reception_id = connection.execute(
        "SELECT id FROM reception WHERE gateway_node_id = ?", (RECEIVER,)
    ).fetchone()[0]
    url = f"/api/v1/diagnostics/relay-checks/{reception_id}"
    survey = client.get(url).json()
    assert survey["check"]["survey"]["relay"]["node_id"] == LINKED_TO_GATEWAY
    assert survey["check"]["mixed"] == conflicting
    page = client.get(url, params={"receiver": "gateway"}).json()
    assert page["check"]["page"]["relay"]["node_id"] == expected
    report = next(r for r in page["reports"] if r["gateway"]["node_id"] == GATEWAY)
    assert report["signal"] == (not filtered)
    assert report["route_conflict"] == conflicting
    if appended or routes == "missing-witness":
        assert report["route_hint"] is None
    else:
        terminal = LINKED_TO_GATEWAY if routes == "relay-split" else NEAR
        assert report["route_hint"]["node_id"] == terminal
        assert report["route_relay"] is None
    checks = client.get("/api/v1/diagnostics/relay-checks?count=25").json()["checks"]
    check = next((c for c in checks if c["reception_id"] == reception_id), None)
    if routes == "missing-target":
        assert check is None
    else:
        assert check is not None and check["mixed"] == conflicting


def test_terminal_route_hints_stay_unlabelled_and_hide_opted_out_nodes(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    node(connection, NEAR, PHONE[0] + 0.1)
    node(connection, RECEIVER, PHONE[0])
    mqtt_report(connection, RECEIVER, hop_limit=1, relay_byte=0x1A)
    route = mesh_pb2.RouteDiscovery(route=[NEAR], snr_towards=[20])
    connection.execute("UPDATE reception SET route_payload = ?", (route.SerializeToString(),))
    reception_id = connection.execute("SELECT id FROM reception").fetchone()[0]
    url = f"/api/v1/diagnostics/relay-checks/{reception_id}"
    detail = client.get(url).json()
    assert detail["reports"][0]["route_hint"]["node_id"] == NEAR
    assert detail["reports"][0]["route_relay"] is None
    assert detail["check"]["page"]["outcome"] is None
    assert detail["check"]["survey"]["outcome"] is None

    connection.execute("INSERT INTO node_opt_out (node_id) VALUES (?)", (NEAR,))
    assert client.get(url).json()["reports"][0]["route_hint"] is None


@pytest.mark.parametrize("other", ["earlier", "other-byte", "own-upload", "sender"])
def test_unrelated_reports_do_not_make_traceroute_routes_mixed(
    client: TestClient, connection: sqlite3.Connection, other: str
) -> None:
    gateway = {"own-upload": 0x0B0B0B1A, "sender": SENDER}.get(other, GATEWAY)
    node(connection, NEAR, PHONE[0] + 0.1)
    node(connection, RECEIVER, PHONE[0])
    mqtt_report(connection, RECEIVER, hop_limit=1, relay_byte=0x1A)
    mqtt_report(
        connection,
        gateway,
        hop_limit=2 if other == "earlier" else 1,
        relay_byte=0x2B if other == "other-byte" else 0x1A,
    )
    for heard_by, route in ((RECEIVER, [NEAR, RECEIVER]), (gateway, [LINKED_TO_GATEWAY])):
        payload = mesh_pb2.RouteDiscovery(route=route, snr_towards=[20] * len(route))
        connection.execute(
            "UPDATE reception SET route_payload = ? WHERE gateway_node_id = ?",
            (payload.SerializeToString(), heard_by),
        )
    reception_id = connection.execute(
        "SELECT id FROM reception WHERE gateway_node_id = ?", (RECEIVER,)
    ).fetchone()[0]
    detail = client.get(f"/api/v1/diagnostics/relay-checks/{reception_id}").json()
    assert not detail["check"]["mixed"]
    assert not any(report["route_conflict"] for report in detail["reports"])


@pytest.mark.parametrize(
    ("a_snr", "b_snr", "observed"),
    [(5.0, 5.0, 5.0), (5.0, 4.0, 5.0), (-20.0, -25.0, 12.0), (None, None, 5.0), (5.0, -5.0, None)],
    ids=["tie", "close-rival", "unknown-relay", "no-history-snr", "no-copy-snr"],
)
def test_an_uncertain_signal_pattern_leaves_the_relay_unnamed(
    client: TestClient,
    connection: sqlite3.Connection,
    a_snr: float | None,
    b_snr: float | None,
    observed: float | None,
) -> None:
    node(connection, RECEIVER, PHONE[0])
    mqtt_report(connection, RECEIVER, hop_limit=1, relay_byte=0x1A)
    mqtt_report(connection, GATEWAY, hop_limit=1, relay_byte=0x1A, rx_snr=observed)
    for candidate, snr in ((NEAR, a_snr), (LINKED_TO_GATEWAY, b_snr)):
        node(connection, candidate, PHONE[0] + 0.3)
        link_hour(
            connection,
            candidate,
            GATEWAY,
            now_ms() - 3_600_000,
            observations=3,
            snr=[] if snr is None else [snr] * 3,
        )

    assert heard(client, connection)[:3] == (None, "unknown", 2)
    assert packet_relays(client, connection)[RECEIVER] == [
        (NEAR, 33.4),
        (LINKED_TO_GATEWAY, 33.4),
    ]

    # Near the phone and linked to the gateway more often, a candidate is
    # named, unless the copy is far stronger than its own readings there.
    connection.execute(
        "UPDATE node_current SET latitude = ?, longitude = ?, position_observed_at = ?,"
        " position_packet_row_id = 1 WHERE node_id = ?",
        (*PHONE, now_ms(), LINKED_TO_GATEWAY),
    )
    link(connection, LINKED_TO_GATEWAY, GATEWAY, kind="neighbor", observations=20)
    named = (None, "unknown") if observed == 12.0 else (LINKED_TO_GATEWAY, "gateway_link")
    assert heard(client, connection)[:2] == named
    if named[0] is not None:
        assert packet_relays(client, connection)[RECEIVER] == named


@pytest.mark.parametrize(
    ("hours", "expected"), [(-1, NEAR), (-168, NEAR), (-169, None), (0, None), (1, None)]
)
def test_signal_profiles_use_only_the_previous_seven_completed_days(
    client: TestClient,
    connection: sqlite3.Connection,
    hours: int,
    expected: int | None,
) -> None:
    heard_at = now_ms() - 60_000
    hour = heard_at - heard_at % 3_600_000
    node(connection, RECEIVER, PHONE[0])
    mqtt_report(connection, RECEIVER, hop_limit=1, relay_byte=0x1A)
    mqtt_report(connection, GATEWAY, hop_limit=1, relay_byte=0x1A, rx_snr=0.0)
    for candidate, snr in ((NEAR, 0.0), (LINKED_TO_GATEWAY, -15.0)):
        node(connection, candidate, PHONE[0] + 0.1)
        link_hour(
            connection, candidate, GATEWAY, hour + hours * 3_600_000, observations=3, snr=[snr] * 3
        )
        # As linked to the gateway as each other: only the profiles differ.
        if hours < -24:
            link(connection, candidate, GATEWAY, kind="neighbor")

    heard(client, connection, heard_at_ms=heard_at)
    measurement = connection.execute("SELECT max(id) FROM coverage_measurement").fetchone()[0]
    check = client.get(f"/api/v1/diagnostics/survey-checks/{measurement}").json()
    terms = {c["node_id"]: {t["term"] for t in c["terms"]} for c in check["candidates"]}
    assert ("snr_llr" in terms[NEAR]) is (expected is not None)


@pytest.mark.parametrize("report", ["other-hop", "other-byte", "own-upload"])
def test_signal_patterns_need_a_report_of_the_same_rebroadcast(
    client: TestClient,
    connection: sqlite3.Connection,
    report: str,
) -> None:
    gateway = 0x0B0B0B1A if report == "own-upload" else GATEWAY
    node(connection, RECEIVER, PHONE[0])
    mqtt_report(connection, RECEIVER, hop_limit=1, relay_byte=0x1A)
    mqtt_report(
        connection,
        gateway,
        hop_limit=2 if report == "other-hop" else 1,
        relay_byte=0x2B if report == "other-byte" else 0x1A,
    )
    for candidate, snr in ((NEAR, 5.0), (LINKED_TO_GATEWAY, -15.0)):
        node(connection, candidate, PHONE[0] + 0.1)
        link_hour(
            connection, candidate, gateway, now_ms() - 3_600_000, observations=3, snr=[snr] * 3
        )

    assert heard(client, connection)[:2] == (None, "unknown")
    assert packet_relays(client, connection)[RECEIVER] == [(NEAR, 11.1), (LINKED_TO_GATEWAY, 11.1)]


@pytest.mark.usefixtures("known_nodes")
def test_without_a_relay_byte_the_heard_node_is_unknown(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    assert heard(client, connection, relay_byte=None, rx_snr=None) == (None, "unknown", 0, None)


def test_measurements_outlive_packets_up_to_their_own_limit(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    upload(client, measurement(1))

    def retain(days_later: int) -> int:
        apply_retention(
            connection,
            retention_days=14,
            coverage_retention_days=90,
            now=datetime.now(UTC) + timedelta(days=days_later),
        )
        return int(connection.execute("SELECT count(*) FROM coverage_measurement").fetchone()[0])

    assert retain(20) == 1
    assert retain(100) == 0


AREA = {"west": 1.0, "south": 41.5, "east": 2.0, "north": 42.5}


@pytest.mark.usefixtures("known_nodes")
def test_cells_group_measurements_at_the_zoom_level(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    # Two measurements 330 m apart, and one 30 km away.
    heard(client, connection, hop_start=2, hop_limit=1)
    heard(client, connection, hop_start=2, hop_limit=1, latitude=PHONE[0] + 0.003)
    heard(client, connection, hop_start=3, hop_limit=3, relay_byte=SENDER & 0xFF, latitude=42.2)

    fine = client.get("/api/v1/coverage/cells", params={**AREA, "zoom": 11}).json()
    assert fine["level"] == 17
    assert sorted(cell["measurements"] for cell in fine["cells"]) == [1, 1, 1]
    coarse = client.get("/api/v1/coverage/cells", params={**AREA, "zoom": 6}).json()
    assert coarse["level"] == 12
    assert sorted(cell["measurements"] for cell in coarse["cells"]) == [1, 2]
    busiest = coarse["cells"][0]
    assert (busiest["nodes"], busiest["average_margin"]) == (1, 20.2)
    # A view whose edge cuts through a cell still counts the whole cell.
    edge = {**AREA, "north": PHONE[0] + 0.0015, "zoom": 6}
    cut = client.get("/api/v1/coverage/cells", params=edge).json()["cells"]
    assert [(cell["x"], cell["y"], cell["measurements"]) for cell in cut] == [
        (busiest["x"], busiest["y"], 2)
    ]

    def measurements(**params: Any) -> int:
        cells = client.get("/api/v1/coverage/cells", params={**AREA, "zoom": 6, **params})
        return sum(cell["measurements"] for cell in cells.json()["cells"])

    assert measurements(node=LINKED_TO_SENDER) == 2
    # Its own packets count only when heard directly, not the two relayed ones.
    assert measurements(node=SENDER) == 1
    # Measurements stay on the channels their survey can be on while their
    # sender's channel is unknown, then follow it.
    assert measurements(channel="SFNarrow") == 3
    assert measurements(channel="LongFast") == 0
    # SF7 too, but 250 kHz where the survey ran at 62.5.
    assert measurements(channel="ShortFast") == 0
    # SFNarrow's settings, but the survey ran on SFNarrow's frequency.
    assert measurements(channel="NarrowFast") == 0
    node(connection, SENDER)
    connection.execute(
        "UPDATE node_current SET last_sent_at = 1, last_sent_packet_row_id = 1,"
        " channel = 'NarrowFast', channel_observed_at = 1 WHERE node_id = ?",
        (SENDER,),
    )
    assert measurements(channel="SFNarrow") == 0
    connection.execute("UPDATE node_current SET channel = 'SFNarrow' WHERE node_id = ?", (SENDER,))
    assert measurements(channel="SFNarrow") == 3


@pytest.mark.usefixtures("known_nodes")
def test_a_nodes_extent_holds_every_cell_where_it_was_heard(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    heard(client, connection, hop_start=2, hop_limit=1)
    heard(client, connection, hop_start=2, hop_limit=1, latitude=PHONE[0] + 0.003)
    heard(client, connection, hop_start=3, hop_limit=3, relay_byte=SENDER & 0xFF, latitude=42.2)

    def extent(node_id: int, **params: Any) -> Any:
        params["node"] = node_id
        return client.get("/api/v1/coverage/extent", params=params).json()

    near = extent(LINKED_TO_SENDER)
    assert near["south"] < PHONE[0] < PHONE[0] + 0.003 < near["north"] < PHONE[0] + 0.006
    assert near["west"] < PHONE[1] < near["east"] < PHONE[1] + 0.01
    sender = extent(SENDER)
    assert sender["south"] < 42.2 < sender["north"] < 42.21
    assert extent(GATEWAY) is None
    # A survey on SF11 heard it too, farther south: only LongFast keeps it.
    sf11 = {**SESSION, "id": "sf11", "spreading_factor": 11, "bandwidth_khz": 250.0}
    direct = {"hop_start": 3, "hop_limit": 3, "relay_byte": SENDER & 0xFF}
    upload(client, measurement(4, sender_node_id=SENDER, latitude=41.7, **direct), session=sf11)
    assert extent(SENDER)["south"] < 41.7
    assert 42.19 < extent(SENDER, channel="SFNarrow")["south"] < 42.2
    assert extent(SENDER, channel="LongFast")["north"] < 41.71


@pytest.mark.usefixtures("known_nodes")
def test_a_cell_lists_its_heard_nodes_and_dates(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    mqtt_report(connection, GATEWAY, hop_limit=0, relay_byte=0x55)
    heard(client, connection, hop_start=2, hop_limit=1)
    heard(client, connection, hop_start=3, hop_limit=3, relay_byte=SENDER & 0xFF)
    heard(client, connection, relay_byte=None)
    node(connection, SENDER)
    connection.execute(
        "UPDATE node_current SET last_sent_at = 1, last_sent_packet_row_id = 1,"
        " channel = 'NarrowFast', channel_observed_at = 1 WHERE node_id = ?",
        (SENDER,),
    )
    cell = client.get("/api/v1/coverage/cells", params={**AREA, "zoom": 10}).json()["cells"][0]

    detail = client.get(f"/api/v1/coverage/cells/16/{cell['x']}/{cell['y']}").json()

    assert detail["measurements"] == 3
    assert 100 < detail["size_m"] < 1000
    assert [
        (n["node_id"], n["how"], n["measurements"], n["average_margin"], n["channel"])
        for n in detail["heard_nodes"]
    ] == [
        (LINKED_TO_SENDER, "sender_link", 1, 20.2, "SFNarrow"),
        (SENDER, "direct", 1, 20.2, "NarrowFast"),
    ]
    assert detail["unknown_relays"] == [{"relay_byte": None, "measurements": 1, "candidates": []}]
    # Dates only, in UTC.
    times = connection.execute("SELECT min(heard_at), max(heard_at) FROM coverage_measurement")
    assert (detail["first_heard_on"], detail["last_heard_on"]) == tuple(
        datetime.fromtimestamp(ms / 1000, UTC).date().isoformat() for ms in times.fetchone()
    )
    assert client.get("/api/v1/coverage/cells/16/70000/1").status_code == 400

    # The node filter keeps the same measurements as the cell list.
    def measurements(**params: Any) -> int:
        url = f"/api/v1/coverage/cells/16/{cell['x']}/{cell['y']}"
        result: int = client.get(url, params=params).json()["measurements"]
        return result

    assert measurements(node=LINKED_TO_SENDER) == 1
    assert measurements(node=SENDER) == 1


def test_a_cell_totals_snr_per_network(client: TestClient) -> None:
    upload(client, measurement(1, rx_snr=10.0), measurement(2, rx_snr=12.0))
    other = {**SESSION, "id": "other-network", "spreading_factor": 11, "bandwidth_khz": 250.0}
    upload(client, measurement(1, rx_snr=-12.0), session=other)
    cell = client.get("/api/v1/coverage/cells", params={**AREA, "zoom": 11}).json()["cells"][0]

    detail = client.get(f"/api/v1/coverage/cells/17/{cell['x']}/{cell['y']}").json()

    assert [
        (
            n["spreading_factor"],
            n["bandwidth_khz"],
            n["measurements"],
            n["average_snr"],
            n["average_margin"],
        )
        for n in detail["networks"]
    ] == [(7, 62.5, 2, 11.0, 18.5), (11, 250.0, 1, -12.0, 5.5)]


def test_a_cell_has_a_spreading_factor_only_when_its_surveys_share_one(
    client: TestClient,
) -> None:
    # Three cells about 1 km apart: SF7 only, SF7 and SF11, SF7 and unknown.
    upload(client, *(measurement(n, rx_snr=10.0, latitude=41.9 + n * 0.01) for n in (1, 2, 3)))
    upload(
        client,
        measurement(1, rx_snr=-12.0, latitude=41.92),
        session={**SESSION, "id": "sf11", "spreading_factor": 11, "bandwidth_khz": 250.0},
    )
    upload(
        client,
        measurement(1, rx_snr=10.0, latitude=41.93),
        session={**SESSION, "id": "unknown", "spreading_factor": None},
    )
    cells = client.get("/api/v1/coverage/cells", params={**AREA, "zoom": 11}).json()["cells"]

    assert sorted(
        (cell["measurements"], cell["spreading_factor"], cell["average_snr"]) for cell in cells
    ) == [(1, 7, 10.0), (2, None, -1.0), (2, None, 10.0)]


DAY_MS = 24 * 60 * 60 * 1_000


# The same survey node and radio on another trip: a session keeps few
# measurements of a relay byte in one place.
LATER = {**SESSION, "id": "later trip"}


def direct(seq: int, sender: int, **fields: Any) -> dict[str, Any]:
    """A measurement of sender's own packet, heard with no hops used."""
    return measurement(
        seq, sender_node_id=sender, hop_start=3, hop_limit=3, relay_byte=sender & 0xFF, **fields
    )


def cell_measurements(client: TestClient, **params: Any) -> int:
    cells = client.get("/api/v1/coverage/cells", params={**AREA, "zoom": 6, **params})
    return sum(cell["measurements"] for cell in cells.json()["cells"])


def test_a_square_is_quiet_once_two_sessions_heard_nothing_there(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    x, y = (value >> 2 for value in fine_cell(*PHONE))

    def quiet(**params: Any) -> list[tuple[int, int]]:
        page = client.get("/api/v1/coverage/cells", params={**AREA, "zoom": 9, **params}).json()
        assert page["quiet_level"] == 15
        return [(square["x"], square["y"]) for square in page["quiet"]]

    quiet_upload(client, (x, y, 600_000))
    assert quiet() == []
    quiet_upload(client, (x, y, 60_000), session=LATER)
    assert quiet() == [(x, y)]
    assert quiet(zoom=8) == []
    assert quiet(node=SENDER) == []
    assert quiet(unknown=True) == []
    # Both surveys ran on SFNarrow's settings.
    assert quiet(channel="SFNarrow") == [(x, y)]
    assert quiet(channel="LongFast") == []

    # A measurement anywhere in the square keeps it off once it counts: one
    # of an unknown node 20 days old does not.
    corner = coverage.tile_centre(17, x * 4 + 3, y * 4 + 3)
    old = now_ms() - 20 * DAY_MS
    upload(client, measurement(1, latitude=corner[0], longitude=corner[1], heard_at_ms=old))
    assert quiet() == [(x, y)]
    upload(client, measurement(2, latitude=corner[0], longitude=corner[1]))
    assert quiet() == []
    # Also when the view's edge leaves that measurement out.
    west = coverage.tile_point(15, x, y)[1]
    assert quiet(east=west + 0.001) == []


def fine_cell_detail(client: TestClient, latitude: float, longitude: float) -> Any:
    x, y = fine_cell(latitude, longitude)
    return client.get(f"/api/v1/coverage/cells/17/{x}/{y}").json()


def test_only_measurements_still_true_colour_cells(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    now = now_ms()
    gone, surveyed, moved, relayed = 0x0D0D0D01, 0x0D0D0D02, 0x0D0D0D03, 0x0D0D0D05
    node(connection, moved, PHONE[0])
    connection.execute(
        "UPDATE node_current SET moved_at = ? WHERE node_id = ?", (now - DAY_MS, moved)
    )
    upload(
        client,
        # Unseen by MQTT and by surveys for 20 days.
        direct(1, gone, heard_at_ms=now - 20 * DAY_MS),
        # Unseen by MQTT, but a survey heard it yesterday: directly, or a
        # packet it sent through a relay.
        direct(2, surveyed, heard_at_ms=now - 20 * DAY_MS),
        direct(3, surveyed, heard_at_ms=now - DAY_MS),
        direct(9, relayed, heard_at_ms=now - 20 * DAY_MS),
        measurement(10, sender_node_id=relayed, heard_at_ms=now - DAY_MS),
        # Heard before it moved, and after.
        direct(4, moved, heard_at_ms=now - 2 * DAY_MS),
        direct(5, moved, heard_at_ms=now - 60_000),
        # No heard node: recent counts, old does not.
        measurement(7, relay_byte=None, heard_at_ms=now - 20 * DAY_MS),
        measurement(8, relay_byte=None, heard_at_ms=now - 60_000),
    )

    assert cell_measurements(client) == 6
    nodes = (gone, surveyed, moved, relayed)
    assert [cell_measurements(client, node=n) for n in nodes] == [0, 2, 1, 1]
    extent = client.get("/api/v1/coverage/extent", params={"node": gone}).json()
    assert extent is None
    # Filtered when read, never deleted.
    assert connection.execute("SELECT count(*) FROM coverage_measurement").fetchone()[0] == 9


def test_a_guessed_relay_keeps_its_measurements_while_it_is_alive(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    relay, old = 0x0100004E, now_ms() - 20 * DAY_MS
    node(connection, relay, PHONE[0] + 0.05)
    on_channel(connection, relay)
    upload(
        client,
        measurement(1, relay_byte=0x4E, heard_at_ms=old),
        measurement(2, relay_byte=None, heard_at_ms=old),
    )
    saved = connection.execute("SELECT heard_how FROM coverage_measurement ORDER BY seq")
    assert [row[0] for row in saved] == ["only_candidate", "unknown"]

    # 20 days on, only the one with a relay MQTT still sees counts.
    assert cell_measurements(client) == 1
    connection.execute("DELETE FROM node_current WHERE node_id = ?", (relay,))
    assert cell_measurements(client) == 0


@pytest.mark.usefixtures("known_nodes")
def test_saved_nearest_guesses_read_as_unknown(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    heard(client, connection, latitude=PHONE[0])
    connection.execute(
        "UPDATE coverage_measurement SET heard_node_id = ?, heard_how = 'nearest'", (NEAR,)
    )

    detail = fine_cell_detail(client, *PHONE)

    assert detail["heard_nodes"] == []
    assert [(r["relay_byte"], r["measurements"]) for r in detail["unknown_relays"]] == [(0x1A, 1)]
    assert cell_measurements(client, node=NEAR) == 0


@pytest.mark.usefixtures("known_nodes")
def test_a_cells_unknown_relay_lists_the_nodes_that_could_have_relayed_it(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    mute, far, fourth = 0x08_00_00_1A, 0x09_00_00_1A, 0x0A_00_00_1A
    node(connection, mute, PHONE[0] + 0.02)
    node(connection, far, PHONE[0] + 1)
    node(connection, fourth, PHONE[0] + 0.2)
    connection.execute("UPDATE node_current SET role = 'CLIENT_MUTE' WHERE node_id = ?", (mute,))
    heard(client, connection)

    relays = fine_cell_detail(client, *PHONE)["unknown_relays"]

    # Nearest first and at most three; mute never rebroadcasts, and far is
    # 111 km away, past the 50 km a node with no longer link can reach.
    assert [[c["node_id"] for c in relay["candidates"]] for relay in relays] == [
        [NEAR, LINKED_TO_SENDER, LINKED_TO_GATEWAY]
    ]


def test_a_cells_unknown_relay_lists_nodes_surveys_heard_there_first(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    for relay, latitude in ((NEAR, 0.098), (LINKED_TO_SENDER, 0.1), (LINKED_TO_GATEWAY, 0.102)):
        node(connection, relay, PHONE[0] + latitude)
    on_channel(connection, NEAR, LINKED_TO_SENDER, LINKED_TO_GATEWAY)
    # Another survey node heard two of them beside the phone, which leaves
    # the relayed measurement undecided between them.
    other_node = {**SESSION, "id": "other-node", "receiver_node_id": 0x0E0E0E6F}
    at = now_ms() - DAY_MS
    upload(
        client,
        direct(1, LINKED_TO_SENDER, heard_at_ms=at, latitude=PHONE[0]),
        direct(2, LINKED_TO_GATEWAY, heard_at_ms=at, latitude=PHONE[0]),
        session=other_node,
    )
    assert heard(client, connection)[:2] == (None, "unknown")

    relays = fine_cell_detail(client, *PHONE)["unknown_relays"]

    [candidates] = [[c["node_id"] for c in relay["candidates"]] for relay in relays]
    assert set(candidates[:2]) == {LINKED_TO_SENDER, LINKED_TO_GATEWAY}
    assert candidates[2] == NEAR


def test_relay_hints_fill_three_without_evidence_and_skip_hidden_or_impossible_nodes(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    candidates = [0x0100004F + (index << 24) for index in range(7)]
    hidden, old_firmware, unplaced, *fallbacks = candidates
    for candidate in candidates:
        node(connection, candidate, None if candidate == unplaced else PHONE[0] + 1)
    connection.execute("UPDATE node_current SET role = 'ROUTER' WHERE node_id = ?", (unplaced,))
    node(connection, RECEIVER, PHONE[0])
    connection.execute("INSERT INTO node_opt_out (node_id) VALUES (?)", (hidden,))
    connection.execute(
        """INSERT INTO map_report (node_id, received_at, role, firmware_number,
               modem_preset, has_default_channel, nodes_online_local, position_precision)
           VALUES (?, ?, 'CLIENT', 20500, 'SHORT_FAST', 1, 1, 32)""",
        (old_firmware, now_ms()),
    )
    mqtt_report(connection, RECEIVER, hop_limit=1, relay_byte=0x4F)

    reply = upload(
        client,
        measurement(1, sender_node_id=SENDER, packet_id=77, relay_byte=0x4F),
        session={**SESSION, "receiver_node_id": RECEIVER},
    )

    assert heard_in(reply) == [(1, None, "unknown")]
    assert [c["node_id"] for c in reply["heard"][0]["candidates"]] == fallbacks[:3]
    assert [node_id for node_id, _ in packet_relays(client, connection)[RECEIVER]] == [
        unplaced,
        *fallbacks[:2],
    ]
    relays = fine_cell_detail(client, *PHONE)["unknown_relays"]
    assert [[c["node_id"] for c in relay["candidates"]] for relay in relays] == [fallbacks[:3]]


@pytest.fixture
def frozen_estimates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keeps node_estimate as a test writes it: the API's background work
    refills it from links when it starts."""
    monkeypatch.setattr(maintenance, "refresh_estimates", lambda connection: 0)


@pytest.mark.usefixtures("frozen_estimates")
def test_a_relay_hint_at_an_estimated_position_says_so(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    placed, guessed = 0x0100004F, 0x0200004F
    node(connection, placed, PHONE[0] + 0.1)
    node(connection, guessed)
    connection.execute(
        "INSERT INTO node_estimate VALUES (?, ?, ?, 2, 1.0, 0)",
        (guessed, PHONE[0] + 0.05, PHONE[1]),
    )
    node(connection, RECEIVER, PHONE[0])
    mqtt_report(connection, RECEIVER, hop_limit=1, relay_byte=0x4F)

    reply = upload(
        client,
        measurement(1, sender_node_id=SENDER, packet_id=77, relay_byte=0x4F),
        session={**SESSION, "receiver_node_id": RECEIVER},
    )

    def hints(candidates: list[dict[str, Any]]) -> dict[int, bool]:
        return {c["node_id"]: c["estimated"] for c in candidates}

    assert hints(reply["heard"][0]["candidates"]) == {placed: False, guessed: True}
    [relay] = fine_cell_detail(client, *PHONE)["unknown_relays"]
    assert hints(relay["candidates"]) == {placed: False, guessed: True}
    # The packet page's maybe list gives no km to the estimate either.
    [maybe] = packet_relays(client, connection).values()
    assert dict(maybe) == {placed: 11.1, guessed: None}


@pytest.mark.usefixtures("known_nodes")
def test_upload_replies_suggest_relays_at_each_saved_position(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    node(connection, 0x0400001A, PHONE[0] + 0.2)
    connection.execute("UPDATE node_current SET short_name = 'Near' WHERE node_id = ?", (NEAR,))
    nearby = measurement(1, sender_node_id=SENDER, latitude=PHONE[0], hop_limit=1)
    reply = upload(
        client,
        nearby,
        measurement(2, latitude=PHONE[0] + 5),
        measurement(3, relay_byte=None),
        direct(4, SENDER),
    )

    assert heard_in(reply) == [
        (1, None, "unknown"),
        (2, None, "unknown"),
        (3, None, "unknown"),
        (4, SENDER, "direct"),
    ]
    candidates = reply["heard"][0]["candidates"]
    assert [c["node_id"] for c in candidates] == [NEAR, LINKED_TO_SENDER, LINKED_TO_GATEWAY]
    assert candidates[0]["short_name"] == "Near"
    assert [c["km"] for c in candidates] == [10.9, 11.2, 11.4]
    # 5° north, nearest first.
    assert [c["node_id"] for c in reply["heard"][1]["candidates"]] == [
        LINKED_TO_GATEWAY,
        LINKED_TO_SENDER,
        NEAR,
    ]
    assert [h["candidates"] for h in reply["heard"][2:]] == [[], []]
    assert reply["nodes"] == []

    # A retry reads the saved fix even if the phone now sends another one.
    retried = upload(client, {**nearby, "latitude": PHONE[0] + 5})
    assert retried["already_saved"] == 1
    assert retried["heard"] == reply["heard"][:1]


@pytest.mark.usefixtures("known_nodes")
def test_upload_relay_hints_exclude_each_packets_sender_and_receiver(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    sender, receiver, fourth = 0x0800001A, 0x0900001A, 0x0A00001A
    node(connection, sender, PHONE[0] + 0.0985)
    node(connection, receiver, PHONE[0] + 0.0995)
    node(connection, fourth, PHONE[0] + 0.2)
    on_channel(connection, sender, receiver, fourth)
    reply = upload(
        client,
        measurement(1, sender_node_id=sender, latitude=PHONE[0], hop_limit=1),
        measurement(2, sender_node_id=NEAR, latitude=PHONE[0], hop_limit=1),
        session={**SESSION, "receiver_node_id": receiver},
    )

    assert heard_in(reply) == [(1, None, "unknown"), (2, None, "unknown")]
    assert [[c["node_id"] for c in row["candidates"]] for row in reply["heard"]] == [
        [NEAR, LINKED_TO_SENDER, LINKED_TO_GATEWAY],
        [sender, LINKED_TO_SENDER, LINKED_TO_GATEWAY],
    ]


RELAY, OTHER_RELAY, THIRD_RELAY = 0x05_00_00_1A, 0x06_00_00_1A, 0x07_00_00_1A


def heard_in(reply: dict[str, Any]) -> list[tuple[int, int | None, str]]:
    """(seq, node, how) of each measurement in an upload's reply."""
    return [(heard["seq"], heard["node_id"], heard["how"]) for heard in reply["heard"]]


def links(connection: sqlite3.Connection) -> list[tuple[int, int]]:
    """(seq, node) of each measurement named by survey receptions."""
    rows = connection.execute(
        """
        SELECT seq, heard_node_id FROM coverage_measurement
        WHERE heard_how = 'survey_link' ORDER BY seq
        """
    ).fetchall()
    return [(int(row[0]), int(row[1])) for row in rows]


def test_a_relay_the_survey_node_heard_directly_names_its_relayed_packets(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    at = now_ms() - DAY_MS
    # A packet relayed by a node sending 1A, before any evidence: unknown.
    relayed = measurement(1, relay_byte=0x1A, heard_at_ms=at)
    assert heard_in(upload(client, relayed)) == [(1, None, "unknown")]
    assert links(connection) == []
    # RELAY, unknown to MQTT, heard directly 5 km away ten minutes later names it.
    upload(client, direct(2, RELAY, heard_at_ms=at + 600_000, latitude=41.965))
    assert links(connection) == [(1, RELAY)]
    detail = fine_cell_detail(client, 41.91974, 1.569995)
    assert [(n["node_id"], n["how"]) for n in detail["heard_nodes"]] == [(RELAY, "survey_link")]
    # The first batch sent again reads it, with the name SigSleuth knows.
    node(connection, RELAY, PHONE[0])
    connection.execute("UPDATE node_current SET short_name = 'RL' WHERE node_id = ?", (RELAY,))
    reply = upload(client, relayed)
    assert heard_in(reply) == [(1, RELAY, "survey_link")]
    assert reply["nodes"] == [{"node_id": RELAY, "long_name": None, "short_name": "RL"}]
    # Another node sending 1A, unknown to MQTT, heard 50 days earlier beside
    # the phone: RELAY, now known there, still outscores it.
    upload(client, direct(3, OTHER_RELAY, heard_at_ms=at - 50 * DAY_MS))
    assert links(connection) == [(1, RELAY)]


def test_the_reply_says_where_and_when_a_survey_links_relay_was_heard(client: TestClient) -> None:
    at = now_ms() - 10 * DAY_MS
    minute = 60_000
    # Another survey node heard a node ending in 2B 12 km away, three days
    # after the packet it relayed, with no RSSI recorded.
    other_node = {**SESSION, "id": "other-node", "receiver_node_id": 0x0E0E0E6F}
    upload(
        client,
        direct(1, 0x0500002B, heard_at_ms=at + 3 * DAY_MS, latitude=42.0277, rx_rssi=None),
        session=other_node,
    )
    reply = upload(
        client,
        # This survey node heard RELAY beside the phone 50 minutes before,
        # then 5 km away 40 minutes before at -97 dBm: the closest in time
        # within 30 km is shown, not the one 35 km away 10 minutes before.
        direct(1, RELAY, heard_at_ms=at - 50 * minute),
        direct(2, RELAY, heard_at_ms=at - 40 * minute, latitude=41.965, rx_rssi=-97),
        direct(6, RELAY, heard_at_ms=at - 10 * minute, latitude=42.2345),
        measurement(3, relay_byte=0x1A, heard_at_ms=at),
        measurement(4, relay_byte=0x2B, heard_at_ms=at),
        measurement(5, relay_byte=0x3C, heard_at_ms=at),
    )

    evidence = {
        h["seq"]: (h["how"], h["link_km"], h["link_offset_ms"], h["link_mine"], h["link_rssi"])
        for h in reply["heard"]
    }
    assert evidence == {
        1: ("direct", None, None, None, None),
        2: ("direct", None, None, None, None),
        3: ("survey_link", 5.0, -40 * minute, True, -97),
        4: ("survey_link", 12.0, 3 * DAY_MS, False, None),
        5: ("unknown", None, None, None, None),
        6: ("direct", None, None, None, None),
    }
    # Diagnostics' survey checks read the same receptions.
    checks = "/api/v1/diagnostics/survey-checks"
    linked = [
        c["measurement_id"]
        for c in client.get(checks).json()["checks"]
        if c["upload_how"] == "survey_link"
    ]
    hours = [
        (node["node_id"], node["hours"])
        for id_ in linked
        for node in client.get(f"{checks}/{id_}").json()["survey_link"]
    ]
    assert sorted(hours) == [(RELAY, -0.67), (0x0500002B, 72.0)]


@pytest.mark.usefixtures("known_nodes")
def test_mqtt_evidence_outweighs_a_node_only_a_survey_heard(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    # RELAY, unknown to MQTT, was heard directly 5 km away before the
    # relayed packet came in: a fair rival for a node linked with the sender.
    upload(client, direct(100, RELAY, latitude=PHONE[0] + 0.045))
    assert heard(client, connection, hop_start=2, hop_limit=1)[:2] == (None, "unknown")
    # A router linked with the sender wins.
    connection.execute(
        "UPDATE node_current SET role = 'ROUTER' WHERE node_id = ?", (LINKED_TO_SENDER,)
    )
    assert heard(client, connection, hop_start=2, hop_limit=1)[:2] == (
        LINKED_TO_SENDER,
        "sender_link",
    )


def test_survey_links_need_the_same_settings_and_area_from_any_survey_node(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    at = now_ms() - DAY_MS
    by_other_node, by_other_network, far, itself = 0x0500002B, 0x0500003C, 0x0500004D, 0x0500005E
    by_unrounded, by_other_slot = 0x0500007A, 0x0500008B
    other_receiver = 0x0E0E0E6F
    other_node = {**SESSION, "id": "other-node", "receiver_node_id": other_receiver}
    other_network = {**SESSION, "id": "other-network", "spreading_factor": 11}
    # An app that sends SESSION's frequency unrounded is on its network; one
    # a slot away is not.
    unrounded = {**SESSION, "id": "unrounded", "frequency_mhz": 869.6187}
    other_slot = {**SESSION, "id": "other-slot", "frequency_mhz": 869.431}
    upload(client, direct(1, by_other_node, heard_at_ms=at), session=other_node)
    upload(client, direct(1, by_other_network, heard_at_ms=at), session=other_network)
    upload(client, direct(1, by_unrounded, heard_at_ms=at), session=unrounded)
    upload(client, direct(1, by_other_slot, heard_at_ms=at), session=other_slot)
    upload(
        client,
        direct(1, far, heard_at_ms=at, latitude=42.4),
        direct(2, itself, heard_at_ms=at),
        # This survey node heard the other one, which never records its own
        # rebroadcast.
        direct(8, other_receiver, heard_at_ms=at, latitude=41.6),
    )

    def relayed(seq: int, relay: int, **fields: Any) -> dict[str, Any]:
        return measurement(seq, relay_byte=relay & 0xFF, heard_at_ms=at, **fields)

    upload(
        client,
        # Another survey node's direct reception counts.
        relayed(3, by_other_node),
        relayed(4, by_other_network),
        # 53 km from far's reception, then beside it.
        relayed(5, far),
        relayed(6, far, latitude=42.39),
        # A node never relays its own packet.
        relayed(7, itself, sender_node_id=itself),
        relayed(9, by_unrounded),
        relayed(10, by_other_slot),
    )
    upload(client, relayed(3, other_receiver, latitude=41.6), session=other_node)
    assert links(connection) == [(3, by_other_node), (6, far), (9, by_unrounded)]


def test_later_direct_receptions_rescore_across_networks(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    # A session without a frequency is on the network of both slots, which
    # are not on each other's.
    at = now_ms() - DAY_MS
    any_slot = {**SESSION, "id": "any-slot", "receiver_node_id": 0x0E0E0E01}
    any_slot["frequency_mhz"] = None
    other_slot = {**SESSION, "id": "other-slot", "receiver_node_id": 0x0E0E0E02}
    other_slot["frequency_mhz"] = 869.431
    upload(client, measurement(1, heard_at_ms=at), session=any_slot)
    upload(client, direct(1, OTHER_RELAY, heard_at_ms=at), session=other_slot)
    assert links(connection) == [(1, OTHER_RELAY)]
    # RELAY heard on SESSION's slot leaves it to chance.
    upload(client, direct(1, RELAY, heard_at_ms=at))
    assert links(connection) == []


def test_only_recent_or_unnamed_measurements_are_rescored(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    now = now_ms()
    upload(
        client,
        measurement(1, relay_byte=0x1A, heard_at_ms=now - 2 * DAY_MS),
        measurement(2, relay_byte=0x1A, heard_at_ms=now - 10 * DAY_MS),
        measurement(3, relay_byte=0x1A, heard_at_ms=now - 10 * DAY_MS),
    )
    upload(client, measurement(4, relay_byte=0x1A, heard_at_ms=now - 13.5 * DAY_MS), session=LATER)
    connection.execute(
        "UPDATE coverage_measurement SET heard_node_id = ?, heard_how = 'near_link' WHERE seq = 3",
        (THIRD_RELAY,),
    )
    # MQTT history reaches back 14 days.
    start = now - 14 * DAY_MS
    connection.execute(
        "INSERT INTO node_activity_hour VALUES (?, ?, 1, 1, 1, ?)",
        (start - start % HOUR_MS, THIRD_RELAY, start),
    )
    upload(client, direct(5, RELAY, heard_at_ms=now - 5 * DAY_MS), session=LATER)
    # Older than a week, a name upload gave stays: the links that named it
    # may be gone.
    assert links(connection) == [(1, RELAY), (2, RELAY)]
    (how,) = connection.execute("SELECT heard_how FROM coverage_measurement WHERE seq = 3")
    assert tuple(how) == ("near_link",)


@pytest.mark.parametrize(("retention_days", "named"), [(0, [1, 2, 3]), (10, [3])])
def test_rescoring_reads_only_what_retention_keeps(
    path: Path, connection: sqlite3.Connection, retention_days: int, named: list[int]
) -> None:
    now = now_ms()
    app = create_app(Settings(path, upload_password="survey", retention_days=retention_days))
    with TestClient(app, headers={"Authorization": "Basic cGhvbmU6c3VydmV5"}) as client:
        upload(
            client,
            measurement(1, relay_byte=0x1A, heard_at_ms=now - 20 * DAY_MS),
            measurement(2, relay_byte=0x1A, heard_at_ms=now - 5 * DAY_MS),
            measurement(3, relay_byte=0x1A, heard_at_ms=now - 2 * DAY_MS),
        )
        connection.execute(
            "UPDATE coverage_measurement SET heard_node_id = ?, heard_how = 'near_link'"
            " WHERE seq = 2",
            (THIRD_RELAY,),
        )
        start = now - 30 * DAY_MS
        connection.execute(
            "INSERT INTO node_activity_hour VALUES (?, ?, 1, 1, 1, ?)",
            (start - start % HOUR_MS, THIRD_RELAY, start),
        )
        upload(client, direct(4, RELAY, heard_at_ms=now - 10 * DAY_MS), session=LATER)
    # Kept for ever, every row's links are; kept 10 days, only the last 3
    # days' rows have their week of links, and older unnamed ones are past
    # the 9 days MQTT history keeps whole.
    assert links(connection) == [(seq, RELAY) for seq in named]


def test_a_resent_batch_rescores_what_a_failed_upload_missed(
    client: TestClient, connection: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = now_ms() - DAY_MS
    upload(client, measurement(1, relay_byte=0x1A, heard_at_ms=at))
    batch = direct(2, RELAY, heard_at_ms=at)

    def busy(*_: Any, **__: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(coverage, "rescore_recent", busy)
        failed = client.post(
            "/api/v1/coverage/uploads", json={"session": SESSION, "measurements": [batch]}
        )
    assert failed.status_code == 503
    assert links(connection) == []

    assert upload(client, batch)["already_saved"] == 1
    assert links(connection) == [(1, RELAY)]


def saved_seqs(connection: sqlite3.Connection) -> list[int]:
    return [int(row[0]) for row in connection.execute("SELECT seq FROM coverage_measurement")]


def test_a_session_keeps_three_measurements_per_cell_and_relay_byte(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    batch = [measurement(seq) for seq in range(1, 5)]
    assert upload(client, *batch)["skipped"] == {"cell_cap": 1}
    # Each other relay byte, cell and session has its own three.
    others = [measurement(5, relay_byte=27), measurement(6, latitude=41.93)]
    assert upload(client, *others)["saved"] == 2
    assert upload(client, measurement(1), session=LATER)["saved"] == 1
    # A retry gets the same answer.
    retried = upload(client, *batch)
    assert (retried["saved"], retried["already_saved"], retried["skipped"]) == (
        0,
        3,
        {"cell_cap": 1},
    )
    assert sorted(saved_seqs(connection)) == [1, 1, 2, 3, 5, 6]


def test_a_seq_repeated_in_a_batch_takes_no_place_in_its_cell(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    at = now_ms() - DAY_MS
    batch = [measurement(seq, heard_at_ms=at) for seq in (1, 1, 2, 3, 4, 4)]
    reply = upload(client, *batch)

    assert (reply["saved"], reply["already_saved"], reply["skipped"]) == (3, 1, {"cell_cap": 2})
    assert sorted(saved_seqs(connection)) == [1, 2, 3]
    # A repeated relayed copy goes with its first when a direct one replaces it.
    copies = [measurement(seq, heard_at_ms=at) for seq in (1, 2, 3, 3)]
    reply = upload(client, *copies, direct(5, RELAY, heard_at_ms=at), session=LATER)
    assert (reply["saved"], reply["skipped"]) == (3, {"cell_cap": 2})


@pytest.mark.parametrize("later", [False, True])
def test_a_direct_reception_replaces_the_newest_relayed_one_in_a_full_cell(
    client: TestClient, connection: sqlite3.Connection, later: bool
) -> None:
    at = now_ms() - DAY_MS
    relayed = [measurement(seq, relay_byte=0x1A, heard_at_ms=at) for seq in (1, 2, 3)]
    heard = direct(4, RELAY, heard_at_ms=at)
    batches = [relayed, [heard]] if later else [[*relayed, heard]]
    replies = [upload(client, *batch) for batch in batches]

    assert sum(reply["skipped"].get("cell_cap", 0) for reply in replies) == (0 if later else 1)
    assert sorted(saved_seqs(connection)) == [1, 2, 4]
    # It names the relayed ones left.
    assert links(connection) == [(1, RELAY), (2, RELAY)]
    for batch in batches:
        assert upload(client, *batch)["saved"] == 0
    assert sorted(saved_seqs(connection)) == [1, 2, 4]


def test_a_full_cell_of_direct_receptions_keeps_them(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    upload(client, *(direct(seq, RELAY) for seq in (1, 2, 3)))
    assert upload(client, direct(4, RELAY))["skipped"] == {"cell_cap": 1}
    assert sorted(saved_seqs(connection)) == [1, 2, 3]


def test_rederive_keeps_survey_links(client: TestClient, connection: sqlite3.Connection) -> None:
    at = now_ms() - DAY_MS
    upload(
        client, measurement(1, relay_byte=0x1A, heard_at_ms=at), direct(2, RELAY, heard_at_ms=at)
    )
    recreate_derived(connection)
    assert rederive(connection, lambda: False)

    assert links(connection) == [(1, RELAY)]


def test_a_muted_node_is_never_the_survey_link(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    at = now_ms() - DAY_MS
    node(connection, RELAY)
    connection.execute("UPDATE node_current SET role = 'CLIENT_MUTE' WHERE node_id = ?", (RELAY,))
    upload(
        client,
        direct(1, RELAY, heard_at_ms=at),
        measurement(2, relay_byte=0x1A, heard_at_ms=at),
    )
    assert links(connection) == []
    # Another node ending in 1A, heard 5 km away, is the only one left.
    upload(client, direct(3, OTHER_RELAY, heard_at_ms=at, latitude=41.965))
    assert links(connection) == [(2, OTHER_RELAY)]


OPTED_OUT, UNDECODED = 0x0E0E0E01, 0x0E0E0E02


def opt_outs(connection: sqlite3.Connection) -> list[int]:
    return [int(row[0]) for row in connection.execute("SELECT node_id FROM node_opt_out")]


def unknown_relays(detail: dict[str, Any]) -> list[tuple[int | None, int]]:
    return [(relay["relay_byte"], relay["measurements"]) for relay in detail["unknown_relays"]]


def test_a_node_that_turns_ok_to_mqtt_off_reads_as_an_unknown_relay(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    now = now_ms()
    upload(
        client,
        direct(1, OPTED_OUT, ok_to_mqtt=True, heard_at_ms=now - 2 * DAY_MS),
        direct(2, OPTED_OUT, ok_to_mqtt=False, heard_at_ms=now - DAY_MS),
        # No survey decoded its packets: named.
        direct(3, UNDECODED, heard_at_ms=now - DAY_MS),
    )

    # Its newest bit is off: all its measurements colour the cell, earlier
    # ones too, as an unknown relay's with its byte, and nothing names it.
    cells = client.get("/api/v1/coverage/cells", params={**AREA, "zoom": 6}).json()["cells"]
    assert [(cell["measurements"], cell["nodes"]) for cell in cells] == [(3, 2)]
    assert cell_measurements(client, node=OPTED_OUT) == 0
    assert client.get("/api/v1/coverage/extent", params={"node": OPTED_OUT}).json() is None
    detail = fine_cell_detail(client, *PHONE)
    assert [n["node_id"] for n in detail["heard_nodes"]] == [UNDECODED]
    assert unknown_relays(detail) == [(OPTED_OUT & 0xFF, 2)]
    assert "opted_out" not in detail

    # Turned back on, it is named again; an older upload arriving later does
    # not override the newest bit.
    upload(client, direct(4, OPTED_OUT, ok_to_mqtt=True, heard_at_ms=now - 60_000), session=LATER)
    upload(
        client, direct(5, OPTED_OUT, ok_to_mqtt=False, heard_at_ms=now - 3 * DAY_MS), session=LATER
    )
    assert opt_outs(connection) == []
    assert cell_measurements(client, node=OPTED_OUT) == 4
    assert unknown_relays(fine_cell_detail(client, *PHONE)) == []


def test_skipped_measurements_still_tell_the_senders_bit(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    close, unplaced, old, ahead = 0x0E0E0E11, 0x0E0E0E12, 0x0E0E0E13, 0x0E0E0E14
    now = now_ms()
    reply = upload(
        client,
        # Relayed packets heard beside the relay, and one without a fix.
        measurement(1, sender_node_id=close, ok_to_mqtt=False, rx_rssi=-50),
        measurement(2, sender_node_id=unplaced, ok_to_mqtt=False, latitude=None),
        # Times that cannot be trusted to be the newest bit.
        measurement(3, sender_node_id=old, ok_to_mqtt=False, heard_at_ms=now - 100 * DAY_MS),
        measurement(4, sender_node_id=ahead, ok_to_mqtt=False, heard_at_ms=now + DAY_MS),
    )

    assert (reply["saved"], reply["last_seq"], reply["heard"]) == (0, 4, [])
    assert set(reply["skipped"]) == {"too_close", "no_position", "too_old", "in_future"}
    assert sorted(opt_outs(connection)) == [close, unplaced]
    # Nothing saved, so no session keeps the surveyor's radio.
    assert connection.execute("SELECT count(*) FROM coverage_session").fetchone()[0] == 0


def test_relayed_packets_follow_the_relays_own_bit(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    at = now_ms() - DAY_MS
    upload(
        client,
        direct(1, OPTED_OUT, ok_to_mqtt=False, heard_at_ms=at),
        # OPTED_OUT's packet relayed by RELAY, heard directly a minute later.
        measurement(2, sender_node_id=OPTED_OUT, ok_to_mqtt=False, heard_at_ms=at),
        direct(3, RELAY, ok_to_mqtt=True, heard_at_ms=at + 60_000),
    )
    assert links(connection) == [(2, RELAY)]
    assert cell_measurements(client, node=RELAY) == 2

    # RELAY turns it off: the link still names it, and its measurements join
    # the unknown relay with its byte, in the phone's reply too.
    reply = upload(client, direct(4, RELAY, ok_to_mqtt=False, heard_at_ms=at + 120_000))
    assert links(connection) == [(2, RELAY)]
    assert heard_in(reply) == [(4, None, "unknown")]
    reply = upload(client, measurement(2, sender_node_id=OPTED_OUT, heard_at_ms=at))
    assert heard_in(reply) == [(2, None, "unknown")]
    assert sorted(opt_outs(connection)) == [RELAY, OPTED_OUT]
    detail = fine_cell_detail(client, *PHONE)
    assert detail["heard_nodes"] == []
    assert unknown_relays(detail) == [(0x1A, 3), (0x01, 1)]


@pytest.mark.usefixtures("known_nodes")
def test_an_opted_out_node_is_not_suggested_as_a_cells_relay(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    heard(client, connection)
    connection.execute("INSERT INTO node_opt_out (node_id) VALUES (?)", (NEAR,))

    relays = fine_cell_detail(client, *PHONE)["unknown_relays"]

    assert [[c["node_id"] for c in relay["candidates"]] for relay in relays] == [
        [LINKED_TO_SENDER, LINKED_TO_GATEWAY]
    ]
    reply = upload(client, measurement(1))
    assert [c["node_id"] for c in reply["heard"][0]["candidates"]] == [
        LINKED_TO_SENDER,
        LINKED_TO_GATEWAY,
    ]


def test_retention_and_rederive_refill_opt_outs(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    now = datetime.now(UTC)
    old = int((now - timedelta(days=13)).timestamp() * 1000)
    upload(
        client,
        direct(1, OPTED_OUT, ok_to_mqtt=False),
        direct(2, UNDECODED, ok_to_mqtt=False, heard_at_ms=old),
        direct(3, UNDECODED),
    )
    assert sorted(opt_outs(connection)) == [OPTED_OUT, UNDECODED]

    # The bit outlives its measurement while the node is still surveyed.
    apply_retention(connection, retention_days=7, now=now)
    assert sorted(opt_outs(connection)) == [OPTED_OUT, UNDECODED]

    recreate_derived(connection)
    assert opt_outs(connection) == []
    assert rederive(connection, lambda: False)
    assert sorted(opt_outs(connection)) == [OPTED_OUT, UNDECODED]


def test_retention_drops_a_bit_told_only_by_skipped_measurements(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    now = datetime.now(UTC)
    at = int((now - timedelta(days=3)).timestamp() * 1000)
    upload(
        client,
        measurement(1, sender_node_id=OPTED_OUT, ok_to_mqtt=False, rx_rssi=-50, heard_at_ms=at),
    )
    assert opt_outs(connection) == [OPTED_OUT]

    # No current node and no kept measurement: the bit goes once it is older
    # than measurements are kept, as upload takes a skipped one's until then.
    apply_retention(connection, retention_days=2, coverage_retention_days=7, now=now)
    apply_retention(connection, retention_days=2, coverage_retention_days=0, now=now)
    assert opt_outs(connection) == [OPTED_OUT]
    apply_retention(connection, retention_days=2, now=now)
    assert opt_outs(connection) == []
    assert connection.execute("SELECT count(*) FROM node_reported").fetchone()[0] == 0


def test_retention_keeps_the_bit_of_a_relay_heard_in_a_kept_measurement(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    now = datetime.now(UTC)
    told_at = int((now - timedelta(days=5)).timestamp() * 1000)
    relayed_at = int((now - timedelta(days=1)).timestamp() * 1000)
    upload(
        client,
        measurement(
            1, sender_node_id=OPTED_OUT, ok_to_mqtt=False, rx_rssi=-50, heard_at_ms=told_at
        ),
        measurement(2, heard_at_ms=relayed_at),
    )
    connection.execute(
        "UPDATE coverage_measurement SET heard_node_id = ?, heard_how = 'near_link'", (OPTED_OUT,)
    )

    apply_retention(connection, retention_days=2, coverage_retention_days=3, now=now)
    assert opt_outs(connection) == [OPTED_OUT]


@pytest.mark.usefixtures("known_nodes")
def test_the_nodes_heard_in_view_most_cells_first(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    connection.execute(
        "UPDATE node_current SET long_name = 'Hill' WHERE node_id = ?", (LINKED_TO_SENDER,)
    )
    # LINKED_TO_SENDER relayed in two cells, SENDER was heard twice in one,
    # UNDECODED once; one far away, out of view.
    heard(client, connection, hop_start=2, hop_limit=1)
    heard(client, connection, hop_start=2, hop_limit=1, latitude=PHONE[0] + 0.003)
    for _ in range(2):
        heard(client, connection, hop_start=3, hop_limit=3, relay_byte=SENDER & 0xFF)
    heard(client, connection, hop_start=3, hop_limit=3, relay_byte=SENDER & 0xFF, latitude=42.2)
    # A missing byte cannot suggest a relay; an opted-out node reads as unknown.
    heard(client, connection, relay_byte=None)
    upload(client, direct(7, UNDECODED), direct(8, OPTED_OUT, ok_to_mqtt=False))
    view = {**AREA, "north": 42.0}

    found = client.get("/api/v1/coverage/nodes", params=view).json()

    assert [
        (n["node_id"], n["long_name"], n["cells"], n["measurements"], n["average_margin"])
        for n in found["nodes"]
    ] == [
        (LINKED_TO_SENDER, "Hill", 2, 2, 20.2),
        (SENDER, None, 1, 2, 20.2),
        (UNDECODED, None, 1, 1, 20.2),
    ]
    assert (found["unknown"], found["truncated"]) == (1, False)
    assert found["unknown_extent"]["south"] <= PHONE[0] <= found["unknown_extent"]["north"]
    assert OPTED_OUT not in {n["node_id"] for n in found["nodes"]}
    # The channel filter applies as for cells; SF7 surveys are not LongFast.
    assert client.get("/api/v1/coverage/nodes", params={**view, "channel": "LongFast"}).json() == {
        "nodes": [],
        "unknown": 0,
        "unknown_extent": None,
        "truncated": False,
    }
    assert client.get("/api/v1/coverage/nodes", params={**view, "west": 3}).status_code == 400


def test_a_0_relay_byte_is_a_missing_one(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    upload(client, measurement(1, relay_byte=0), measurement(2, relay_byte=None))
    saved = connection.execute("SELECT relay_byte FROM coverage_measurement")
    assert [row[0] for row in saved] == [None, None]

    # Saved as 0 by an older server: still one relay without a byte.
    connection.execute("UPDATE coverage_measurement SET relay_byte = 0 WHERE seq = 2")
    assert unknown_relays(fine_cell_detail(client, *PHONE)) == [(None, 2)]


def test_unknown_relay_extent_matches_the_count_in_view(client: TestClient) -> None:
    upload(
        client,
        measurement(1, latitude=41.8, longitude=1.4, relay_byte=0x91),
        measurement(2, latitude=41.95, longitude=1.8, relay_byte=0x92),
        measurement(3, latitude=41.6, longitude=1.1, relay_byte=None),
        measurement(4, latitude=41.99, longitude=1.95, relay_byte=0),
        measurement(5, latitude=42.2, longitude=1.9, relay_byte=0x93),
        direct(6, SENDER, latitude=41.7, longitude=1.2),
        direct(7, SENDER, latitude=41.8, longitude=1.4),
    )

    result = client.get("/api/v1/coverage/nodes", params={**AREA, "north": 42}).json()

    assert result["unknown"] == 2
    extent = result["unknown_extent"]
    assert 1.39 < extent["west"] <= 1.4
    assert 1.8 < extent["east"] < 1.81
    assert 41.79 < extent["south"] <= 41.8
    assert 41.95 < extent["north"] < 41.96

    filtered = client.get(
        "/api/v1/coverage/cells", params={**AREA, "north": 42, "zoom": 12, "unknown": True}
    ).json()
    assert len(filtered["cells"]) == 2
    assert sum(cell["measurements"] for cell in filtered["cells"]) == 2
    assert all(cell["nodes"] == 1 for cell in filtered["cells"])
    x, y = fine_cell(41.8, 1.4)
    detail = client.get(f"/api/v1/coverage/cells/17/{x}/{y}?unknown=true").json()
    assert detail["measurements"] == 1
    assert detail["heard_nodes"] == []
    assert unknown_relays(detail) == [(0x91, 1)]


def test_an_upload_named_by_a_near_link_names_the_partner_and_its_km(
    client: TestClient, connection: sqlite3.Connection
) -> None:
    router, partner = 0x06_00_00_1A, 0x0D000001
    node(connection, router)
    connection.execute("UPDATE node_current SET role = 'ROUTER' WHERE node_id = ?", (router,))
    on_channel(connection, router)
    node(connection, partner, PHONE[0] + 0.05)
    connection.execute("UPDATE node_current SET long_name = 'Hill' WHERE node_id = ?", (partner,))
    link_hour(connection, router, partner, now_ms() - 2 * 3_600_000, observations=10)

    reply = upload(
        client,
        measurement(
            1, sender_node_id=SENDER, latitude=PHONE[0], hop_start=4, hop_limit=1, relay_byte=0x1A
        ),
    )

    (answer,) = reply["heard"]
    assert (answer["node_id"], answer["how"]) == (router, "near_link")
    assert (answer["near_node_id"], answer["near_km"]) == (partner, 5.6)
    assert {"node_id": partner, "long_name": "Hill"}.items() <= next(
        n for n in reply["nodes"] if n["node_id"] == partner
    ).items()


def test_near_links_read_for_several_hours_count_each_copys_week(
    connection: sqlite3.Connection,
) -> None:
    partner, hour = 0x0D000001, 3_600_000
    node(connection, NEAR)
    node(connection, partner, PHONE[0] + 0.05)
    now = now_ms()
    for before, observations in ((2, 1), (5, 10), (30, 100)):
        link_hour(connection, NEAR, partner, now - before * hour, observations=observations)
    earlier = now - 3 * hour

    both = near_links(connection, {NEAR}, [PHONE], [earlier, now])[NEAR][partner]

    for at in (earlier, now):
        start = at - at % hour
        alone = near_links(connection, {NEAR}, [PHONE], [at])[NEAR][partner]
        assert both.observations(start - NEAR_MS, start) == alone.observations(
            start - NEAR_MS, start
        )
    assert both.observations(earlier - earlier % hour - NEAR_MS, earlier - earlier % hour) == 110


def test_a_moved_candidates_links_from_before_its_move_are_no_near_links(
    connection: sqlite3.Connection,
) -> None:
    partner, hour = 0x0D000001, 3_600_000
    node(connection, NEAR)
    node(connection, partner, PHONE[0] + 0.05)
    now = now_ms()
    link_hour(connection, NEAR, partner, now - 30 * hour, observations=100)
    link_hour(connection, NEAR, partner, now - 2 * hour, observations=1)
    moved = now - 10 * hour
    connection.execute("UPDATE node_current SET moved_at = ? WHERE node_id = ?", (moved, NEAR))

    found = near_links(connection, {NEAR}, [PHONE], [now])[NEAR][partner]

    assert found.observations(0, now) == 1


def test_near_links_read_both_ways_and_leave_out_doubtful_moved_and_opted_out_nodes(
    connection: sqlite3.Connection,
) -> None:
    hears, heard_by, doubtful, moved, hidden, far, unmeasured = range(0x0D000001, 0x0D000008)
    node(connection, NEAR)
    for partner in (hears, heard_by, doubtful, moved, hidden, unmeasured):
        node(connection, partner, PHONE[0] + 0.05)
    node(connection, far, PHONE[0] + 0.5)
    insert_row(connection, "node_doubtful", node_id=doubtful, partners=3, median_km=200.0)
    connection.execute("UPDATE node_current SET moved_at = ? WHERE node_id = ?", (now_ms(), moved))
    insert_row(connection, "node_opt_out", node_id=hidden)
    before = now_ms() - 2 * 3_600_000
    link_hour(connection, NEAR, heard_by, before)
    link_hour(connection, hears, NEAR, before)
    for partner in (doubtful, moved, hidden, far):
        link_hour(connection, NEAR, partner, before)
    link_hour(connection, NEAR, unmeasured, before, link_kind="traceroute", observations=5)

    found = near_links(connection, {NEAR}, [PHONE], [now_ms()])

    assert set(found[NEAR]) == {hears, heard_by}
