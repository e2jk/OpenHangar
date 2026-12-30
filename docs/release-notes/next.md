# Updated development tools

**Maintenance**

- The script that ships the maintainer's changes now stops if the checkout
  changed while its tests were running, so it can't push untested code.
- Development tools updated: mypy 2.5, whose stricter checks needed two small
  type fixes, and markdown-it-py 4.4.
- A browser test of opening a file from the desktop no longer fails now and then
  on a slow machine.
