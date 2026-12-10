# OpenHangar's PostgreSQL major-version upgrade (#845).
#
# A one-shot service in the compose files runs this before the database:
# when the data folder (/var/lib/postgresql) holds the previous major
# version's database but not the current one's, it upgrades it in place
# with pg_upgrade (copy mode: the old folder stays untouched, so the upgrade
# can be undone by going back to the old image). Otherwise it exits at once.
#
# Both versions are the official images' own builds: the new image as is,
# and the previous version's binaries copied in. They are built on the same
# Alpine libraries (same ICU major), and PostgreSQL finds its lib/ and share/
# folders relative to its binaries, so the old server runs from
# /usr/local/pg-old. Keep both digests equal to the ones in the compose files.
FROM postgres:18-alpine@sha256:0115267ab5a509022df9319c77be365cef335adb71556c75f60f5360ee247e71 AS old

FROM postgres:19-alpine@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f

COPY --from=old /usr/local/bin/ /usr/local/pg-old/bin/
COPY --from=old /usr/local/lib/postgresql/ /usr/local/pg-old/lib/postgresql/
COPY --from=old /usr/local/share/postgresql/ /usr/local/pg-old/share/postgresql/
COPY docker/pg-upgrade/upgrade.sh /usr/local/bin/openhangar-pg-upgrade

ENV OLD_MAJOR=18 NEW_MAJOR=19
ENTRYPOINT ["/usr/local/bin/openhangar-pg-upgrade"]
