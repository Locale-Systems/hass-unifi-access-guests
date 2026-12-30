"""End to end: a real calendar entity, the coordinator, a fake controller."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.components.calendar import CalendarEvent
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.unifi_access_guests.sync import parse_marker

from .conftest import FakeAccess, FakeCalendar

VISITS = "sensor.guests_visits"
NOW = datetime(2026, 11, 2, 9, 0, tzinfo=dt_util.UTC)


def event(summary: str, start: datetime, hours: float = 2, *, uid: str,
          description: str | None = None, recurrence_id: str | None = None) -> CalendarEvent:
    return CalendarEvent(start=start, end=start + timedelta(hours=hours), summary=summary,
                         description=description, uid=uid, recurrence_id=recurrence_id)


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def resync(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


@pytest.fixture(autouse=True)
def frozen(freezer: FrozenDateTimeFactory) -> FrozenDateTimeFactory:
    freezer.move_to(NOW)
    return freezer


async def test_event_becomes_visitor_with_pin(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    start = NOW + timedelta(days=1)
    calendar.events = [event("Jane Doe", start, uid="e1", description="<p>PIN: 4821</p>")]
    await setup(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    [(vid, visitor)] = access.visitors.items()
    assert visitor["first_name"] == "Jane"
    assert visitor["last_name"] == "Doe"
    assert visitor["start_time"] == int(start.timestamp())
    assert visitor["end_time"] == int((start + timedelta(hours=2)).timestamp())
    assert access.sent_resources[vid] == [
        {"id": "door-front", "type": "door"},
        {"id": "door-gate", "type": "door"},
    ]
    # The controller reads the doors back as a door group made for the
    # visitor; that must not look like a change on the next pass (see
    # test_second_pass_changes_nothing).
    assert [r["type"] for r in visitor["resources"]] == ["door_group"]
    assert parse_marker(visitor["remarks"]).entry_id == config_entry.entry_id
    assert access.pins == {vid: "4821"}

    state = hass.states.get(VISITS)
    assert state.state == "1"
    [visit] = state.attributes["visits"]
    assert visit["name"] == "Jane Doe"
    assert visit["has_pin"] is True
    assert "4821" not in str(state.attributes)


async def test_second_pass_changes_nothing(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1",
                             description="PIN: 4821")]
    await setup(hass, config_entry)
    access.calls.clear()
    await resync(hass, config_entry)
    assert [c[0] for c in access.calls] == ["GET"]  # just the visitor list
    assert hass.states.get(VISITS).state == "1"


async def test_moved_event_updates_and_removed_guest_is_cancelled(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    calendar.events = [
        event("Jane Doe", NOW + timedelta(days=1), uid="e1"),
        event("Sam Lee", NOW + timedelta(days=2), uid="e2", description="PIN: 7777"),
    ]
    await setup(hass, config_entry)
    ids = {v["first_name"]: k for k, v in access.visitors.items()}
    jane_group = access.visitors[ids["Jane"]]["resources"]
    groups_before = set(access.door_groups)

    moved = NOW + timedelta(days=3)
    calendar.events = [event("Jane Doe", moved, uid="e1")]
    access.calls.clear()
    await resync(hass, config_entry)

    # Jane: same visitor, moved, and no doors sent, so no new door group.
    jane = access.visitors[ids["Jane"]]
    assert jane["start_time"] == int(moved.timestamp())
    [jane_put] = [c for c in access.calls if c[:2] == ("PUT", f"visitors/{ids['Jane']}")]
    assert "resources" not in jane_put[2]
    assert jane["resources"] == jane_group
    # Sam: kept, cancelled, PIN freed; never deleted, so no group is orphaned.
    sam = access.visitors[ids["Sam"]]
    assert sam["status"] == "CANCELLED"
    assert ids["Sam"] not in access.pins
    assert set(access.door_groups) == groups_before
    assert hass.states.get(VISITS).state == "1"

    # A cancelled guest is history: the next pass leaves it alone.
    access.calls.clear()
    await resync(hass, config_entry)
    assert [c[:2] for c in access.calls] == [("GET", "visitors")]


async def test_failed_pin_removal_still_cancels(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    # Removing the PIN is best effort (the visitor may have none); the
    # cancel is what revokes access, so it must still happen.
    calendar.events = [event("Sam Lee", NOW + timedelta(days=2), uid="e2")]
    await setup(hass, config_entry)
    [sam_id] = access.visitors
    access.fail["DELETE pin_codes"] = "code"
    calendar.events = []
    await resync(hass, config_entry)
    assert access.visitors[sam_id]["status"] == "CANCELLED"
    assert hass.states.get(VISITS).attributes["errors"] == []


async def test_returning_guest_revives_the_cancelled_visitor(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    booking = event("Sam Lee", NOW + timedelta(days=2), uid="e2", description="PIN: 7777")
    calendar.events = [booking]
    await setup(hass, config_entry)
    [sam_id] = access.visitors
    calendar.events = []
    await resync(hass, config_entry)
    assert access.visitors[sam_id]["status"] == "CANCELLED"
    groups = set(access.door_groups)

    calendar.events = [booking]  # booked again
    await resync(hass, config_entry)
    assert list(access.visitors) == [sam_id]  # the same visitor
    assert access.visitors[sam_id]["status"] == "UPCOMING"
    assert access.pins == {sam_id: "7777"}
    assert set(access.door_groups) == groups  # no new group
    assert hass.states.get(VISITS).state == "1"


async def test_changed_doors_send_doors_and_drop_the_old_group(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1")]
    await setup(hass, config_entry)
    [(vid, visitor)] = access.visitors.items()
    [old_group] = [r["id"] for r in visitor["resources"]]

    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, "doors": ["door-gate"]}
    )
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert access.sent_resources[vid] == [{"id": "door-gate", "type": "door"}]
    [new_group] = [r["id"] for r in access.visitors[vid]["resources"]]
    assert new_group != old_group
    assert old_group not in access.door_groups and new_group in access.door_groups
    assert hass.states.get(VISITS).attributes["errors"] == []


async def test_old_group_delete_refused_notifies_without_reauth(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1")]
    await setup(hass, config_entry)
    [visitor] = access.visitors.values()
    [old_group] = [r["id"] for r in visitor["resources"]]
    access.fail[f"DELETE {old_group}"] = 401  # a token without every permission

    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, "doors": ["door-gate"]}
    )
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert hass.config_entries.flow.async_progress() == []  # no reauth
    [note] = notifications(hass).values()
    assert "remove its old door group" in note["message"]
    assert "every permission" in note["message"]
    assert hass.states.get(VISITS).state == "1"  # the visit itself synced


async def test_ended_visit_stays_on_the_controller(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry,
    frozen: FrozenDateTimeFactory,
) -> None:
    calendar.events = [event("Jane Doe", NOW + timedelta(hours=1), uid="e1")]
    await setup(hass, config_entry)
    frozen.move_to(NOW + timedelta(hours=4))
    await resync(hass, config_entry)
    assert len(access.visitors) == 1
    assert hass.states.get(VISITS).state == "0"


async def test_all_day_event_runs_local_midnight_to_midnight(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    await hass.config.async_set_time_zone("America/Los_Angeles")
    calendar.events = [
        CalendarEvent(start=date(2026, 11, 5), end=date(2026, 11, 7), summary="Ann Kim", uid="e1")
    ]
    await setup(hass, config_entry)
    [visitor] = access.visitors.values()
    tz = dt_util.get_time_zone("America/Los_Angeles")
    assert visitor["start_time"] == int(datetime(2026, 11, 5, tzinfo=tz).timestamp())
    assert visitor["end_time"] == int(datetime(2026, 11, 7, tzinfo=tz).timestamp())


@pytest.mark.parametrize("pin_field", ["never", "null"])
@pytest.mark.parametrize(
    ("revoked", "removal_fails"), [(False, False), (True, False), (True, True)]
)
async def test_recurring_event_is_one_visitor_that_rolls(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry,
    frozen: FrozenDateTimeFactory, revoked: bool, removal_fails: bool, pin_field: str,
) -> None:
    access.pin_field = pin_field
    first, second = NOW + timedelta(days=1), NOW + timedelta(days=8)
    calendar.events = [
        event("Cleaner", start, uid="r1", recurrence_id=f"occ{n}",
              description="NAME: Rosa Diaz\nPIN: 4821")
        for n, start in enumerate((first, second))
    ]
    await setup(hass, config_entry)
    [(vid, visitor)] = access.visitors.items()
    assert (visitor["first_name"], visitor["last_name"]) == ("Rosa", "Diaz")
    assert visitor["start_time"] == int(first.timestamp())
    assert access.pins == {vid: "4821"}
    [visit] = hass.states.get(VISITS).attributes["visits"]
    assert visit["later_occurrences"] == 1

    # After the first occurrence ends, the same visitor moves to the second
    # and its PIN is issued again: Access revokes credentials when a visit
    # ends, whether or not it has done so by the time of this pass.
    if revoked:
        access.pins.clear()
    if removal_fails:
        access.fail["DELETE pin_codes"] = "code"
    frozen.move_to(first + timedelta(hours=3))
    access.calls.clear()
    await resync(hass, config_entry)
    assert list(access.visitors) == [vid]
    assert access.visitors[vid]["start_time"] == int(second.timestamp())
    assert access.pins == {vid: "4821"}
    assert [c[:2] for c in access.calls] == [
        ("GET", "visitors"),
        ("PUT", f"visitors/{vid}"),
        # Nothing to remove when the controller shows it's already gone.
        *([] if revoked and pin_field == "null" else [("DELETE", f"visitors/{vid}/pin_codes")]),
        ("PUT", f"visitors/{vid}/pin_codes"),
    ]
    assert hass.states.get(VISITS).attributes["errors"] == []

    # Once: the next pass has nothing to do.
    access.calls.clear()
    await resync(hass, config_entry)
    assert [c[:2] for c in access.calls] == [("GET", "visitors")]


@pytest.mark.parametrize("lost", [True, False])
async def test_visitor_from_an_older_version_gets_its_pin_again_once(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry, lost: bool
) -> None:
    access.pin_field = "never"  # the marker alone must be enough
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1",
                             description="PIN: 4821")]
    await setup(hass, config_entry)
    [(vid, visitor)] = access.visitors.items()
    group = visitor["resources"]
    # As v0.1.0 left it: no ":pin1" in the marker, and perhaps no PIN.
    assert ":pin1]" in visitor["remarks"]
    visitor["remarks"] = visitor["remarks"].replace(":pin1]", "]")
    if lost:
        access.pins.clear()

    await resync(hass, config_entry)
    assert list(access.visitors) == [vid]
    assert access.pins == {vid: "4821"}
    assert visitor["resources"] == group

    access.calls.clear()
    await resync(hass, config_entry)
    assert [c[:2] for c in access.calls] == [("GET", "visitors")]


@pytest.mark.parametrize("pin_field", ["null", "omit"])
async def test_missing_pin_is_issued_again(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry,
    pin_field: str, caplog: pytest.LogCaptureFixture,
) -> None:
    access.pin_field = pin_field
    calendar.events = [
        event("Jane Doe", NOW + timedelta(days=1), uid="e1", description="PIN: 4821"),
        event("Sam Lee", NOW + timedelta(days=2), uid="e2", description="PIN: 7777"),
        event("No Pin", NOW + timedelta(days=2), uid="e3"),
    ]
    await setup(hass, config_entry)
    ids = {v["first_name"]: k for k, v in access.visitors.items()}
    assert access.pins == {ids["Jane"]: "4821", ids["Sam"]: "7777"}

    # Something on the controller drops Jane's PIN while her visit is upcoming.
    del access.pins[ids["Jane"]]
    access.calls.clear()
    await resync(hass, config_entry)
    assert access.pins == {ids["Jane"]: "4821", ids["Sam"]: "7777"}
    assert [c[:2] for c in access.calls] == [
        ("GET", "visitors"),
        ("PUT", f"visitors/{ids['Jane']}"),
        ("PUT", f"visitors/{ids['Jane']}/pin_codes"),
    ]
    assert "had no PIN for Jane Doe; issued it again" in caplog.text
    assert "4821" not in caplog.text
    assert notifications(hass) == {}

    access.calls.clear()
    await resync(hass, config_entry)
    assert [c[:2] for c in access.calls] == [("GET", "visitors")]


async def test_pin_that_never_sticks_is_reported(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1",
                             description="PIN: 4821")]
    await setup(hass, config_entry)
    access.pins.clear()
    await resync(hass, config_entry)
    assert notifications(hass) == {}
    access.pins.clear()
    await resync(hass, config_entry)
    [note] = notifications(hass).values()
    assert "accepted it but still shows none" in note["message"]
    await resync(hass, config_entry)  # this time it stuck
    assert notifications(hass) == {}


async def test_pin_refused_on_the_next_occurrence_cancels_and_retries(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry,
    frozen: FrozenDateTimeFactory,
) -> None:
    first, second = NOW + timedelta(days=1), NOW + timedelta(days=8)
    calendar.events = [
        event("Jane Doe", start, uid="r1", recurrence_id=f"occ{n}", description="PIN: 4821")
        for n, start in enumerate((first, second))
    ]
    await setup(hass, config_entry)
    [vid] = access.visitors
    frozen.move_to(first + timedelta(hours=3))
    access.fail["PUT pin_codes"] = "code"
    await resync(hass, config_entry)
    # Never left live and looking right without its PIN.
    assert access.visitors[vid]["status"] == "CANCELLED"
    assert len(hass.states.get(VISITS).attributes["errors"]) == 1

    await resync(hass, config_entry)
    assert access.visitors[vid]["status"] == "UPCOMING"
    assert access.pins == {vid: "4821"}


async def test_moving_a_visit_that_has_not_ended_leaves_its_pin_alone(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1",
                             description="PIN: 4821")]
    await setup(hass, config_entry)
    [vid] = access.visitors
    calendar.events = [event("Jane Doe", NOW + timedelta(days=2), uid="e1",
                             description="PIN: 4821")]
    access.calls.clear()
    await resync(hass, config_entry)
    assert [c[:2] for c in access.calls] == [("GET", "visitors"), ("PUT", f"visitors/{vid}")]
    assert access.pins == {vid: "4821"}


async def test_same_pin_on_separate_events_shares_a_visitor(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    calendar.events = [
        event("Jane Doe", NOW + timedelta(days=d), uid=f"e{d}", description="PIN: 4821")
        for d in (1, 8)
    ]
    await setup(hass, config_entry)
    assert len(access.visitors) == 1
    assert list(access.pins.values()) == ["4821"]
    assert hass.states.get(VISITS).attributes["errors"] == []


def notifications(hass: HomeAssistant) -> dict:
    from homeassistant.components import persistent_notification

    return persistent_notification._async_get_or_create_notifications(hass)


async def test_pin_in_use_elsewhere_notifies_until_fixed(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry,
    frozen: FrozenDateTimeFactory,
) -> None:
    # A hand-made visitor (not ours) already holds the PIN.
    other = access.add_visitor(first_name="Plumber", last_name="Bob", remarks="")
    access.pins[other] = "4821"
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1",
                             description="PIN: 4821")]
    await setup(hass, config_entry)

    # The new visitor was cancelled, not deleted, and holds no PIN.
    [jane_id] = [k for k in access.visitors if k != other]
    assert access.visitors[jane_id]["status"] == "CANCELLED"
    assert access.pins == {other: "4821"}
    [note] = notifications(hass).values()
    assert "Jane Doe" in note["message"]
    assert "another user or visitor already has this PIN" in note["message"]
    assert "Server system error." in note["message"]  # the controller's own words
    assert "4821" not in note["message"]
    assert any("set the PIN" in e for e in hass.states.get(VISITS).attributes["errors"])

    # Unchanged on the next pass: the notification is not raised again.
    raised = note["created_at"]
    frozen.tick(timedelta(minutes=1))  # a re-raise would carry a new time
    await resync(hass, config_entry)
    [note] = notifications(hass).values()
    assert note["created_at"] == raised

    # The event gets another PIN: the visit syncs and the notification clears.
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1",
                             description="PIN: 5555")]
    await resync(hass, config_entry)
    assert notifications(hass) == {}
    assert sorted(access.pins.values()) == ["4821", "5555"]
    # The 4821 guest is gone from the calendar; its cancelled visitor stays.
    assert access.visitors[jane_id]["status"] == "CANCELLED"


async def test_unloading_clears_notifications(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    access.fail["POST visitors"] = "code"
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1")]
    await setup(hass, config_entry)
    assert len(notifications(hass)) == 1
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert notifications(hass) == {}


async def test_unreadable_calendar_changes_nothing(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1")]
    await setup(hass, config_entry)
    calendar.error = RuntimeError("Google said no")
    access.calls.clear()
    await resync(hass, config_entry)
    assert len(access.visitors) == 1
    assert access.calls == []
    assert not config_entry.runtime_data.last_update_success


async def test_failed_pin_cancels_the_new_visitor_and_revives_it(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1",
                             description="PIN: 4821")]
    access.fail["PUT pin_codes"] = "code"  # a one-off failure
    await setup(hass, config_entry)
    [(vid, visitor)] = access.visitors.items()
    assert visitor["status"] == "CANCELLED" and access.pins == {}
    state = hass.states.get(VISITS)
    assert state.state == "0"
    assert any(e.startswith("Jane Doe") and "set the PIN" in e for e in state.attributes["errors"])
    assert len(notifications(hass)) == 1

    await resync(hass, config_entry)
    assert list(access.visitors) == [vid]  # revived, not recreated
    assert access.visitors[vid]["status"] == "UPCOMING"
    assert access.pins == {vid: "4821"}
    assert hass.states.get(VISITS).attributes["errors"] == []
    assert notifications(hass) == {}


async def test_one_failure_does_not_stop_the_rest(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    calendar.events = [
        event("Jane Doe", NOW + timedelta(days=1), uid="e1"),
        event("Sam Lee", NOW + timedelta(days=2), uid="e2"),
    ]
    access.fail["POST visitors"] = 500
    await setup(hass, config_entry)
    assert len(access.visitors) == 1
    assert hass.states.get(VISITS).state == "1"


async def test_rejected_token_starts_reauth(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    await setup(hass, config_entry)
    access.fail["GET visitors"] = 401
    await resync(hass, config_entry)
    flows = hass.config_entries.flow.async_progress()
    assert [f["context"]["source"] for f in flows] == ["reauth"]


async def test_missing_calendar_retries_setup(
    hass: HomeAssistant, access: FakeAccess, config_entry
) -> None:
    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_interval_triggers_sync(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry,
    frozen: FrozenDateTimeFactory,
) -> None:
    await setup(hass, config_entry)
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1")]
    frozen.tick(timedelta(minutes=6))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(access.visitors) == 1


async def test_sync_now_button(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    await setup(hass, config_entry)
    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1")]
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.guests_sync_now"}, blocking=True
    )
    await hass.async_block_till_done()
    assert len(access.visitors) == 1


async def test_removing_entry_cancels_its_open_visitors_only(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry,
    frozen: FrozenDateTimeFactory,
) -> None:
    calendar.events = [
        event("Past Visit", NOW + timedelta(hours=1), uid="e0"),
        event("Jane Doe", NOW + timedelta(days=1), uid="e1"),
    ]
    await setup(hass, config_entry)
    frozen.move_to(NOW + timedelta(hours=4))  # Past Visit has ended
    hand_made = access.add_visitor(first_name="Plumber", last_name="Bob", remarks="")
    groups = set(access.door_groups)

    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    status = {v["first_name"]: v["status"] for v in access.visitors.values()}
    # Nothing deleted: Jane (open) cancelled; Past (ended) and Bob untouched.
    assert status == {"Past": "UPCOMING", "Jane": "CANCELLED", "Plumber": "UPCOMING"}
    assert hand_made in access.visitors
    assert set(access.door_groups) == groups


async def test_diagnostics_redacts_secrets(
    hass: HomeAssistant, access: FakeAccess, calendar: FakeCalendar, config_entry
) -> None:
    from custom_components.unifi_access_guests.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    calendar.events = [event("Jane Doe", NOW + timedelta(days=1), uid="e1",
                             description="PIN: 4821")]
    await setup(hass, config_entry)
    diag = await async_get_config_entry_diagnostics(hass, config_entry)
    text = str(diag)
    assert "test-token" not in text
    assert "0" * 32 not in text
    assert "4821" not in text
    assert diag["last_sync"]["created"] == 1
