"""The audit rows that keep their text when people's words are cleared.

Everything else is cleared (``logger.redact_text_rows``, on the three
occasions in ``audit.text_retention``), so a new event type is cleared unless
it is listed here. ``tests/unit/test_audit_text_kinds.py`` fails on a type
that is written anywhere and is in neither this list nor its own list of
cleared ones, so each new type gets a decision:

- it holds what someone said, asked, sent or was sent: leave it out of here,
  and add it to the test's list;
- it records a decision in words: ``DECISION_RECORDS``, with what they are;
- it holds only ids, codes and counts: ``CODES_ONLY``.

Before leaving a type out, check that nothing reads its text back.
"""
from __future__ import annotations

# A record of what was decided or set up: its wording stays, because it says
# what that was, for 183 days (audit.decision_retention). Each with what the
# wording is.
DECISION_RECORDS: dict[str, str] = {
    **dict.fromkeys(
        ("fact_retired", "fact_edited", "fact_reviewed"), "a company fact's subject and statement"),
    # An erasure's record must outlast the erasure: what was asked (the
    # client's request reference) and how much went, never what was said.
    **dict.fromkeys(
        ("person_data_erasure_started", "person_data_erased"),
        "the client's request reference and the counts planned or erased"),
    **dict.fromkeys(
        ("alert_answered", "alert_approval_done", "alert_approval_failed", "alert_approved", "alert_dismissed",
         "alert_review", "alert_review_changed",
         "alert_review_closed", "alert_review_drafted", "alert_review_escalated", "alert_review_merged",
         "alert_review_nudged", "alert_review_routed", "alert_review_suggested_workflow"),
        "an alert or approval card's headline, text and outcome"),
    **dict.fromkeys(
        ("app_action_done", "app_action_proposed", "app_action_refused", "department_action_declined",
         "department_action_done", "department_action_failed", "department_action_held"),
        "what a card asked to do, or did"),
    **dict.fromkeys(("approvals_offer_allowed", "take_the_lead_changed"), "what it may do without asking"),
    **dict.fromkeys(
        ("department_created", "department_updated", "department_deleted", "goal_created", "goal_updated",
         "goal_deleted", "goal_status_review"),
        "a department's or goal's name and status"),
    **dict.fromkeys(
        ("watchlist_auto_disabled", "watchlist_research_added", "watchlist_research_carried",
         "watchlist_research_rejected", "watchlist_research_suggested", "watchlist_suggestion_declined",
         "watchlist_suggestion_expired", "watchlist_suggestion_approved"),
        "what is watched, and why"),
    **dict.fromkeys(
        ("external_monitor_poll", "external_signal_deferred", "external_signal_promoted",
         "external_signal_received", "external_signal_suppressed"),
        "what a watched public source said"),
    **dict.fromkeys((
        "document_deleted", "document_replaced", "document_shared", "document_share_stopped", "record_tag_set",
        "standing_rule_deleted", "standing_rule_replaced"), "a document's name"),
    **dict.fromkeys(
        ("dynamic_workflow", "workflow_rerun", "workflow_run_skipped", "workflow_resume_skipped", "workflow_run_stopped", "saved_tool_changed"),
        "a workflow's or tool's name"),
    "watch_job_check": "the ERP's own reason for refusing a watch's card",
    "executive_paused": "the reason typed when pausing",
}

# Ids, names, codes, counts and times only, never what someone said: nothing
# to clear, and several are read back (a draft's seal, a promise's outcome).
# An address in ``actor``, and in a sign-in's summary, still goes by the
# period (``logger.replace_addresses``).
CODES_ONLY: frozenset[str] = frozenset("""
    alert_ack alert_dismissed_own_copy alert_reopened alert_reopened_own_copy alert_snoozed
    alert_snoozed_own_copy alert_sweep alert_unsnoozed alert_unsnoozed_own_copy alerts_bulk_ack
    answer_check approvals_offer_kept artifact_archived artifact_deleted artifact_restored audit_text_cleared
    auth_login auth_logout cache_event cards_passed_to_principal chat_card_sent
    contact_change_accepted contact_change_dismissed contact_change_undone contact_note_edited
    contact_note_removed contacts_kept cost_cap_reached decision_class_mode_changed
    delegation_actions_allowed delegation_actions_approved delegation_actions_dismissed
    delegation_actions_handled delegation_actions_held delegation_actions_proposed
    delegation_calendar_changed delegation_chat_draft_deleted delegation_chat_draft_edited
    delegation_chat_draft_sent delegation_disclosure_changed delegation_draft_replaced delegation_drafted
    delegation_credential_deleted delegation_example_kept delegation_follow_up_drafted delegation_gmail_verified
    delegation_handle_it_changed delegation_handle_it_kept_on delegation_inbox_changed
    delegation_inbox_scanned delegation_invite_answered delegation_invite_carded
    delegation_invite_dismissed delegation_invite_handled delegation_learned_removed
    delegation_mail_watch_expired delegation_mail_watch_found delegation_mail_watch_set
    delegation_reminder_sent delegation_reminder_set delegation_reply_allowed delegation_reply_closed
    delegation_reply_dismissed delegation_reply_drafted delegation_reply_edited delegation_reply_handled
    delegation_reply_sent delegation_reply_work delegation_settings_changed delegation_sign_in_notice_sent
    delegation_training_changed delegation_voice_changed delegation_voice_described
    delegation_workflow_send_refused delegation_workflow_sent demo_admin_refused
    demo_person_archive_refused demo_person_archived demo_reset demo_reset_failed directory_admit
    directory_person_created directory_person_linked directory_person_restored
    directory_person_suspended directory_person_unlinked directory_person_updated directory_sync
    erp_file_deleted erp_file_downloaded erp_file_made erp_file_refused erp_file_used
    erpnext_a2a_exchange erpnext_a2a_refused erpnext_alert_kept_up erpnext_authority_read erpnext_carried
    erpnext_credit_approver_checked erpnext_draft_already_open erpnext_draft_changed
    erpnext_draft_configurer_refused erpnext_draft_created erpnext_draft_dismissed erpnext_draft_failed
    erpnext_draft_kept_up erpnext_draft_proposed erpnext_draft_refused erpnext_draft_routed_check
    erpnext_draft_sod_refused erpnext_oversight_exported erpnext_rule_card_left
    erpnext_rule_check_refused erpnext_rule_checked erpnext_rule_closed erpnext_rule_dismissed erpnext_rule_failed
    erpnext_rule_proposed erpnext_rule_refused executive_resumed fact_approval_changed fact_confirmation
    file_saved held_messages_dropped held_messages_released history_conversation_forgotten
    history_note_changed history_note_forgotten history_notes_added history_reminder_sent
    history_settings_changed mcp_runtime_server_failed mcp_runtime_tools_approved mcp_url_tool_not_allowed
    meeting_brief_offered meeting_brief_prepared notification_settings_changed
    outside_content_mode_changed party_link_answered party_links_forgotten party_list_read
    person_restored person_suspended principal_set promise_checked promise_closed promise_forgotten
    promise_proposed promise_recorded promise_refused promise_reopened pushback_model python_job
    record_documents_read record_tag_removed review_bulk_approve review_curate right_now_ping
    roster_ack_sent roster_ack_uncertain roster_ack_withheld roster_email_answer_refused
    roster_message_replayed roster_request_resolved session_rewound session_shared
    task_assignment_notice value_summary_not_sent value_summary_sent watch_job_configured
    watch_job_run_notice watch_job_run_now watch_proposal watch_row_dismissed watch_row_reopened watch_run
    watchlist_research_periodic_failed watchlist_research_periodic_ran watchlist_research_periodic_skipped
    worked_out_added worked_out_edited worked_out_forgotten workflow_resume workflow_run_deleted
    workflows_passed_to_principal
    workspace_settings_changed
""".split())  # noqa: SIM905

KEPT_EVENT_TYPES: frozenset[str] = frozenset(DECISION_RECORDS) | CODES_ONLY
