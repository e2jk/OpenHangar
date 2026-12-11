# Restart other instances after a database role switch

- On hosts with several instances, a one-click upgrade restarts the other
  instance's web container after its database role switch.
- The self-hosting guide now includes the missing steps for a Traefik or
  local install, and shows how to enable one-click upgrades safely.
- The reference Compose stack now applies the initial setup token and forwards
  documented backup, automatic upgrade, and optional integration settings
  from `.env`.
