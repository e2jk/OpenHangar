# Backlog — moved to GitHub issues

The backlog now lives in GitHub issues:
<https://github.com/e2jk/OpenHangar/issues>. A feature request is labelled
`enhancement`, a bug `bug`, and process, CI, test, performance or maintainer
work `internal`; an `area: …` label groups them by feature.

- **New idea or follow-up:** open an issue (the "Feature request" template
  adds `enhancement`), with an `area: …` label.
- **Done:** close it from the commit that implements it, with
  `Closes #N` in the commit body. A commit that does only part of an issue
  says so in a comment on it instead.

This file stays as a map for the older references to `docs/backlog.md`
(code comments, plans, audits). Each section it had on 2026-11-29 became
these issues; the full text as it was is in
[the last version of this file](https://github.com/e2jk/OpenHangar/blob/5a0b67c29c03b659d66f61d14de0df4d82fb09ea/docs/backlog.md).
A section mentioned elsewhere but not listed here was implemented before
the move.

| Former section | Issues |
|---|---|
| Airfield passports: deferred from Phase 41 | #635, #636, #637 |
| Follow-up: let a second crew member claim their own slot on an existing flight | #638 |
| Shared ownership: deferred scope from Phase 39 | #639 |
| Pilot logbook: timezone detection from ICAO airfield location | #640 |
| Logbook: OCR auto-fill from counter photos | #641 |
| Pilot logbook: opt-in sharing with instructors / admins | #642 |
| Data checks: follow-ups | #643 |
| GPS import: one import instead of the aircraft and pilot ones | #644 |
| GPS files: follow-ups to removing them from flights | #645 |
| Tracks GIF: extend the kept GIF instead of drawing it again | #646 |
| Email notifications: airworthiness digest (`AIRWORTHINESS_DIGEST`) | #647 |
| Security log-watcher container (companion to in-process alerting) | #648 |
| Demo: dynamic slot expansion | #649 |
| Email: inbound email processing | #650 |
| Native mobile app | #651 |
| PWA: Window Controls Overlay | #652 |
| PWA: File Handling | #653 |
| PWA: Web Share API | #654 |
| PWA: Push Notifications + App Badging | #655 |
| PWA: Periodic Background Sync | #656 |
| Maintenance: use the due-date projection to tune `MAINTENANCE_DUE_SOON` | #657 |
| Process: e2e suite de-flaking (fixture hardening) | #658 |
| Human task: add a WEBLATE_API_TOKEN secret for the Weblate quality-check scan | #659 |
| Fix a mis-entered PIC/second-crew identity on an existing flight | #660 |
| Training dashboard: instructors/aircraft variety + user-defined training phases | #661 |
| Ideas gathered from a friend's single-aircraft records site | #662, #663, #664, #665, #666, #667, #668, #669, #670, #671 |
| Raspberry Pi: local-only HTTPS option (no internet exposure) | #672 |
| Flight Debriefs & Shared Experience | #673 |
| Airfield catalogue: optional ULM / microlight fields | #674 |
| Photos: more suggestions from a photo's metadata | #675 |
| Performance follow-ups (2026-11-25 audit) | #676, #677, #678, #679, #680, #681 |
| Hours and durations: follow-ups (2026-11-25 audit) | #682, #683 |
| Security follow-ups (2026-11-25 audit) | #684 |
