# Device capture and material access

How this API decides which browser may open study materials, which other rules still apply, and what happens when something fails. This is the current behavior in code. Older notes in `DEVICE_ACCESS_CONTROL_FIX.md` and `PRIMARY_DEVICE_RACE_CONDITION_FIX.md` describe problems that were already fixed; do not copy the old auto-promote logic from those notes.

There are three separate controls. They do not replace each other.

| Control | What it limits | Where it runs |
| --- | --- | --- |
| Device | Which browser may receive the material list | Only `POST /api/study-materials/subtopic-materials` |
| Study access | Which subjects a person may open today | The list, plus view, stream, document, and video OTP |
| Login session | Which JWT is the latest login | Auth, not the material list |

A new login replaces `users.active_session_id` and signs the previous browser out of the API. It does not register a device and it does not change `is_primary`.

## When a device is captured

A device row is created or refreshed only when the client asks for the material list.

`POST /api/study-materials/subtopic-materials`

The route also accepts `GET`, but the fingerprint is read only from a `POST` body. A `GET` always returns **400** with `Device fingerprint is required`. The comment in the handler mentions query parameters; the code does not read them.

The body must be JSON:

```json
{
  "device_fingerprint": {
    "visitorId": "fingerprintjs-visitor-id",
    "components": {
      "browser_info": { "name": "Chrome", "version": "120.0" },
      "os_info": { "name": "Windows", "version": "10" },
      "hardware_info": {},
      "canvas": { "value": { "text": "...", "geometry": "...", "winding": true } },
      "audio": { "value": 123.45, "duration": 0.12 }
    }
  }
}
```

`device_fingerprint` has to be an object. A JSON string, including one posted as form data, is not parsed. `visitorId` is required. Browser, OS, hardware, canvas, and audio fields are optional; missing ones are stored as `"unknown"` or empty objects.

`DeviceFingerprintService.get_or_create_device` then:

1. Looks up an **active** row for this `user_id` + `visitorId`.
2. If that row exists, refreshes `last_used`, `hardware_info`, `security_fingerprints`, `browser_version`, and `updated_by`. It does **not** change `is_primary`.
3. If it does not exist, inserts a row. The user's first active device is stored with `is_primary = true`. Every later device is stored with `is_primary = false`.

`visitor_id` is the FingerprintJS visitor id. The client is expected to reshape the FingerprintJS result into `browser_info`, `os_info`, and `hardware_info` before sending it. Canvas and audio are copied into `security_fingerprints`. If `os_info.name` is `MacIntel`, `os_version` is stored as `Macintosh; Intel Mac OS X {version}`.

The same browser may be registered for more than one user. Uniqueness is `(visitor_id, user_id)`, not `visitor_id` alone. That replaced the older unique index on `visitor_id`. See `scripts/alter_user_devices_unique_visitor_user.sql`.

Login does not call this service. Opening one material, streaming it, or requesting a VdoCipher OTP does not call it either.

## Rules for opening the material list

After the row is saved, `check_device_access(user_id, visitor_id)` answers one question: is there an active row for this user and visitor, and is `is_primary` already true?

- Yes: the list items are returned.
- No row, or the row is not primary: the list items are withheld.

The check does not write. It never promotes a device, even when the user has no primary device at all. Primary is set in only two places:

1. Insert of the user's first **active** device.
2. An explicit call that sets primary (below).

Staff do not skip this check. `SUPADM`, `SYSADMIN`, and `FACILITATOR` still need the primary browser to receive list items.

A denied device is **not** an error status. The handler returns **200**:

```json
{
  "status": "success",
  "device_verification": {
    "is_authorized": false,
    "message": "Device not authorized to access materials. Please contact administrator.",
    "message_html": "<div>...one registered device per user...</div>",
    "device_id": 42,
    "is_primary": false,
    "last_used": "2026-12-03T15:00:00"
  },
  "data": {
    "items": [],
    "total": 0,
    "page": 1,
    "per_page": 10,
    "pages": 0
  }
}
```

`message_html` tells the student to use the original device and browser, or to call the administrator. The other app should treat `device_verification.is_authorized === false` as the denial, not a 403.

An authorized response is the same shape with `is_authorized: true`, `message_html: null`, and the material rows in `data.items`.

### Study access, checked on the same request

Device authorization and study access are applied together, in this order:

1. Fingerprint missing → **400**. The device is not saved.
2. Save or refresh the device, then read `is_primary`.
3. If the caller is not staff and the request includes `subtopic_id`, and that subtopic's subject is not open for them today → **403**. This happens even when the device was just saved.
4. If the caller is not staff and there is no `subtopic_id`, the query is limited to subjects they may study today.
5. If the device is not primary, `items` is emptied and `total` is reported as `0`. The subject filter from step 4 still ran, but its rows are not returned.

Staff roles that skip step 3 and step 4: `SUPADM`, `SYSADMIN`, `FACILITATOR`. The role row and the user-role row must be active and not deleted. The match is on `roles.code`.

A non-staff user may study a subject today only when all of these are true:

- `applications.status = 'approved'`
- `applications.is_active`
- `application_details.is_active`
- the season is active, `start_date <= today`, and `end_date >= today` (database `CURDATE()`)
- the subject is active

That is the same set `/api/courses/approved` uses. The denial body is **403**:

```json
{
  "status": "error",
  "message": "You do not have access to this material. Study access is only available while your session is running."
}
```

### Endpoints that do not check the device

These require a valid JWT and study access only. A non-primary browser can still call them if it has a token and the subject rule passes.

| Method and path | Extra condition |
| --- | --- |
| `GET /api/study-materials/subtopic-materials/<id>` | study access |
| `GET .../<id>/view` | study access |
| `GET .../<id>/view-document` | study access, and the file must be pdf, doc, docx, or txt |
| `GET .../<id>/view-b2` | study access |
| `GET .../<id>/stream` | study access |
| `POST /api/videos/<video_id>/otp` | study access on **any** material row that uses this VdoCipher id |

The OTP route matters for copied subjects. One VdoCipher video may be attached to several material rows (for example `A6` and `A6.LC`). Playback is allowed when any of those rows is studiable for this user. Among those, a row with `video_status = ready` is preferred. If every studiable copy is still processing, the response is **425** with `Video is not ready for playback`. If none is studiable, the response is the study-access **403**. This route never reads a fingerprint.

Upload, update, and delete of materials do not check the device or study access.

## Changing which device is allowed

Active devices for a user, newest `last_used` first:

- `GET /api/user-devices/<user_id>`
- `GET /api/devices/user/<user_id>`

Make one device primary and clear `is_primary` on the user's other active devices:

- `PUT /api/user-devices/<device_id>/set-primary`
- `PUT /api/devices/<device_id>/status` with `{ "is_primary": true }`

`set-primary` always sets primary to true. The status route passes through the body's `is_primary` (default false), so it can also demote a device without promoting another one. Neither route checks that the caller owns the device. The status route still has a TODO where an admin check was planned.

Deactivate (sets `is_active = false`, leaves `is_primary` as it is):

- `PUT /api/user-devices/<device_id>/deactivate`

The caller may deactivate their own device. Deactivating someone else's device requires a role whose **name** is `SYSADMIN`. That check uses `roles.name`, not `roles.code`, so it does not match the staff-role check used for study access.

Deactivation does not hand primary to another device. `check_device_access` ignores inactive rows, so a deactivated primary device loses access immediately. Access returns only when:

- an administrator calls set-primary on another active device, or
- every active device is gone and a **new** visitor id is captured. That new row is treated as the first active device and becomes primary.

Capturing the same visitor id again after deactivation does not reactivate the old row. The unique key still covers the inactive row, and the lookup only searches active rows, so the insert fails. Reactivation has to be done by setting `is_active` back on the existing row.

## What each failure does

### Missing or unusable fingerprint

| Situation | Result |
| --- | --- |
| POST with no `device_fingerprint`, or GET | **400** `Device fingerprint is required` |
| Object without `visitorId` | **500** `Failed to get or create device: Visitor ID is required in fingerprint data` |
| `device_fingerprint` sent as a string or as form text | **500** The service calls `.get` on it and that fails |

The list handler turns every other exception into **500** `{ "status": "error", "message": "<text>" }`.

### Two requests save the same device at once

Same user and same `visitorId`:

- The second insert hits the unique key and raises `IntegrityError`.
- The service rolls back and loads the active row the first request inserted.
- If that row is there, it is returned and the request continues.
- If no active row is there (the conflicting row is inactive), the error is raised and the list call returns **500**.

Two different visitor ids both trying to become the first device:

- The insert locks the user's current active device rows (`SELECT ... FOR UPDATE`) and only the empty set is marked primary.
- MySQL triggers `check_single_primary_device_before_insert` and `check_single_primary_device_before_update` reject a second active primary with SQLSTATE `45000` and `Only one primary device allowed per user`.
- That database error is not an `IntegrityError`. It is not turned into a non-primary insert. The request fails with **500** `Failed to get or create device: ...`.

An existing-device update that collides:

- The service rolls back, reloads the row, writes `last_used` and `updated_by` only, and commits.
- Fingerprint fields from the failed attempt are dropped. `is_primary` is left alone.

### Setting primary

`update_device_status`:

1. Locks the target active row. A missing or inactive id returns **404** `Device not found`.
2. If the new value is primary, sets `is_primary = false` on the user's other active rows in one update.
3. Locks and checks that no other active row is still primary. If one is, the transaction is rolled back and the caller gets **500** `Another device is already primary. Please try again.`
4. Then sets this row and commits.

The database triggers are a second guard. They fire only when the new row would be both primary and active, and another active primary already exists for that user. The application clears the others first, so a normal set-primary does not trip the trigger. A direct SQL update that marks a second device primary does.

`migrations/fix_duplicate_primary_devices.sql` is the cleanup for rows that already had two primaries. For each user it keeps the active primary with the latest `last_used`, and the highest id if those timestamps tie.

### Lookup and deactivate failures

`get_user_devices`, `check_device_access`, and `update_device_status` roll back and raise `ValueError` with a `Failed to ...` / `Error ...` message. The route returns that text as **500**.

`deactivate_device` returns no row when the id is missing, inactive, or belongs to another user than the one passed in. The route then responds **500** `Failed to deactivate device`. It does not use **404** for that case. Ownership failure before the call is **403** `Unauthorized to deactivate other user's devices`.

## Behavior to keep when updating the other app

- Capture the device on the material-list call, from a JSON object, keyed by `visitorId`.
- One active primary device per user. The first active device becomes primary. Later devices do not.
- Refreshing a known device must not change `is_primary`.
- The access check must only read `is_primary`. It must not promote the device that is asking.
- Deny the list with HTTP 200, `device_verification.is_authorized = false`, and an empty `items` array.
- Keep study access separate: staff by role code, otherwise an approved application in a season that has started and not ended. That denial stays **403**.
- Do not require the fingerprint again on playback. For a video used by several materials, allow it when any of those materials is studiable.
- Resolve a duplicate `(visitor_id, user_id)` insert by returning the active row.
- Let the first-device race fail, or otherwise guarantee a single primary. Do not let both inserts stay primary.
- Deactivating the primary device must not automatically authorize a different browser.
