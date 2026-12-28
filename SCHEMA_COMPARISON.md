# msgstore schema comparison

Six WhatsApp `msgstore.db` snapshots in `databases/` were compared using only
their schema: `sqlite_master`, `PRAGMA table_info` and `PRAGMA user_version`.
Each database was opened read-only, and no message rows were read.

## Overview

| Database | Tables | Views | Indexes | Triggers | `user_version` | Message table | Chat table | `jid_map` (LID) |
|---|---:|---:|---:|---:|---:|---|---|---|
| 2018-12-18 | 32 | 0 | 22 | 14 | 1 | `messages` (40 cols) | `chat_list` (25 cols) | no |
| 2021-01-01 | 121 | 7 | 60 | 83 | 1 | `messages` (40) **and** `message` (19) | `chat_list` (25) **and** `chat` (26) | no |
| 2023-01-01 | 152 | 5 | 77 | 103 | 1 | `message` (20) | `chat` (40) | yes |
| 2024-01-01 | 205 | 5 | 109 | 143 | 1 | `message` (21) | `chat` (44) | yes |
| 2025-01-01 | 227 | 4 | 152 | 295 | 1 | `message` (22) | `chat` (47) | yes |
| 2026-01-01 | 274 | 4 | 185 | 352 | 1 | `message` (23) | `chat` (51) | yes |

`user_version` is 1 in every file, so it can't be used to tell schema versions apart.
Use the presence of a table instead, such as `messages`, `message` or `jid_map`.

## Similarity (Jaccard index of table names)

|  | 2018 | 2021 | 2023 | 2024 | 2025 | 2026 |
|---|---:|---:|---:|---:|---:|---:|
| **2018** | 1.00 | 0.20 | 0.09 | 0.08 | 0.06 | 0.04 |
| **2021** | 0.20 | 1.00 | 0.65 | 0.49 | 0.40 | 0.33 |
| **2023** | 0.09 | 0.65 | 1.00 | 0.73 | 0.60 | 0.49 |
| **2024** | 0.08 | 0.49 | 0.73 | 1.00 | **0.83** | 0.66 |
| **2025** | 0.06 | 0.40 | 0.60 | **0.83** | 1.00 | **0.79** |
| **2026** | 0.04 | 0.33 | 0.49 | 0.66 | **0.79** | 1.00 |

## Groups

1. **Legacy schema: 2018.** This is the old flat layout. One wide `messages` table
   holds text, media, quotes and location. Chats are stored in `chat_list`, keyed
   by the `key_remote_jid` string. The `jid` table has no `device` column.
   Calls are in `call_logs` and `call_log_participant`, and search is in `messages_fts`.
   This file is the outlier: it shares only 11 tables with the others.
2. **Transitional schema: 2021.** It has the new normalized tables (`message`, `chat`,
   `message_media`, `message_quoted`, `message_text`, `message_ftsv2`, `call_log`,
   `receipt_user`/`receipt_device`) and still keeps the legacy `messages`,
   `chat_list`, `messages_quotes`, `messages_links` and `messages_fts`. Seven
   compatibility views link the two layouts (`legacy_available_messages_view`,
   `available_messages_view` and others). This file is the only bridge between 2018 and the rest.
3. **Modern schema: 2023 to 2026.** Normalized and centred on `message`, with LID
   support (`jid_map`, `lid_display_name`). The schema only grows from one year to
   the next, and almost all column changes are additions. 2024 and 2025 are the
   closest pair (0.83), followed by 2025 and 2026 (0.79).

## Tables present in all six files

`conversion_tuples`, `group_participants`, `group_participants_history`, `jid`,
`labels`, `media_refs`, `missed_call_log_participant`, `missed_call_logs`, `props`,
`receipts`, `status_list`.

`message_thumbnails` (5 cols) is in every file except 2026, and `frequents` is in
every file except 2026.

## Changes between consecutive snapshots

### 2018 → 2021: +94 tables, −5 tables
- **Removed:** `call_logs`, `call_log_participant`, `deleted_chat_jobs`,
  `media_streaming_sidecar`, `messages_edits`.
- **Added:** the normalized message model (`message` and about 60 `message_*` side tables),
  `chat`, `call_log`, `call_log_participant_v2`, `receipt_user`, `receipt_device`,
  `user_device`, `group_participant_user`, `group_participant_device`, `message_ftsv2*`,
  `status`, quick replies and payments (`pay_transaction`).
- **Columns:** `jid` gains `device`. `chat_list` gains ephemeral columns and loses
  the `deleted_message_*` columns. `conversion_tuples` switches from `key_remote_jid`
  to `jid_row_id`.

### 2021 → 2023: +45 tables, −14 tables, 31 tables with changed columns
- **Legacy layout removed:** `messages`, `chat_list`, `messages_fts*`, `messages_quotes`,
  `messages_links`, `messages_vcards*`, `messages_dehydrated_hsm`, `pay_transactions`.
- **Added:** `jid_map`, `lid_display_name` and `lid_chat_state` (the start of LID identities),
  communities (`community_chat`, `parent_group_participants`), reactions, polls and
  keep-in-chat (`message_add_on*`), `message_poll*`, `message_edit_info`, `message_secret`,
  `call_link`, `joinable_call_log`.
- **Columns:** `chat` gains 14 columns, including `last_message_sort_id` and the `*_sort_id` columns.
- **Type change:** `message_payment_transaction_reminder.payment_sender_name`
  went from INTEGER to TEXT. This is the only column type change in the whole series.

### 2023 → 2024: +53 tables, 0 removed, 22 tables with changed columns
- **Added:** channels (`newsletter*`), bots (`bot_chat_info`, `bot_message_info`),
  events and scheduled calls (`message_event`, `scheduled_calls`), comments,
  `message_orphan`, `status_message_info`, `priority_inbox`, `reporting_token`.
- `messages_quotes` reappears under the same name as the 2018 table, but it was absent in 2023.
- **Columns:** `message` gains `view_mode`, and `chat` gains `chat_lock` and `chat_origin`.

### 2024 → 2025: +31 tables, −9 tables, 34 tables with changed columns
- **Removed:** the old label storage (`labeled_jids`, `labeled_messages`,
  `labeled_messages_fts*`), the `*_legacy` quoted tables and `smb_order`.
- **Added:** `composition*` (drafts), `message_album`, `message_association`,
  `transcription_segment`, `message_translation_request`, `message_newsletter_fts*`,
  `media_processed_video`, `reporting_info`.
- **Columns:** `message` gains `translated_text`. `chat` gains `account_jid_row_id`,
  `chat_encryption_state` and `participation_status`. `message_media` gains `raw_transcription_text`.
- **Views:** `message_view` is dropped.

### 2025 → 2026: +52 tables, −5 tables, 35 tables with changed columns
- **Removed:** `frequents`, `message_thumbnails`, `message_add_on_orphan`, `reporting_token`,
  `message_system_broadcast_list_entry_point`.
- **Added:** AI and threads (`ai_*`, `thread_id`, `thread_messages`), group history
  (`group_history_*`), `message_quarantine`, `message_question`, `reminder`,
  `status_attribution`, `integrity_*`, `message_system_lid_change`/`_username_change`.
- **Columns:** `message` gains `view_replies_thread_id`. `chat` gains `group_member_count`
  and `limited_sharing`. `message_media` gains 7 columns.

## Width of the main tables (column counts)

| Table | 2018 | 2021 | 2023 | 2024 | 2025 | 2026 |
|---|---:|---:|---:|---:|---:|---:|
| `messages` (legacy) | 40 | 40 | – | – | – | – |
| `message` | – | 19 | 20 | 21 | 22 | 23 |
| `chat_list` (legacy) | 25 | 25 | – | – | – | – |
| `chat` | – | 26 | 40 | 44 | 47 | 51 |
| `message_media` | – | 36 | 38 | 40 | 42 | 49 |
| `jid` | 6 | 7 | 7 | 7 | 7 | 7 |
| `props` | 3 | 3 | 3 | 3 | 3 | 3 |

## What this means for merging

- **2023 to 2026 can be merged directly.** The newer schemas are supersets
  (apart from a few dropped tables), so merging into the 2026 schema mostly means
  filling new columns with their defaults.
- **2021** can be merged using its normalized `message` and `chat` tables. Its
  legacy `messages` and `chat_list` duplicates can be ignored, or kept for checking.
- **2018** needs a real transformation from `messages`/`chat_list` (string JIDs) into
  `message`/`chat`/`message_media`/`message_quoted`/`jid` (row-id references).
  The 2021 file shows how WhatsApp mapped one layout onto the other.
