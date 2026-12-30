# Recipe for a presentation video in six languages

**Maintenance**

- A script now makes a presentation video of OpenHangar, from a list of scenes
  and a narration in each of the six languages (`docs/video/README.md`). The
  videos themselves are not published yet.
- The script that ships the maintainer's changes now stops if the checkout
  changed while its tests were running, so it can't push untested code.
- Development tools updated: mypy 2.5, whose stricter checks needed two small
  type fixes, and markdown-it-py 4.4.
- A browser test of opening a file from the desktop no longer fails now and then
  on a slow machine.
