## Summary
- What changed and why?

## Verification
- [ ] `PYTHONPATH=src python3 -m unittest discover -s tests -v`
- [ ] `PYTHONPATH=src python3 -O -m modus_light audit`
- [ ] `PYTHONPATH=src python3 -m modus_light benchmark`
- [ ] All `examples/*.py` and `examples/integrations/*.py` run cleanly (including under `python3 -O`)
- [ ] Zero `assert` statements in `src/modus_light/` or `src/modus_os/`
