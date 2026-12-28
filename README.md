# WhatsApp DB Merger

`whatsapp_merge.py` merges WhatsApp (Android) `msgstore.db` snapshots from
any year (the 2018 legacy format, the 2021 transitional format and the
2023–2026 modern format) into **one database in the newest (2026) schema**.
It also merges the contact databases (`wa.db`). It needs only Python 3 and
its standard library.

```sh
python3 whatsapp_merge.py --out merged/msgstore.db databases/msgstore_*.db \
                          --wa-out merged/wa.db    --wa databases/wa_*.db
```

### Merging a folder of dated backups (`--root`)

```sh
python3 whatsapp_merge.py --root /path/to/backups \
                          --out merged_by_year/msgstore.db --wa-out merged_by_year/wa.db
```

`--root` is the folder that holds the backups in this layout:

```
ROOT/WhatsApp_<year-month-date>/
├── msgstore.db
├── wa.db
└── Media/
```

Every dated folder with a `msgstore.db` is merged; other folders (for example
`WhatsApp_phone`) are skipped. Media paths in `message_media` and
`message_quoted_media` are stored relative to `ROOT`, so
`Media/WhatsApp Images/IMG-x.jpg` becomes
`WhatsApp_2025-06-01/Media/WhatsApp Images/IMG-x.jpg`. The folder is the one of
the snapshot the message comes from. If the file is missing there but another
snapshot has it with the same name and size, that folder is used instead.
[WhatsApp_Viewer](../WhatsApp_Viewer) uses these paths to show the media.

Contact databases elsewhere can be added with `--wa`, for example
`--wa ROOT/WhatsApp_2021-06-01/old_contacts/wa.db`.

Options:
- `--template DB`: the snapshot whose schema is used. The default is the newest modern snapshot.
- `--no-number-changes`: keep a contact's old and new phone numbers as separate chats.

The inputs are opened read-only. The script prints only counts, never message
content, names or numbers.

## What gets merged

- **Messages** are de-duplicated by `(chat, from_me, key_id)`. When a message
  is in several snapshots, the newest snapshot wins. All messages get new ids
  in chronological order (`sort_id = _id`).
- **Chats are keyed by the contact's phone number.** The same contact's chats
  from every snapshot become one chat.
  - LID-addressed chats and senders (2024+) are folded into the phone-number
    JID whenever any snapshot's `jid_map` knows the mapping.
  - 1:1 chats of a contact who **changed number** are folded into the newest
    number, following the "changed their number" system messages.
    Turn this off with `--no-number-changes`.
- **Calls** are merged from legacy `call_logs` (2018) and modern `call_log`,
  with participants and missed calls.
- **Side data** is merged, with every row reference remapped: media (file
  path, media key, size, dimensions), thumbnails, link previews, links,
  quotes/replies, mentions, locations, contact cards, deleted-message
  markers, forwards, reactions, polls, edits, receipts, system-message
  details (group events, subject/photo/number changes), group members, LID
  names.
- **Legacy rows are converted**, including decoding the Java-serialized
  `thumb_image` blobs (`MediaData`, member lists, old subjects, photo
  changes). See [COLUMN_MAPPING.md](COLUMN_MAPPING.md) for what each column
  means in both formats.
- **Settings and other per-account tables** (labels, channels, group
  settings, ...) come from the newest snapshot.
- **`wa.db`**: the newest contact database, plus contacts that appear only in
  older ones.
  A saved name or profile name that is empty in the newer files is filled from
  the newest older file that has one; existing names are never replaced.

## Example result

The dates and numbers below are invented, to show what a merge looks like.

| Snapshot | Format | Messages read | New in the merge |
|---|---|---:|---:|
| 2026-06-01 | modern | 12,000 | 12,000 |
| 2025-06-01 | modern | 15,500 | 15,000 (500 channel posts also in 2026) |
| 2024-06-01 | modern | 20,000 | 20,000 |
| 2023-06-01 | modern | 18,000 | 18,000 |
| 2021-06-01 | legacy + transitional | 30,000 | 30,000 |
| 2018-06-01 | legacy | 10,000 | 10,000 |
| **merged** | 2026 schema | | **105,000 messages, 300 chats, 800 calls** |

In the merged database, ids follow time order, and there are no duplicate
message keys and no rows that point to missing messages, chats or JIDs.
Every media message has a `message_media` row, but not every row has a file
path (for example, when the file was never downloaded).

## Known gaps

- **Encrypted backups** (`msgstore*.db.crypt12` / `.crypt14`) are not read.
  Decrypt them first (for example with `wa-crypt-tools`), then add the
  resulting `.db` files to the merge as they are.
- Messages that point to a chat that no longer exists are skipped. Call
  messages can refer to calls that a snapshot had already deleted from its
  call log.
- The full-text search index (`message_ftsv2`) is left empty.
- Media **files** are not copied. `message_media.file_path` is relative
  (`Media/WhatsApp Images/...`, or `WhatsApp_<date>/Media/...` with `--root`).
  Without `--root` the path does not say which snapshot has the file.
- `media_refs.path` keeps the absolute path on the phone, also with `--root`.

## Viewing the result

With [WhatsApp_Viewer](../WhatsApp_Viewer), for a merge made with `--root`:
`python3 whatsapp_viewer.py merged_by_year --backup-root ROOT`.

`WhatsApp Viewer.exe` (used with the old `WhatsApp_DB_Merger.sql`) reads only
the legacy 2018 schema. To read the 2026-schema output, use a viewer that
supports modern Android databases, for example
[WhatsApp-Chat-Exporter](https://github.com/KnugiHK/WhatsApp-Chat-Exporter):
`wtsexporter -a -d merged/msgstore.db -w merged/wa.db -m <Media folder>`.

`WhatsApp_DB_Merger.sh` / `.sql` (below) are the original scripts for the
2018 schema. They are kept for reference and do not work with the newer
databases.

## Legacy script: WhatsApp_DB_Merger.sh (2018 schema)
An SQLite3 script which merges two backup WhatsApp databases so that the messages can be viewed in linear history. Duplicate table entries are ignored.

### Prerequisites
BASH, SQLite v3

### Details
The following tables are merged:

|          Table             |      Key       |
| -------------------------- |:--------------:|
| messages                   | _id            |
| messages_links             | _id            |
| messages_quotes            | _id            |
| messages_vcards            | _id            |
| messages_vcards_jids       | _id            |
| media_refs                 | _id            |
| media_streaming_sidecar    | _id            |
| receipts                   | _id            |
| group_participants_history | _id            |
| message_thumbnails         | key_id         |
| chat_list                  | key_remote_jid |

Firstly, in the resulting database the tables listed above are created.
Then the "old" database is copied into the resulting database.
After that, for each table in the "new" database, all entries are scanned for key values which DO NOT exist in the "old" table.
These entries are merged into the tables in the resulting database.
This allows to skip duplicate table entries during merging.

The merged database can be used with the ["WhatsApp Viewer.exe"](http://andreas-mausch.de/whatsapp-viewer/) GUI application (runs on Linux under Wine) to view the stored chats.
Table "messages_fts" is not processed since its content is the same as the content of "messages".
Hence, size of the resulting database will be smaller than the total size of the input databases.

### Usage
Help invocation:

	./WhatsApp_DB_Merger.sh -h

To merge two databases:

	chmod +x WhatsApp_DB_Merger.sh
	./WhatsApp_DB_Merger.sh -o msgstore_2016_backup.db -n msgstore_2017_backup.db -m msgstore_2016_2017_backup.db

Options:

	-o  old database
	-n  new database
	-m  resulting (merged) database

## License
This project is licensed under the GPL v2.0 license.

## Author
Altynbek Isabekov
E-mail: aisabekov@ku.edu.tr
