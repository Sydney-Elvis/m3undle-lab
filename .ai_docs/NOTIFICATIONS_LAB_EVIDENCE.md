# Notifications lab evidence (2026-10-04)
Cases NOTIF-01..08 added (`m3undle_lab/notification_cases.py`, registered in `tests/test_notifications.py`, group `notifications`, order 210); fixtures in `docker-config/notifications.override.yaml` and `fixtures/notifications/`.
Not run through `./lab run`: the `se-lab` submodule is empty and the lab deploys from a git ref, so the work needs a commit (not performed). All cases were instead executed against real pinned Synapse 1.162.0 and Mailpit v1.31.4 with a locally built M3Undle image from the working tree; all sub-checks passed (NOTIF-03b/c after a clean data dir; NOTIF-05a after fixing the assertion to use /livez). Remaining gate: run the suite via the official runner once the M3Undle change is available as a ref.

## Expired fixture repair (2026-12-10)

- Server run: 157/162 passed; NOTIF-01/03/05/06/07 all failed SMTP verification with `tls_failed`.
- User inspected the runtime CA, server certificate and CRL: generated October 5, all expired November 4. Setup returned existing files without checking validity. MailKit 5.1.0 is installed, but both 4.17.0 and 5.1.0 enable revocation checks by default; expiry independently explains the observed failure.
- Fix: generate fresh disposable TLS material on every notification setup, before services start. Application TLS validation is unchanged. README documents renewal and the standalone test command.
- Regression uses real OpenSSL to populate the runtime directory with expired certificates and an expired CRL, then calls setup again. It failed before the fix (unchanged files and expired chain/CRL) and passes afterward, including server identity, chain/revocation validation, matching private keys and rejection of the deliberately untrusted certificate.
- Validation: `python -W error -m unittest discover -s tests/unit -v` passed (1 test); `git diff --check` passed. Python 3.12.12 downloaded into ignored `.ai_docs/python` to execute locally. No .NET changes. Full Docker notification suite has not been rerun; no remote changes, commits or pushes.
