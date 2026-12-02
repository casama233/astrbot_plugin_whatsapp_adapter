# Messaging and streaming behavior

This page documents the adapter's message semantics, especially UMO identity, wake conditions, replies, album debounce, and streaming fallback.

## Inbound messages

The adapter normalizes text, images, audio, video, documents, stickers, locations, contacts, button/list responses, polls, native events, quoted messages, and mention metadata into AstrBot events.

Reaction-only events do not enter ordinary AstrBot/LLM delivery. After self-message filtering, they enter a shared, in-process arbitration journal keyed by chat, target message, sender and emoji: 30-second TTL and at most 4,096 entries. Accounts can observe arbitration in shared groups; separate processes do not share memory. Outbound observations are recorded only after Gateway acceptance. Journal failure does not change successful delivery into failure. `inbound_reaction_events` is deprecated.

## Formatting

With `default_parse_inbound_formatting=true`, common WhatsApp bold, italic, strikethrough, and code syntax is converted into Markdown. Recent compatibility fixes also prevent isolated backticks inside emoticons from swallowing the Markdown that follows.

## Stable public UMO identity

Since v0.2.37, PN, LID, Hosted, device JIDs, and group `@g.us` identifiers remain transport metadata in `raw_message` / `target_jid`, while AstrBot sessions use stable public projections:

| Context | `session_id` |
| --- | --- |
| DM | confirmed PN as a numeric ID; unresolved LID as `lid-N` |
| Group, session isolation off | group-JID local part (numeric or legacy `number-number`) |
| Group, session isolation on | `userID_groupID` |

`sender.user_id`, `self_id`, `group_id`, and common OneBot projection fields follow the same stable convention. Proactive sends remain compatible with legacy PN/LID/group-JID session strings.

The Gateway tries to resolve PN/LID before a first unknown-LID message enters AstrBot. The first public projection is persisted; later resolution does not move the UMO, and a contact previously exposed under two projections is merged once toward the earliest public ID.

## Replies and group wake semantics

Replies preserve quoted-message metadata. Group wake decisions use the quoted sender's transport identity.

- Quoted content, nickname, message ID, and QQ-compatible fields are preserved for downstream plugins.
- A reply to this bot sets native wake flags without adding an @mention. Quoting another sender or matching a display name alone does not wake the bot.
- Real @bot mentions, mention-all, commands, and other normal AstrBot Core wake conditions remain supported. `ignore_at_all` still controls mention-all.
- A wake event lets the selected AstrBot handler decide whether to reply. It does not force a model response.
- Pre-ack reactions are independent from wake state and cannot turn an otherwise ordinary group message into a wake event.
- Outbound WhatsApp quoting happens only when the outgoing `MessageChain` contains `Reply`, and split messages consume the quote only once.

## Private image burst / album debounce

The default `default_media_album_debounce_seconds` is `2.5` seconds.

Candidate images are buffered per socket generation + chat JID + sender JID. Later text, replies, non-image media, or other semantic messages flush pending images first to preserve ordering.

Private captioned image bursts retain per-image captions, mentions, display names, and mention-all metadata where possible. Captioned group images remain conservative and are not blindly merged.

Set the debounce to `0` to disable coalescing.

## Outbound MessageChain

Standard components include `Plain`, `Reply`, `At` / `AtAll`, `Image`, `Record`, `Video`, `File`, and `Location`. WhatsApp-specific components include buttons, lists, polls, and message editing.

## Streaming replies

The platform declares `support_streaming_message=True`. The default edit throttle is `1.0s`.

1. Send the first visible chunk with `/send/text`.
2. Edit existing chunks through `/edit/text` after the throttle interval.
3. Send additional chunks when rendered text outgrows the current editable messages.
4. Flush text before sending media or other non-text components.
5. Force a final render/flush when the stream ends.

If edits become unsafe or unavailable, the adapter stops editing and uses the already-delivered raw offset to send only the required remaining/final content, minimizing duplicate whole-message fallbacks.

Concurrent streams keep independent state. Typing presence is coordinated so completion of one reply does not prematurely stop another reply still in progress.

## Pre-ack reaction

Pre-ack is an outbound reaction sent by the bot before the model finishes. It is not the same thing as handling inbound reactions and it does not affect wake state.

The defaults use `👀` before the reply and try to replace/send `✅` after successful delivery. Group behavior is controlled by `pre_ack_public=always/mentions/never`.

## Presence and read receipts

- `default_typing_indicator=true`: send composing / paused while replies are active.
- `default_mark_online=false`: do not stay globally available, although reply activity can make the account briefly visible before it returns to unavailable.
- `default_send_read_receipts=true`: mark accepted inbound messages read.

## Group metadata

The Gateway obtains group subject, owner, admins, and participants from Baileys GroupMetadata and fills AstrBot-compatible group-name/group-info fields. Metadata is cached and refreshed from `groups.update`.

## Ephemeral messages

With `apply_ephemeral=true`, outbound messages use the chat's real ephemeral expiration and setting timestamp. Incomplete or contradictory metadata falls back to an ordinary message instead of fabricating a timestamp.

## Native AI tools

The plugin exposes current-conversation-only tools for polls, contact cards, and native events. The model cannot provide an arbitrary destination JID; Python and Gateway validation keep each operation bound to the current WhatsApp conversation.

## Outbound retry and delivery diagnostics

When Baileys requests a retry, the Gateway can recover a sent payload by chat and message ID from `astrbot-outbound-retry-v1.json` in the current auth session. The cache is capped at 1,000 items and 8 MiB of encoded content. Only records from the last 48 hours are served. Protect the file with its auth directory. A later send rewrites the file without expired records. A cache write failure logs the error type and preserves the successful send result.

Internal `GET /diagnostics/delivery` follows the Gateway's existing access rules. It reports short-lived receipt and presence observations with keyed pseudonyms. Group receipts cover only observed recipients. A typing submission records local socket completion while recipient UI remains unknown.

## Internal Gateway message routes

Current internal routes include `/send/text`, `/edit/text`, `/send/media`, `/send/location`, `/send/reaction`, `/send/buttons`, `/send/list`, `/send/poll`, `/send/contact`, and `/send/event`.

These are internal plugin protocol routes and are not a long-term public API contract.
