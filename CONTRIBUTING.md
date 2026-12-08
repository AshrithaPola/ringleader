# Contributing

How changes get into `main`. These rules apply to people and to coding agents alike.

## Before you open a pull request

```bash
make up && make seed     # Postgres, the tool gateway, Tempo, Loki, Grafana; synthetic data
make lint                # ruff, mypy, gateway typecheck, codegen drift, deployment validation
make test                # all Python tests (incl. database and gateway contract tests)
make gateway-test        # tool gateway unit + integration tests
make dashboard-test      # dashboard typecheck + component tests
make evals               # the 23 eval scenarios with the scripted fake LLM (the CI gate)
```

- **Schemas are the source of truth.** If you change `packages/deployment-schema` or
  `packages/tool-schema`, run `make codegen` and commit the generated files. `make lint` fails on
  drift.
- **No customer-specific code.** Conversation graphs, tools and wording belong in a
  `deployments/*/deployment.yaml`. `test_no_customer_code.py` fails if a customer's tools, nodes
  or name appear in the runtime (D31).
- **Fakes only in tests.** Tests never call a real provider (Deepgram, Groq, Anthropic, Twilio) or a
  paid service. Anything verified only with mocks goes on `docs/LIVE_VERIFICATION.md`.
- **Secrets stay out of git.** Never commit `.env`. Add new non-secret settings to
  `.env.example` with a comment.

## Pull requests

1. **One branch and one pull request per change.** Small commits, each with a clear message.
2. **Update the docs in the same pull request:**
   - `docs/DECISIONS.md` for any design choice, trade-off or deviation (the next `D<n>`);
   - `docs/LIVE_VERIFICATION.md` for anything verified only with fakes;
   - the README when what a reader would see or run changes.
3. **Review your own diff** before asking for review or merging.
4. **Wait for CI on the final commit before merging.** All jobs (`test`, `evals`, `dashboard`)
   must be green on the pull request's latest commit (check that `gh pr view --json headRefOid`
   matches the commit CI ran on). A green run on an earlier commit doesn't count, even if the
   last commit "only changed docs": a docs-only commit once merged while its CI was still
   running (see `docs/OVERNIGHT_LOG.md`, item 2).
5. **Merge with a merge commit** (no squash, no rebase-merge), delete the branch, and pull `main`.

## Never

- Force-push, rewrite published history, or merge with failing or pending CI.
- Install ngrok or wire a real provider into tests or CI.
- Put transcript text, caller details or tool arguments in logs, traces or metrics (D18, D23, D27).
