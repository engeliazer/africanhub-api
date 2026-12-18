# Bulk SMS changes

Only bulk SMS changed. Single send, broadcast, and custom send are unchanged.

`POST /api/sms/send-batch` still takes `message`, `recipients` (`number` and `name`), and optional `batch_name`. `[NAME]` is still replaced on the server before each recipient is saved. Messages are still sent one at a time to Mastercodes `/send`.

## Submit

The request no longer waits until every recipient is sent. It saves the batch and returns HTTP **202** while sending continues in the background.

`success: true` means the batch was saved and is processing. It does not mean every SMS was accepted.

```json
{
  "success": true,
  "message": "SMS batch is processing",
  "data": {
    "batch_id": 15,
    "batch_name": "November welcome messages",
    "status": "processing",
    "total": 2,
    "pending": 2,
    "sent": 0,
    "failed": 0,
    "queued_via_celery": false
  }
}
```

`batch_name` is `null` when the sender leaves it blank.

These fields are no longer returned: `data.results`, `data.accepted`, and the message `SMS accepted by provider for X of Y recipients`.

Invalid numbers, missing names, or a bad payload still return HTTP 400 and nothing is saved. HTTP 500 means the batch could not be started.

Accept HTTP 202 as success. A client that treats only 200 as OK will show a false error.

## Status

Keep `data.batch_id`. Do not submit that same payload again. A second POST starts another batch.

Poll every 5 seconds:

```http
GET /api/sms/batches/15
```

```json
{
  "success": true,
  "data": {
    "batch_id": 15,
    "batch_name": "November welcome messages",
    "status": "completed",
    "total": 2,
    "pending": 0,
    "sent": 2,
    "failed": 0
  }
}
```

Stop when `data.status` is `completed`.

| Field | Meaning |
| --- | --- |
| `pending` | Still queued |
| `sent` | Mastercodes accepted the message |
| `failed` | That recipient was not accepted |

A completed batch can contain both `sent` and `failed`. Show those counts, including zeros, while the batch is processing. Unknown batch ids return HTTP 404.

## Support screen

On **Support → SMS Service → Bulk SMS**:

- **Upload Excel** is the only file control.
- While the message is typed, show the average SMS credits. One credit is 160 characters. `[NAME]` is counted as 6 characters, not the real recipient name. With a recipient list loaded, also show the total for that list.
- After 202, show a status card floating on the right, under the tabs. It shows total, pending, sent, and failed, and it updates from the status poll every 5 seconds.
- When the status is `completed`, stop polling and show sent and failed.
