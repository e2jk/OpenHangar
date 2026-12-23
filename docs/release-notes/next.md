# Known dependency vulnerabilities no longer block other updates

**Maintenance**

- A vulnerability found in a dependency that is already in use no longer
  blocks every other change until a fix is out: the dependency checks now
  fail only on a vulnerability a change brings in, and list the known ones
  as warnings (they stay open in the Security tab). Today's Pillow advisory,
  which has no fixed release yet, had stopped all dependency updates.
