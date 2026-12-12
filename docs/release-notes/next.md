# Install OpenHangar with one command

- A new install takes one command: `docker run … ghcr.io/e2jk/openhangar
  init` asks two or three questions, then writes the compose file, a `.env`
  with fresh secrets and a setup token, and the data folders, and prints the
  setup link. It sets up a public site behind Traefik (HTTPS) or a local one
  on plain HTTP. Backups are encrypted from day one: it creates an age key
  pair and shows the private key once. It never touches an existing install.
- `doctor` checks an existing install, hand-made or not, and changes nothing.
  It flags settings in `.env` that never reach the app, placeholder secrets,
  missing mounted files, a wrong Docker socket group, and a public site with
  no setup token. See "Install with one command" in the self-hosting guide.
- "Create backup key" in Configuration → Backup works again. Since v3.92.0 it
  failed: the image's newer age tool made a post-quantum key pair by default,
  in a format the app doesn't accept. It makes the classic kind again.
- On hosts with several instances, a one-click upgrade restarts the other
  instance's web container after its database role switch.
- The self-hosting guide now includes the missing steps for a Traefik or
  local install, and shows how to enable one-click upgrades safely.
- The reference Compose stack now applies the initial setup token and forwards
  documented backup, automatic upgrade, and optional integration settings
  from `.env`.
- The AI-assistant guide now uses the installer for local and HTTPS setups
  and the read-only `doctor` check for existing deployments (#879).
- Clearer wording in a few places: the "Borderline" pre-flight self-check
  answer reads "À la limite" in French (no longer the same word as "Limite"
  elsewhere), and the Dutch "Logbook import" choice when opening a file reads
  "Logboekimport".
- Unattended installs explain which options are required and can keep the
  private setup link out of captured output when given an age public key.
