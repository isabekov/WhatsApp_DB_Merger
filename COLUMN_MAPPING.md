# What each column holds: legacy and modern msgstore.db

This was worked out from the schemas, plus counts and value shapes
(for example `9@a.a.a` for a phone JID). No message content was read.
"Legacy" means the flat `messages` table, used in 2018 and still present in 2021.
"Modern" means the normalized schema used from 2021 to 2026.

## Identities (phone numbers)

| Meaning | Legacy | Modern |
|---|---|---|
| Contact / chat address | `messages.key_remote_jid` (string `<number>@s.whatsapp.net`, groups `<creator>-<ts>@g.us`, `status@broadcast`) | `jid` table (`user` = number, `server`, `device`, `type`, `raw_string`). Other tables refer to it through `*_jid_row_id` columns |
| Group sender | `messages.remote_resource` | `message.sender_jid_row_id` |
| LID (privacy ID, 2024+) | – | `jid.server = 'lid'`. `jid_map(lid_row_id → jid_row_id)` maps it to the phone JID |
| Contact names | `wa.db: wa_contacts(jid, display_name, wa_name, number)` | the same in `wa.db`, plus `lid_display_name` in msgstore |
| Number change | system action 28: `media_caption` = old JID, `media_name` = new JID (1:1 chat). Action 10: `remote_resource` = old, `thumb_image` = serialized new JID (group) | `message_system_number_change(old_jid_row_id, new_jid_row_id)` |

`jid.type` values: 0 user, 17 user device (`number:device@s.whatsapp.net`),
1 group, 2 temp, 3 broadcast list, 5 `status@broadcast`, 11 `status_me`.

## Messages

| Meaning | Legacy `messages` | Modern `message` (+ side table) |
|---|---|---|
| Unique key | `key_remote_jid, key_from_me, key_id` | `chat_row_id, from_me, key_id` |
| Sent (1) / received (0) | `key_from_me` | `from_me` |
| Text | `data` | `text_data` |
| Media caption | `media_caption` | `text_data` (`message_media.media_caption` stays empty) |
| Sent / received time (ms since 1970) | `timestamp`, `received_timestamp`, `receipt_server_timestamp` | same names |
| Delivery status | `status` (0 received, 4 sent to server, 5 delivered, 13 read, 6 system) | `status` (same codes) |
| Type | `media_wa_type` (TEXT) | `message_type` (INTEGER), same codes: 0 text, 1 image, 2 audio/voice, 3 video, 4 contact card, 5 location, 7 system, 8 call (legacy only), 9 document, 10 missed call, 13 GIF, 15 deleted, 16 live location, 20 sticker, 42 view-once, 66 poll |
| Starred | `starred` | `starred` |
| Forwarded | `forwarded` | `message_forwarded.forward_score` |
| Display order | `_id` | `sort_id` (the merger sets `sort_id = _id`, in chronological order) |
| Side tables in use | – | `lookup_tables` bits: 1 = has mentions, 2 = has a quoted message |

## Media, thumbnails and links

| Meaning | Legacy | Modern |
|---|---|---|
| File on the phone | `thumb_image` = Java-serialized `com.whatsapp.MediaData` (`file` → absolute path `/storage/emulated/0/WhatsApp/Media/...`, also `mediaKey`, `width`, `height`, `fileSize`, `transferred`, ...) | `message_media.file_path` (relative: `Media/WhatsApp Images/...`), `media_key`, `width`, `height`, ... |
| CDN URL, MIME type, size, name, hashes, duration | `media_url`, `media_mime_type`, `media_size`, `media_name`, `media_hash`, `media_enc_hash`, `media_duration` | `message_media.message_url`, `mime_type`, `file_length`, `media_name`, `file_hash`, `enc_file_hash`, `media_duration` |
| Thumbnail (JPEG) | `message_thumbnails.thumbnail` (keyed by the message key). For link previews, `thumb_image` = serialized `byte[]` | `message_thumbnail.thumbnail` |
| Link preview | `media_url` = URL, `media_name` = page title, `media_caption` = description | `message_text(url, page_title, description)` |
| Links in text | `messages_links(message_row_id, link_index)` | `message_link` |
| Location | `latitude`, `longitude`, `media_name` = place name and address | `message_location` |
| Contact card | `data` = vCard, `media_name` = display name, `messages_vcards`, `messages_vcards_jids` | `message_vcard`, `message_vcard_jid`, and `text_data` = name |
| Deleted message | type 15, `media_name` = key of the deleted message | `message_revoked.revoked_key_id` |
| Quoted (reply) | `quoted_row_id` → `messages_quotes` (a full copy of the quoted message) | `message_quoted` (+ `_media`, `_location`, `_vcard`, `_text`) |
| Mentions | `mentioned_jids` (comma-separated JIDs) | `message_mentions` |
| Reactions, polls, pins | – | `message_add_on` (+ `_reaction`, `_poll_vote`, ...) |

## System messages (group events, encryption notices, ...)

Legacy: `status = 6` and `media_wa_type = '0'`, with `media_size` as the action code.
Modern: `message_type = 7`, with `message_system.action_type` holding the same codes.

| Action | Meaning | Legacy payload | Modern payload |
|---|---|---|---|
| 1 | group subject changed | `data` = new subject, `thumb_image` = old subject | `text_data`, `message_system_value_change.old_data` |
| 6 | group photo changed | `data` = photo id, `thumb_image` = `ProfilePhotoChange` (old/new photo) | `message_system_photo_change` |
| 11 | group created | `data` = subject | `text_data` |
| 12, 14, 15, 20, 13, 2 | members added / removed / joined, ... | `thumb_image` = `ArrayList` of member JIDs | `message_system_chat_participant` (+ `message_system_group`) |
| 10, 28 | number changed | see Identities | `message_system_number_change` |
| 19 | "messages are end-to-end encrypted" | – | – |
| 46, 50 | business account notices | `media_name` | `text_data` / `message_system_value_change` |
| 67 | initial privacy notice (modern only) | – | `message_system_initial_privacy_provider` |

The actor of an event is in `remote_resource` (legacy) or `sender_jid_row_id` (modern).

## Calls

| Legacy (2018) | Modern (2019+) |
|---|---|
| `call_logs(message_row_id, timestamp, video_call, duration, call_result, bytes_transferred)`. The peer, direction and call id are in the linked `messages` row (`media_wa_type = '8'`: `key_remote_jid`, `key_from_me`, `key_id`) | `call_log(jid_row_id, from_me, call_id, timestamp, video_call, duration, call_result, ...)` |
| `call_log_participant(call_logs_row_id, jid TEXT)` | `call_log_participant_v2(call_log_row_id, jid_row_id)` |
| missed calls: `missed_call_logs(message_row_id)` + message of type 10 | the same |

## Receipts

| Legacy | Modern |
|---|---|
| `receipts(key_remote_jid, key_id, remote_resource, receipt_device_timestamp, read_device_timestamp, played_device_timestamp)` | `receipt_user(message_row_id, receipt_user_jid_row_id, receipt_timestamp, read_timestamp, played_timestamp)`, `receipt_device` |

## Chats

| Legacy `chat_list` | Modern `chat` |
|---|---|
| `key_remote_jid` | `jid_row_id` |
| `subject` (group name), `creation`, `archived`, `sort_timestamp` | `subject`, `created_timestamp`, `archived`, `sort_timestamp` |
| `message_table_id`, `last_read_message_table_id`, ... | `last_message_row_id`, `display_message_row_id`, `last_read_message_row_id`, `*_sort_id` (the merger recomputes these) |

## Profile pictures

No database holds profile pictures. They are files in
`com.whatsapp/files/Avatars/` and `WhatsApp/Media/WhatsApp Profile Photos/`.
`wa.db: wa_contacts.photo_ts` / `thumb_ts` only record when they changed.
Group photo changes keep the old and new pictures in
`message_system_photo_change.old_photo` / `new_photo`.
