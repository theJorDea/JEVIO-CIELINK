# Call journal API metadata

`GET /api/sessions` returns newest-first summaries, not detail links that must be fetched to populate each row. `GET /api/sessions/{id}` includes the same metadata. Both keep the existing loopback/training access checks. Poll the list once; fetch detail only for the selected call.

| Field | Meaning |
| --- | --- |
| `number` | Stable integer assigned in SQLite insertion order, not a position in the visible list. |
| `started_at` | UTC ISO 8601 session creation time, or `null` for a call predating timestamp collection. |
| `duration_ms` | Observed timeline extent in milliseconds: maximum of last event offset and registered tracks’ known end offsets. `null` if no evidence. Not a wall-clock billing duration. |
| `has_audio` | True if at least one registered local PCM recording is readable and authorized for preview. False when raw access is disabled. |
| `peaks` | 48 normalized amplitudes over the whole call, or `[]` when no authorized preview is available. Includes silence and track offsets; overlapping tracks use maximum rather than sum. All-zero arrays mean actual sampled silence. |
| `phone` | Verified phone number, or `null` if absent. |
| `connection_type` | Verified internet access technology (for example, GPON), or `null` if absent. This is not the call transport: Web, SIP and LiveKit do not establish the internet access technology. |

Detail `tracks[]` retains `role`, `start_ms`, `url` and adds `duration_ms` (integer or null), `visible` (raw access enabled and the registered local file exists). `url` stays null for hidden or missing files. Registration does not guarantee a legacy WAV contains decodable PCM. Do not render playback controls when `url` is absent. Do not draw a placeholder waveform for `[]`.

The preview samples a bounded window of at most 1 KiB of PCM frames per track bin. It represents real measured amplitudes, not a complete transient detector. SQLite caches previews by resolved recording path, file size and modification time; changing a recording refreshes its preview. Disabling raw access suppresses both preview and URL without reading the recording. A known track duration remains timeline metadata even when playback is disabled.
