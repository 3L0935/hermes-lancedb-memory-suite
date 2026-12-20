# Design history

Working documents kept for the record: why the code is shaped the way it is. They are
dated and were accurate when written; line counts, test counts and measurements in them
describe that moment, not the current release. For how things work now, read the user
documentation in [docs/](../).

| | |
|---|---|
| [architecture-boundaries.md](architecture-boundaries.md) | why `store.py` still carries several concerns, and the split a future change should aim for |
| [investigations/](investigations/) | measured investigations: FTS index rotation, disk growth control, maintenance policy, stable entity links |
| [superpowers/plans/](superpowers/plans/), [superpowers/specs/](superpowers/specs/) | implementation plans and design specs, September 2026 |
