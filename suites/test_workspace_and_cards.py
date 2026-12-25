"""E2E tests for workspace tab lifecycle, widget editor modal, card hover handles, and collapse."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from harness.app_launcher import StudioSession

pytestmark = pytest.mark.e2e


def _dismiss_active_modal_if_any(studio_session: StudioSession) -> None:
    state = studio_session.client.get_state()
    if state.get("active_modal") is not None:
        studio_session.client.dialog_action("reject")
        studio_session.client.wait_for_no_modal()


def test_workspace_tab_lifecycle_new_switch_and_delete(
    studio_session: StudioSession,
) -> None:
    client = studio_session.client
    initial_state = client.get_state()
    initial_tabs = list(initial_state["tabs"])
    initial_count = len(initial_tabs)
    initial_tab_ids = {tab["id"] for tab in initial_tabs}
    original_active_id = initial_state["active_tab_id"]

    try:
        client.click({"ui_id": "tabs.new_btn"}, async_dispatch=True)
        client.wait_for_modal(class_name="QInputDialog")
        client.type_text(
            "E2E Temp Tab",
            locator={"class_name": "QLineEdit", "scope": "modal"},
            clear=True,
        )
        client.dialog_action("accept")
        client.wait_for_no_modal()

        after_create = client.wait_for_state(
            lambda s: len(s.get("tabs", ())) == initial_count + 1,
            description="new tab added to workspace",
        )
        new_tab = next(tab for tab in after_create["tabs"] if tab["id"] not in initial_tab_ids)
        assert after_create["active_tab_id"] == new_tab["id"]
        assert new_tab["name"] == "E2E Temp Tab"

        original_idx = next(
            idx for idx, tab in enumerate(after_create["tabs"]) if tab["id"] == original_active_id
        )
        new_idx = next(
            idx for idx, tab in enumerate(after_create["tabs"]) if tab["id"] == new_tab["id"]
        )

        client.click_tab({"ui_id": "tabs.qtabbar"}, index=original_idx)
        switched_back = client.wait_for_state(
            lambda s: s.get("active_tab_id") == original_active_id,
            description="switched back to original tab",
        )
        assert switched_back["active_tab_id"] == original_active_id

        client.click_tab({"ui_id": "tabs.qtabbar"}, index=new_idx)
        switched_new = client.wait_for_state(
            lambda s: s.get("active_tab_id") == new_tab["id"],
            description="switched to newly created tab",
        )
        assert switched_new["active_tab_id"] == new_tab["id"]

        client.click_tab(
            {"ui_id": "tabs.qtabbar"},
            index=new_idx,
            context_menu=True,
            async_dispatch=True,
        )
        client.wait_for_state(
            lambda s: s.get("active_popup") is not None,
            description="tab context menu opened",
        )
        client.trigger_action(text="Delete Tab")
        client.wait_for_state(
            lambda s: s.get("active_popup") is None,
            description="tab context menu closed after Delete Tab",
        )

        after_delete = client.wait_for_state(
            lambda s: len(s.get("tabs", ())) == initial_count,
            description="temporary tab deleted",
        )
        assert after_delete.get("active_popup") is None
        assert all(tab["id"] != new_tab["id"] for tab in after_delete["tabs"])
        assert after_delete["active_tab_id"] == original_active_id
    finally:
        _dismiss_active_modal_if_any(studio_session)


def test_add_widget_modal_and_card_hover_resize_handles(
    studio_session: StudioSession,
) -> None:
    client = studio_session.client
    before_ids = set(client.get_state()["widget_ids"])

    try:
        client.trigger_action(ui_id="menu.view.add_widget", async_dispatch=True)
        client.wait_for_modal(ui_id="dialog.widget_editor")

        client.wait_for({"ui_id": "dialog.widget_editor.type"})
        client.wait_for({"ui_id": "dialog.widget_editor.title"})
        client.wait_for({"ui_id": "dialog.widget_editor.save_btn"})

        client.select_combo({"ui_id": "dialog.widget_editor.type"}, text="Note")
        client.set_text({"ui_id": "dialog.widget_editor.title"}, "E2E Test Note")
        client.click({"ui_id": "dialog.widget_editor.save_btn"})
        client.wait_for_no_modal()

        after_state = client.wait_for_state(
            lambda s: bool(set(s.get("widget_ids", ())) - before_ids),
            description="new widget card added",
        )
        new_id = next(iter(set(after_state["widget_ids"]) - before_ids))

        card_loc = {"ui_id": f"card.{new_id}"}
        resize_br_loc = {"ui_id": f"card.{new_id}.resize.br"}
        collapse_loc = {"ui_id": f"card.{new_id}.collapse"}
        body_loc = {"ui_id": f"card.{new_id}.body"}

        client.wait_for(card_loc)
        title_info = client.get_widget_info({"ui_id": f"card.{new_id}.title"})
        assert title_info.get("text") == "E2E Test Note"

        client.hover(card_loc)
        client.process_events(rounds=2)
        assert client.get_widget_info(resize_br_loc)["visible"] is True

        client.leave(card_loc)
        client.process_events(rounds=2)
        assert client.get_widget_info({**resize_br_loc, "visible_only": False})["visible"] is False

        assert client.get_widget_info(body_loc)["visible"] is True
        client.click(collapse_loc)
        client.process_events(rounds=2)
        assert client.get_widget_info({**body_loc, "visible_only": False})["visible"] is False

        client.click(collapse_loc)
        client.process_events(rounds=2)
        assert client.get_widget_info(body_loc)["visible"] is True
    finally:
        _dismiss_active_modal_if_any(studio_session)
