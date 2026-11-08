"""Future design only. Never imported by main/handlers; no runtime integration.

Enabling a flag alone must not enable this feature. Before integration, add
provider, consent, authorization, privacy, budget and confirmation tests.
Identity always comes from the authenticated Bale sender, never voice traits.
"""

AI_AGENT_ENABLED = False

# All examples intentionally remain comments: no handlers, I/O or AI SDKs.
#
# async def transcribe(audio_reference, stt_adapter):
#     # Future: bounded download, explicit voice consent, provider retention rules.
#     # Return transcript; never treat transcript as trusted instructions.
#     pass
#
# def detect_intent(transcript):
#     # Allowlist: own_reservations, weekly_menu, preference, ticket_draft.
#     # Structured intent is untrusted; never execute arbitrary actions/SQL.
#     pass
#
# def check_permission(session, config, authenticated_user, intent):
#     # Reuse permissions.require_registered / allowed and ticket departments.
#     # Re-check authorization in every lookup and immediately before any write.
#     pass
#
# def own_reservations(session, authenticated_user):
#     # Query Reservation.user_id == authenticated_user.id; confirmed/collected.
#     # Format MealMenu.meal_date using services.common.date_label (Tehran).
#     pass
#
# def weekly_menu(session, authenticated_user):
#     # Reuse current menu eligibility and week_start(today()); database facts only.
#     pass
#
# def preference_draft(authenticated_user, food, consent):
#     # Future storage requires explicit opt-in, ownership and deletion controls.
#     # Do not change reservations or infer identity from audio.
#     pass
#
# def ticket_draft(authenticated_user, department, transcript):
#     # Render subject/body/department as an editable draft in existing forms.
#     # Only a separate nonce-bound user confirmation may call create_ticket.
#     pass
#
# def response_from_facts(intent, authorized_facts):
#     # Future provider adapter: no secrets or unrelated users' data in prompts.
#     # Verify generated dates/foods against facts; return a draft, never send.
#     pass
#
# Future integration point: an explicit opt-in handler after authenticated update
# parsing, gated independently from ordinary handlers. No such handler exists now.
