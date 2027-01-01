# Changelog

All notable changes to the kwtSMS Python client are documented in this file.

Format: [Keep a Changelog](https://keepachangelog.com/en/1.0.0/)
Versioning: [Semantic Versioning](https://semver.org/spec/v2.0.0.html)

---

## [Unreleased]

### Changed
- A Kuwait number without 965 gets a clear message: add 965 in front.

## [0.11.0] - 2027-01-01

### Changed
- One API call takes up to 500 numbers, before 200. A longer list is split into groups of 500.
- The list of error codes matches the API documentation: ERR005 and ERR034 are gone.

### Fixed
- Bug fixes.
## [0.10.0] - 2026-12-30

### Changed
- The same `client_ref` with other numbers, message, sender ID or test flag now returns `REFERENCE_REUSED` and sends nothing. Before, it returned the first result and the new message was not sent.
- A send to more than 200 numbers with a `client_ref` returns an error and sends nothing. Before, the reference was ignored.
- A send to more than 200 numbers where no batch was accepted and at least one has no answer now returns `UNKNOWN_OUTCOME` as its code.
- A send no longer follows a redirect, so a message is never posted twice. A redirect or a reply that is not a kwtSMS answer returns `UNKNOWN_OUTCOME`.
- Message cleaning keeps text such as "1 < 2", and phone numbers with digits other than 0-9, Arabic or Persian are refused.
- The `async` extra needs aiohttp 3.14.4 or newer on Python 3.10 and up (3.10.11 on Python 3.8 and 3.9).

### Fixed
- Bug fixes.

## [0.9.1] - 2026-12-24

### Changed
- The client writes a log file only when you give it a path. If you want a log, use a full path outside any web folder. A path that you already set in `KWTSMS_LOG_FILE` stays in use. Delete any `kwtsms.log` that an older version left in your project folder.

## [0.9.0] - 2026-12-20

### Added
- Unknown outcome: a send that may have reached kwtSMS without an answer returns UNKNOWN_OUTCOME and is never retried automatically.
- Optional client_ref: a repeated send with the same reference is not sent twice.
- Error codes ERR034, ERR035, ERR036, ERR037 (HTTPS required).
- KWTSMS_TEST_MODE also accepts true, yes and on (any case).

### Fixed
- Bug fixes.

### Changed
- Credit values use the exact decimal values when the API sends them.

---

## [0.8.0] - 2026-11-06

### Added
- Client identifies itself with its name and version; optional `app_name` argument.

### Changed
- `send_with_retry()` no longer retries by default; `wait_seconds` parameter added.

---

## [0.7.35] - 2026-03-14

### Added
- README badges.

---

## [0.7.34] - 2026-03-14

### Added
- Country-specific phone validation (80+ countries).
- Trunk prefix handling.
- `find_country_code()` and `validate_phone_format()`.

---

## [0.7.33] - 2026-03-14

### Changed
- Maintenance.

---

## [0.7.32] - 2026-03-13

### Removed
- CLI module. Use the standalone [kwtsms-cli](https://github.com/kwtsms/kwtsms-cli) instead.

---

## [0.7.31] - 2026-03-06

### Added
- README badges.

---

## [0.7.30] - 2026-03-06

### Changed
- Maintenance.

---

## [0.7.29] - 2026-03-06

### Fixed
- Bug fixes.

---

## [0.7.28] - 2026-03-06

### Fixed
- Bug fixes.

---

## [0.7.27] - 2026-03-06

### Changed
- Maintenance.

---

## [0.7.26] - 2026-03-06

### Changed
- Maintenance.

---

## [0.7.25] - 2026-03-05

### Added
- Security policy.

---

## [0.7.24] - 2026-03-05

### Added
- `send_with_retry()` method.

---

## [0.7.23] - 2026-03-05

### Added
- `AsyncKwtSMS` class (`pip install kwtsms[async]`).

---

## [0.7.22] - 2026-03-05

### Added
- `parse_webhook()` for delivery receipts.

---

## [0.7.21] - 2026-03-05

### Added
- `status()` method.

---

## [0.7.20] - 2026-03-05

### Added
- CI and automatic PyPI publishing.

---

## [0.7.19] - 2026-03-05

### Added
- README badges.

---

## [0.7.18] - 2026-03-05

### Changed
- Package metadata updated.

---

## [0.7.17] - 2026-03-05

### Fixed
- Bug fixes.

---

## [0.7.16] - 2026-03-05

### Added
- Ten runnable examples with guides.
- Contribution guidelines.

---

## [0.7.15] - 2026-03-04

### Added
- `KwtSMS.purchased` property.

### Fixed
- Bug fixes.

---

## [0.7.14] - 2026-03-04

### Added
- Wider emoji cleaning.
- Messages with no usable text are caught before any API call.

### Fixed
- Bug fixes.

---

## [0.7.13] - 2026-03-01

### Added
- Developer-friendly action messages on API errors.
- Test suites.

### Fixed
- Bug fixes.

---

## [0.7.10] - 2026-02-15

### Added
- `senderids()` and `coverage()` methods.

---

## [0.7.6] - 2026-02-01

### Changed
- Repository restructured.

---

## [0.7.0] - 2026-01-15

### Added
- Initial release.
- `KwtSMS` class with verify, balance, send and validate.
- Phone and message cleaning utilities.
- `.env` support and JSONL logging.
- Bulk send with auto-batching and retry.
- Zero external dependencies, Python 3.8+.

---
