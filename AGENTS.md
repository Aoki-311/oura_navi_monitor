# Monitor continuation

Start with START_HERE.md, docs/handoff/MAINLINE_HANDOFF.md and docs/handoff/CURRENT_STATE.md.

- Resolve paths relative to this repository. Machine-specific historical paths are archive locators.
- Windows (PowerShell) is the local development environment; Linux is used for Cloud Build and Cloud Run CI/CD. Never introduce OS-only assumptions that break Windows local development or Linux Cloud Build.
- Read actual Git HEAD, dirty state and remote before changing code. A GitHub ZIP can restore its Git metadata with docs/handoff/restore_git.py.
- Record the build, candidate, formal traffic and actual runtime identities separately. Refresh dated snapshots before using them as current facts.
- Preserve the agreed production scope of lcs-rag-app. Monitor BU authorization remains a later task.
- Upload and existing-original registration are the active material workflow. Replacement and deletion stay behind their existing production switches until the user authorizes the next scope.
- Respect the user's formal traffic decision and selected production validation files.
- Keep personnel data and credential files in their approved storage. Use the user-selected local credential through command-local overrides.
- Use the existing material proof, admission, replay and release contracts. Resume persistent requests and per-person progress.
- Update handoff documentation when a meaningful acceptance boundary changes.
