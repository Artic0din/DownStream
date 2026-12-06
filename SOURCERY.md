# Review notes

- Text that comes from a server, Sonarr, a service or the person using the page is set with `textContent`, or passed through `esc()` (on the beta branch) before it goes into a string of markup.
  Flag such text that reaches `innerHTML` or another markup string any other way.
  These need no escaping, so don't report them:
  numbers (counts, lengths, sums, Sonarr and TVDB ids, settings the server keeps numeric),
  words written in the same file,
  and markup from the kit's own helpers such as `ic()`.
- DownStream runs for one operator in Australia/Melbourne, and the browser and the server share that time zone.
  Don't report a difference between the browser's time zone and the server's.
- A line marked `shortcut:` names a limit kept on purpose.
  Don't report that limit.
- Files only the server writes, under its own lock (the inbox, run records, the job store), are trusted input.
  Don't ask for defensive parsing of them.
- The beta web UI (`feat/beta-ui-rebuild`, tracked in #447) leaves out what its approved design leaves out:
  named Unshackle servers, proxy sign-in settings, notifications, and every language but English.
  Don't report one of those as missing.
- A beta screen follows the approved design in `docs/design/beta-ui/`.
  Report where a screen differs from that design or breaks, not where the design itself could be different.
