# Code scanning cleanup

**Maintenance**

- The app factory imports `logging` and `sys` once, at the top of the file,
  instead of again inside functions (CodeQL "module is imported more than
  once" notes).
