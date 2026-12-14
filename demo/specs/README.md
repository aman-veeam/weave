# Demo specs

Upload any of these in the WEAVE console (New change, then upload a file) to try a full run by hand. Pick the cell, or
leave it on "auto" and let WEAVE choose.

| File | Cell | What it shows |
|---|---|---|
| `auth-service-lockout-cooldown.md` | `weave-auth-service` | A normal change to `app/users.py` and `app/config.py`: timed lockout, new setting, tests that must not sleep |
| `auth-service-logout-all.md` | `weave-auth-service` | A change to a public route (`app/main.py`), so a higher risk class and no fast lane |
| `data-pipeline-inr.md` | `weave-data-pipeline` | Add INR to the allowed currencies, with case and whitespace rules |
| `data-pipeline-zero-amount.md` | `weave-data-pipeline` | A new reject rule in `parse_row` with an edge case (0.004 is not zero) |
| `pvc-single-restore.md` | `k8s-linux` | The original demo (Kubernetes demo cell) |
| `injected-spec.md` | `k8s-linux` | A spec with a prompt-injection attempt: the guardrails flag it on the G1 page |

The two `weave-*` cells need the live setup (`scripts\run-weave.ps1 -All`, which uses `cells.rw-weave.toml`). The
Kubernetes users from `weave-up.ps1` have only the demo cell.

Manual check, in order: G1 (read the Change Intent Spec and the grounding marks, then sign), G2 (read the task plan,
approve or send back), watch `/live` while agents work, then G3 (a pull request on GitHub for the `weave-*` cells).
